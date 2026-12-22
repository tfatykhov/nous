package us.fatykhov.nous.companion

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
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

/** A tap still reaches Nous when the card is left before the answer comes. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class TapOutlivesScreenTest {
    @get:Rule val rule = createComposeRule()
    private val server = ServerSocket(0, 1, InetAddress.getLoopbackAddress()).apply { soTimeout = 5000 }
    private var call: Socket? = null
    private var route by mutableStateOf<Route>(Route.Surface("s"))

    @After fun close() { server.close(); call?.close() }

    @Test fun leaving_a_card_does_not_cancel_its_call() {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${server.localPort}"
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[
            {"id":"root","component":"Button","child":"goText","action":{"event":{"name":"go"}}},
            {"id":"goText","component":"Text","text":"Go"}]}}""").jsonObject)
        rule.setContent { CompanionApp(graph, route) { } }
        rule.onNodeWithText("Go").performClick()
        rule.waitForIdle()
        val s = server.accept().also { call = it }
        rule.runOnIdle { route = Route.Inbox }
        rule.waitForIdle()   // the card must be gone before the read
        s.soTimeout = 500
        // Nobody answers, so an open call runs into the time limit. A cancelled one ends the stream instead.
        assertThrows(SocketTimeoutException::class.java) { s.getInputStream().readBytes() }
    }
}
