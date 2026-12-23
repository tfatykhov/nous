package us.fatykhov.nous.companion

import android.os.SystemClock
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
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
    private val server = ServerSocket(0, 5, InetAddress.getLoopbackAddress()).apply { soTimeout = 5000 }
    private var call: Socket? = null
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Surface("s"))

    @After fun close() { server.close(); call?.close() }

    private fun open(components: String = """{"id":"root","component":"Column","children":["go","no"]},
            {"id":"go","component":"Button","child":"goText","action":{"event":{"name":"go"}}},{"id":"goText","component":"Text","text":"Go"},
            {"id":"no","component":"Button","child":"noText","action":{"event":{"name":"no"}}},{"id":"noText","component":"Text","text":"No"}""") {
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${server.localPort}"
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[$components]}}""").jsonObject)
        rule.setContent { CompanionApp(graph, route) { } }
        rule.waitForIdle(); SystemClock.sleep(600)   // a button rests for a moment after it has come
    }

    /** Opens the card and taps "Go". Nobody has replied yet at the returned end of the call. */
    private fun tap(): Socket {
        open()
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

    /** Presses both before the card is drawn again with its buttons off. */
    private fun pressedAtOnceSendOne(first: String, second: String) {
        val clicks = listOf(first, second).map { rule.onNode(hasText(it) and if (it == "Close for good") hasAnyAncestor(isDialog()) else isEnabled()).fetchSemanticsNode().config[SemanticsActions.OnClick].action!! }
        rule.runOnUiThread { clicks.forEach { it() } }
        call = server.accept()
        server.soTimeout = 1000
        assertThrows(SocketTimeoutException::class.java) { server.accept() }
    }

    @Test fun two_buttons_pressed_at_once_send_one_answer() {
        open()
        pressedAtOnceSendOne("Go", "No")
    }

    private fun openFooter() = open("""{"id":"root","component":"AppFooter","agentActions":[{"id":"go","label":"Go"},{"id":"no","label":"No"}]}""")

    @Test fun two_actions_of_a_footer_pressed_at_once_send_one() {
        openFooter()
        pressedAtOnceSendOne("Go", "No")
    }

    @Test fun a_refresh_pressed_together_with_close_is_not_sent() {
        openFooter()
        rule.onNodeWithText("Close for good").performClick()
        pressedAtOnceSendOne("Close for good", "Refresh")
    }

    @Test fun a_close_pressed_together_with_refresh_is_not_sent() {
        openFooter()
        rule.onNodeWithText("Close for good").performClick()
        pressedAtOnceSendOne("Refresh", "Close for good")
    }

    /** One lock for the whole card: a button in its content and one of the footer. */
    private fun openBoth() = open("""{"id":"root","component":"Column","children":["go","footer"]},
        {"id":"go","component":"Button","child":"goText","action":{"event":{"name":"go"}}},{"id":"goText","component":"Text","text":"Go"},
        {"id":"footer","component":"AppFooter"}""")

    @Test fun a_footer_button_pressed_together_with_one_in_the_card_is_not_sent() {
        openBoth()
        pressedAtOnceSendOne("Go", "Refresh")
        for (label in listOf("Refresh", "Close for good")) rule.onNodeWithText(label).assertIsNotEnabled()
    }

    @Test fun a_button_in_the_card_pressed_together_with_one_of_the_footer_is_not_sent() {
        openBoth()
        pressedAtOnceSendOne("Refresh", "Go")
        rule.onNodeWithText("Go").assertIsNotEnabled()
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
