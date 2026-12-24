package us.fatykhov.nous.companion

import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.Looper
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.isSelectable
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.activity.ComponentActivity
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import mockwebserver3.SocketEffect
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.UpdateAlerts
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.io.File
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.TimeUnit

/** The updates from the list to a question about one, and their notifications, against a real socket with the shared examples. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class UpdatesScreenTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val shared = Json.parseToJsonElement(File("../../tests/fixtures/chat/updates.json").readText()).jsonObject
    private val asked = Collections.synchronizedList(mutableListOf<String>())
    @Volatile private var read = false
    @Volatile private var updates = true
    /** Answers in place of an update. */
    @Volatile private var other: MockResponse? = null
    private fun json(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun now(body: Any?) = body.toString().let { if (read) it.replace("\"read_at\":null", "\"read_at\":\"2026-12-23T13:00:00+00:00\"").replace("\"unread\":1", "\"unread\":0").replace("example-1", "example-3") else it }
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.target
                if (request.method == "POST") asked += path + " " + request.body?.utf8()
                return when {
                    path == "/updates/read" -> { read = true; json(200, shared["after_read"].toString()) }
                    path.startsWith("/updates/") -> other ?: json(200, now(shared["detail"]).replace("\"id\":18", "\"id\":${path.substringAfterLast('/')}"))
                    path.startsWith("/updates?") -> json(200, now(shared["page"]))
                    request.method == "POST" -> json(202, """{"id":73}""")
                    path.startsWith("/conversation/messages") -> json(200, if (updates) now(shared["chat"]) else """{"rev":"r","reset":false,"more":false,"messages":[]}""")
                        .newBuilder().apply { if ("seen=" in path) headersDelay(300, TimeUnit.MILLISECONDS) }.build()
                    else -> json(404, "")
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Chat)

    @Before fun paired() {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { true })
        val base = "http://localhost:${server.port}"
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
    }
    @After fun close() { rule.runOnUiThread { graph.chat.forget() }; server.close() }

    private fun start(at: Route = Route.Chat) { route = at; rule.setContent { CompanionApp(graph, route) { route = it } } }
    /** Without a screen nobody else runs what waits on the main thread. */
    private fun wait(what: String, done: () -> Boolean) = try { rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); done() } } catch (e: Throwable) { throw AssertionError("never: $what", e) }
    private fun there(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    private fun named(text: String) = rule.onAllNodesWithContentDescription(text).fetchSemanticsNodes().isNotEmpty()

    @Test fun from_the_list_to_a_question_about_one() {
        start()
        wait("the count") { named("Updates, 1 unread") }
        rule.onNodeWithContentDescription("Updates, 1 unread").performClick()
        wait("the row") { there("Garden plan") }
        assertTrue(there("Unread") && there("Mark all as read") && there("23 December") || there("Today") || there("Yesterday"))
        assertTrue("the chat is read on, or no news would come", graph.chat.visible)
        rule.onNodeWithText("Garden plan").performClick()
        wait("the report") { there("Next steps") }
        wait("it is read") { read && graph.updates.unread == 0 }
        rule.onNodeWithText("Ask about this").performClick()
        wait("the label") { there("About: Garden plan") }
        assertEquals(Route.Chat, route)
        assertTrue(graph.chat.visible)
        val field = rule.onNode(hasSetTextAction())
        field.assertIsFocused()
        field.performTextInput("Which pot?")
        rule.onNodeWithText("Send").performClick()
        wait("it is sent") { asked.any { it.startsWith("/conversation/messages") } }
        val sent = Json.parseToJsonElement(asked.first { it.startsWith("/conversation/messages") }.substringAfter(" ")).jsonObject
        assertEquals(shared["ask"]!!.jsonObject["update"], sent["update"])
        assertFalse(named("Remove About: Garden plan"))
    }

    @Test fun a_finished_task_opens_its_result_and_back_leads_to_the_chat() {
        start()
        wait("the line") { there("Finished: Garden plan") }
        rule.onNodeWithText("Finished: Garden plan").performClick()
        assertEquals(Route.Report(18, Route.Chat), route)
        wait("the report") { there("Next steps") }
        rule.onNodeWithText("Back").performClick()
        assertEquals(Route.Chat, route)
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun beside_the_chat_a_report_belongs_to_the_updates() {
        start()
        wait("the line") { there("Finished: Garden plan") && named("Updates, 1 unread") }
        rule.onNodeWithText("Finished: Garden plan").performClick()
        wait("the report") { there("Next steps") }
        rule.onNode(hasContentDescription("Updates", substring = true) and isSelectable()).assertIsSelected()
    }

    @Test fun a_server_without_updates_has_no_place_for_them() {
        updates = false
        start()
        wait("an answer") { graph.chat.state == us.fatykhov.nous.companion.core.ChatState.LIVE }
        rule.waitForIdle()
        assertFalse(named("Updates")); assertTrue(named("Cards"))
    }

    private val alert = shared["alert"]!!.jsonObject.mapValues { it.value.toString().trim('"') }
    private fun shown() = nm.activeNotifications.firstOrNull { it.id == 2 }?.notification
    private fun Notification.says(what: String) = extras.getCharSequence(what)?.toString()
    /** As the service does it, not on the main thread. The app remembers each for a minute, also over tests. */
    private fun push(id: Int = 18, kind: String = "result") = Thread { UpdateAlerts.received(graph, alert + mapOf("id" to "$id", "kind" to kind)) }.apply { start(); join() }

    @Test fun a_push_is_told_with_the_words_of_our_own_server_and_goes_when_it_is_read() {
        push()
        val one = shown()!!
        assertEquals(listOf("Garden plan", "Next steps Plant mint in a pot.", "Result"), listOf(Notification.EXTRA_TITLE, Notification.EXTRA_TEXT, Notification.EXTRA_SUB_TEXT).map { one.says(it) })
        assertEquals(PushManager.CHANNEL_RESULTS, one.channelId)
        assertEquals("Nous has an update", one.publicVersion.says(Notification.EXTRA_TITLE)); assertNull(one.publicVersion.says(Notification.EXTRA_TEXT))
        assertEquals(Notification.VISIBILITY_PRIVATE, one.visibility)
        assertTrue("told again it makes no second sound", one.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
        // The second try of the server brings nothing back that was swiped away.
        nm.cancelAll(); push()
        assertNull(shown())
        // Read elsewhere: gone with the next answer of the chat.
        push(19, "warning"); assertEquals(2, nm.activeNotifications.size)
        read = true
        rule.runOnUiThread { graph.chat.onScreen(true) }
        wait("it is taken away, and the group with it") { nm.activeNotifications.isEmpty() }
    }

    @Test fun a_push_without_an_answer_says_only_that_there_is_one() {
        other = MockResponse.Builder().onRequestStart(SocketEffect.ShutdownConnection).build()
        push(21, "report")
        assertEquals("Nous has an update", shown()!!.says(Notification.EXTRA_TITLE))
        assertEquals(PushManager.CHANNEL_REPORTS, shown()!!.channelId)
        // It may no longer chat: what stands there goes too.
        other = json(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""")
        push(22, "warning"); assertNull(shown())
        other = null; read = true
        push(23); assertNull("it was read before the push came", shown())
        read = false; graph.credential.clear()
        push(24); assertNull(shown())
    }
}
