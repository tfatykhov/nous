package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.net.ConnectivityManager
import android.os.Looper
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowNetwork
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import java.net.InetAddress
import java.time.Duration
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

private const val FIRST = "GET /conversation/messages"
/** The read that Nous answers when there is news. */
private const val WAITING = "GET /conversation/messages?after=7&seen=r1"

private fun answer(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
private fun page(rev: String, id: Long, more: Boolean = false) = answer(200, """{"rev":"$rev","reset":false,"more":$more,"messages":[
    {"id":$id,"role":"user","origin":"companion","status":"done","reply_to":null,"client_id":null,"session":"s","at":"2026-01-05T09:00:00+00:00",
     "activity":null,"parts":[{"type":"text","text":"What is open?"}]}]}""")

/**
 * The chat inside the app, against a server that can hold its answers: how long a read may wait, and when it is
 * asked again.
 */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatWiringTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()

    private val seen = CopyOnWriteArrayList<RecordedRequest>()
    private val RecordedRequest.line get() = "$method $target"
    /** What the chat has asked for, in order. */
    private val asked get() = seen.map { it.line }.filter { "/conversation/" in it }
    /** Replaced by a test that needs other answers. */
    @Volatile private var reply: (String) -> MockResponse? = { null }
    /** What is held gets its answer when this opens. */
    private val gate = CountDownLatch(1)
    private fun held(answer: MockResponse): MockResponse { gate.await(30, TimeUnit.SECONDS); return answer }

    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                seen += request
                val line = request.line
                return reply(line) ?: when {
                    line == FIRST -> page("r1", 7)
                    line.startsWith("GET /conversation/") -> held(page("r2", 8))
                    line == "GET /a2ui/surfaces" -> answer(200, """{"latest_seq":0,"surfaces":[]}""")
                    else -> answer(200, "{}")
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private var graph: AppGraph? = null

    @After fun close() {
        graph?.let { it.engine.stop(); it.chat.onScreen(false); ProcessLifecycleOwner.get().lifecycle.removeObserver(it.lifecycle) }
        gate.countDown(); server.close()
    }

    /** A paired phone. */
    private fun graph(): AppGraph {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        return AppGraph(ctx, FakeBox()).also {
            graph = it; it.settings.baseUrl = base
            assertTrue(it.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
        }
    }

    /** Runs the main looper, where the app's own scope resumes, until [done]. */
    private fun idleMainUntil(what: String, seconds: Int = 5, done: () -> Boolean) {
        val end = System.nanoTime() + seconds * 1_000_000_000L
        while (!done() && System.nanoTime() < end) { shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(10) }
        assertTrue(what, done())
    }

    /** Every pause of the app is over after this: two minutes for the main looper, half a second for an answer on its way. */
    private fun idleMainForLong() = repeat(24) { shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(5)); Thread.sleep(20) }

    // ------------------------------------------------------------------- reading

    @Test fun a_read_held_22_seconds_is_not_cut_and_one_without_seen_gives_up_at_15() {
        reply = { line ->
            when (line) {
                FIRST -> page("r1", 7, more = true)
                WAITING, "GET /conversation/messages?before=7" -> { Thread.sleep(22_000); page("r2", 8) }
                else -> null
            }
        }
        val chat = graph().chat
        chat.onScreen(true)
        idleMainUntil("a read waits for news") { WAITING in asked }
        val start = System.nanoTime()
        chat.loadOlder()
        idleMainUntil("the read without seen gives up before its answer comes", seconds = 20) { !chat.loadingOlder }
        assertTrue("and not too soon", System.nanoTime() - start > 14_500_000_000)
        idleMainUntil("the news arrive", seconds = 15) { chat.messages.map { it.id } == listOf(7L, 8L) }
        assertEquals("on the read that waited for them", 1, asked.count { it == WAITING })
    }

    @Test fun a_network_change_restarts_the_read() {
        val g = graph()
        g.lifecycle.install()
        // Android calls it on a thread of its own.
        fun networkChanges(by: ConnectivityManager.NetworkCallback.() -> Unit) =
            thread { shadowOf(ctx.getSystemService(ConnectivityManager::class.java)).networkCallbacks.single().by() }.join()
        networkChanges { onAvailable(ShadowNetwork.newInstance(1)) }
        idleMainForLong()
        assertEquals("nothing is read off screen", emptyList<String>(), asked)

        g.chat.onScreen(true)
        idleMainUntil("a read waits for news") { asked == listOf(FIRST, WAITING) }
        networkChanges { onLost(ShadowNetwork.newInstance(1)) }
        idleMainUntil("it is asked again at once") { asked == listOf(FIRST, WAITING, WAITING) }
        networkChanges { onAvailable(ShadowNetwork.newInstance(2)) }
        idleMainUntil("and again") { asked == listOf(FIRST, WAITING, WAITING, WAITING) }
    }

    @Test fun what_shows_the_chat_is_drawn_again_and_what_shows_the_cards_is_not() {
        val g = AppGraph(ctx, FakeBox())
        var cardsDrawn = 0
        rule.setContent { Draft(g); Cards(g) { cardsDrawn++ } }
        rule.runOnIdle { cardsDrawn = 0; g.chat.draft = "Yes" }
        rule.onNodeWithText("Draft: Yes").assertExists()
        assertEquals(0, cardsDrawn)
    }
}

@Composable private fun Draft(g: AppGraph) = Text("Draft: ${g.chat.draft}")
@Composable private fun Cards(g: AppGraph, drawn: () -> Unit) { g.store.surfaces.size; drawn() }
