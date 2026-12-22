package us.fatykhov.nous.companion

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isEnabled
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.After
import org.junit.Assert.assertThrows
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketTimeoutException

/** A tap still reaches Nous when the card is left before the reply comes, and until then the buttons of the card wait. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class TapOutlivesScreenTest {
    @get:Rule val rule = createComposeRule()
    private val server = ServerSocket(0, 1, InetAddress.getLoopbackAddress()).apply { soTimeout = 5000 }
    private var call: Socket? = null
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Surface("s"))

    @After fun close() { server.close(); call?.close() }

    /** Opens the card and taps its button. Nobody has replied yet at the returned end of the call. */
    private fun tap(): Socket {
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${server.localPort}"
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[
            {"id":"root","component":"Button","child":"goText","action":{"event":{"name":"go"}}},
            {"id":"goText","component":"Text","text":"Go"}]}}""").jsonObject)
        rule.setContent { CompanionApp(graph, route) { } }
        rule.onNodeWithText("Go").performClick()
        rule.waitForIdle()
        return server.accept().also { call = it }
    }

    private fun leave() {
        rule.runOnIdle { route = Route.Inbox }
        rule.waitForIdle()   // the card must be gone before the test goes on
    }

    /** The button takes no tap until the reply is there. */
    private fun waitsForTheReply(s: Socket) {
        rule.onNodeWithText("Go").assertIsNotEnabled()
        s.getOutputStream().write("HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}".toByteArray())
        rule.waitUntil(5_000) { rule.onAllNodes(hasText("Go") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
    }

    @Test fun leaving_a_card_does_not_cancel_its_call() {
        val s = tap()
        leave()
        s.soTimeout = 500
        // Nobody replies, so an open call runs into the time limit. A cancelled one ends the stream instead.
        assertThrows(SocketTimeoutException::class.java) { s.getInputStream().readBytes() }
    }

    @Test fun a_card_opened_again_waits_for_the_reply_to_its_first_tap() {
        val s = tap()
        leave()
        rule.runOnIdle { route = Route.Surface("s") }
        waitsForTheReply(s)
    }

    @Test fun a_card_waits_for_the_reply_also_after_a_reconnect() {
        val s = tap()
        rule.runOnIdle { graph.store.connection = Connection.RESYNCING }
        rule.waitForIdle()   // drawn once in this state: the card is drawn anew afterwards
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        waitsForTheReply(s)
    }
}
