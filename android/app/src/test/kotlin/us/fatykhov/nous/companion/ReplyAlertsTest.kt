package us.fatykhov.nous.companion

import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.Handler
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import mockwebserver3.SocketEffect
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.ReplyAlerts
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** The alert that Nous has answered, from the push to the tap, against a real socket. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ReplyAlertsTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val app = ApplicationProvider.getApplicationContext<Context>()
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Chat)
    private val nm = app.getSystemService(NotificationManager::class.java)
    private val process = ProcessLifecycleOwner.get().lifecycle as LifecycleRegistry

    /** What Nous answered, its parts by the id of the reply. */
    @Volatile private var parts = """[{"type":"text","text":"# Mint is **best**\n\nIt grows in the shade."}]"""
    @Volatile private var status = "done"
    @Volatile private var start = 1
    /** The reply is still being written, as the chat reads it. */
    @Volatile private var writing = false
    /** Answers in place of a reply. */
    @Volatile private var other: MockResponse? = null
    @Volatile private var during: () -> Unit = {}
    private fun json(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun message(id: Long, role: String, parts: String, status: String = "done") =
        """{"id":$id,"role":"$role","origin":"phone","status":"$status","reply_to":${if (role == "user") "null" else "${id - 1}"},"client_id":null,"session":"s","at":"2026-12-24T09:00:00+00:00","activity":null,"steps":null,"parts":$parts}"""
    private fun text(words: String) = """[{"type":"text","text":"$words"}]"""
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.target
                if (!path.startsWith("/conversation/messages")) return json(404, "")
                val alone = "limit=1&" in path
                if (alone) { during(); other?.let { return it } }
                val id = if (alone) Regex("after=(\\d+)").find(path)!!.groupValues[1].toLong() + 1 else 42
                val long = text((1..60).joinToString("\\n\\n") { "Paragraph $it" })
                val messages = if (alone) message(id, "assistant", parts, status) else listOf(
                    message(39, "user", text("Before")), message(40, "assistant", long), message(41, "user", text("Which plant?")), if (writing) message(42, "assistant", text("The answer begins"), "running") else message(42, "assistant", long.replace("Paragraph 1\\n", "The answer begins\\n")),
                ).joinToString(",")
                return json(200, """{"rev":"r$writing$start","start":$start,"reset":false,"more":false,"open_surfaces":[],"messages":[$messages]}""")
                    .newBuilder().apply { if ("seen=" in path) headersDelay(300, TimeUnit.MILLISECONDS) }.build()
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }

    @Before fun paired() {
        app.applicationInfo.flags = app.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(app, FakeBox(), cleartextPermitted = { true })
        graph.push.initialiseIfConfigured()   // makes the categories
        process.currentState = Lifecycle.State.CREATED
        pair()
    }
    @After fun close() { process.currentState = Lifecycle.State.CREATED; rule.runOnUiThread { graph.chat.forget() }; server.close() }

    private fun pair() {
        val base = "http://localhost:${server.port}"
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
    }
    /** As Firebase does it, not on the main thread. The app remembers each for a minute, also over tests, so [id] is a new one each time. */
    private fun push(id: Long, how: String = "done") = Thread { ReplyAlerts.received(graph, mapOf("type" to "reply", "id" to "$id", "status" to how)) }.run { start(); while (isAlive) { shadowOf(Looper.getMainLooper()).idle(); join(5) }; shadowOf(Looper.getMainLooper()).idle() }
    private fun shown() = nm.activeNotifications.singleOrNull()?.notification
    private fun Notification.says(what: String) = extras.getCharSequence(what)?.toString()
    private fun words() = shown()?.run { listOf(says(Notification.EXTRA_TITLE), says(Notification.EXTRA_TEXT)) }

    @Test fun it_says_the_first_line_and_a_newer_answer_takes_its_place() {
        push(102)
        assertEquals(listOf("Nous answered", "Mint is best"), words())
        val one = shown()!!
        assertEquals(PushManager.CHANNEL_ANSWERS, one.channelId)
        assertEquals(NotificationManager.IMPORTANCE_DEFAULT, nm.getNotificationChannel(one.channelId).importance)
        assertEquals(Notification.VISIBILITY_PRIVATE, one.visibility)
        assertEquals("Nous answered", one.publicVersion.says(Notification.EXTRA_TITLE)); assertNull(one.publicVersion.says(Notification.EXTRA_TEXT))
        parts = text("Basil too"); push(104)
        assertEquals("one alert, the newer", listOf("Nous answered", "Basil too"), words())
        parts = text("Late"); push(100)
        assertEquals("an older one that comes late changes nothing", listOf("Nous answered", "Basil too"), words())
        nm.cancelAll(); push(104)
        assertNull("the server's second try brings nothing back", shown())
    }

    @Test fun it_says_how_it_ended_and_what_came_without_words() {
        push(110, "failed"); assertEquals(listOf("Nous could not finish the answer", null), words())
        parts = """[{"type":"file","id":"5f0c0000-0000-4000-8000-000000000001","name":"a.pdf","media_type":"application/pdf","size":10,"width":null,"height":null,"caption":null}]"""
        push(112); assertEquals(listOf("Nous sent a file", null), words())
        nm.cancelAll(); status = "stopped"; push(114); assertNull("the person stopped it", shown())
        status = "done"; start = 200; push(116); assertNull("a new chat has begun", shown())
    }

    @Test fun without_an_answer_it_says_only_that_there_is_one() {
        other = MockResponse.Builder().onRequestStart(SocketEffect.ShutdownConnection).build()
        push(122); assertEquals(listOf("Nous answered", null), words())
        other = json(200, "<html>"); push(124); assertEquals(listOf("Nous answered", null), words())
        // It may no longer chat: what stands there goes too.
        other = json(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""")
        push(126); assertNull(shown())
        other = json(404, """{"error":{"code":"CHAT_OFF","message":"x"}}"""); push(128); assertNull(shown())
    }

    @Test fun in_front_nothing_is_said_also_when_the_person_came_back_meanwhile() {
        process.currentState = Lifecycle.State.RESUMED
        push(132); assertNull(shown())
        process.currentState = Lifecycle.State.STARTED
        push(132); assertNull("the second try, after the person has left", shown())
        during = { val done = CountDownLatch(1); Handler(Looper.getMainLooper()).post { process.currentState = Lifecycle.State.RESUMED; done.countDown() }; done.await(5, TimeUnit.SECONDS) }
        push(134); assertNull(shown())
        during = {}
        process.currentState = Lifecycle.State.STARTED
        push(136); assertTrue("left, but not yet stopped by Android", shown() != null)
    }

    @Test fun a_later_try_of_a_push_says_nothing_again() {
        val minutes = { m: Long -> shadowOf(Looper.getMainLooper()).idleFor(m, TimeUnit.MINUTES) }
        push(162); assertTrue(shown() != null)
        ReplyAlerts.forget(Home(app)); minutes(10); push(162)
        assertNull("read in the app", shown())
        process.currentState = Lifecycle.State.RESUMED; push(164)
        process.currentState = Lifecycle.State.CREATED; minutes(10); push(164); push(162)
        assertNull("it came while the app was in front", shown())
        push(166); assertTrue("a newer answer", shown() != null)
    }

    @Test fun it_goes_with_the_pairing() {
        push(142); assertTrue(shown() != null)
        graph.credential.clear(); shadowOf(Looper.getMainLooper()).idle()
        assertNull(shown())
        push(144); assertNull(shown())
        pair(); during = { graph.credential.clear() }
        push(146); assertNull("disconnected while the words were asked for", shown())
    }

    @Test fun a_tap_opens_the_chat_where_the_answer_begins_and_takes_it_away() {
        writing = true
        push(42)
        assertEquals("nouscompanion://c/42", shadowOf(shown()!!.contentIntent).savedIntent.dataString)
        graph.tapped(42)   // as MainActivity does it
        rule.setContent { CompanionApp(graph, route) { route = it } }
        rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); rule.onAllNodesWithText("The answer begins").fetchSemanticsNodes().isNotEmpty() }
        assertEquals("only its first words are here", 42L, graph.answer)
        writing = false
        rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); graph.answer == null && rule.onAllNodesWithText("The answer begins").fetchSemanticsNodes().isNotEmpty() }
        rule.waitForIdle()
        val top = rule.onNodeWithText("The answer begins").getUnclippedBoundsInRoot().top
        assertTrue("it begins at the top, at $top", top > 40.dp && top < 200.dp)
        assertNull(shown())
    }

    @Test fun a_new_chat_begun_elsewhere_takes_it_away() {
        start = 1; rule.runOnUiThread { graph.chat.onScreen(true) }
        rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); graph.chat.start == 1L }
        push(152); assertTrue(shown() != null)
        start = 200
        rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); shown() == null }
    }
}
