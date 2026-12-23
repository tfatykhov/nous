package us.fatykhov.nous.companion

import android.app.Application
import android.app.NotificationManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.provider.Settings
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.graphics.toPixelMap
import androidx.compose.ui.platform.ViewRootForTest
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.StateRestorationTester
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTextReplacement
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.TokenState
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** The way in, Settings and the notices as a person walks through them, against a scripted Nous. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ConnectScreensTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val seen = CopyOnWriteArrayList<RecordedRequest>()
    /** What Nous answers to a path; null: what a Nous that works and has no card answers. */
    private var answer: (path: String) -> MockResponse? = { null }
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                seen += request
                val path = request.url.encodedPath
                return answer(path) ?: when (path) {
                    "/a2ui/devices/redeem" -> json(200, """{"device_id":"d-1","name":"My phone","token":"$SAMPLE_TOKEN"}""")
                    "/a2ui/devices/unpair" -> json(200, """{"revoked":true}""")
                    "/a2ui/surfaces" -> json(200, """{"latest_seq":0,"surfaces":[]}""")
                    "/a2ui/push/config" -> json(404, "Not Found")
                    else -> json(200, "{}")
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private var route by mutableStateOf<Route>(Route.Inbox)
    private lateinit var graph: AppGraph

    @After fun close() { graph.engine.stop(); server.close(); TokenState.lastError = null }

    private fun json(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private val notPaired = """{"error":{"code":"OWNER_PROOF_REQUIRED","message":"m"}}"""
    private val rejected = """{"error":{"code":"DEVICE_TOKEN_REJECTED","message":"m"}}"""

    /** Debuggable, so that plain http to `localhost` may be used and may carry the token. [address] "": never connected. */
    private fun graph(address: String = "", paired: Boolean = false) {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { it == "localhost" })
        graph.credential.clear(); graph.settings.clear()
        graph.settings.deviceName = "My phone"; graph.settings.baseUrl = address
        if (paired) assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "My phone", null), address))
    }

    private fun show(look: DeviceConfigurationOverride = DeviceConfigurationOverride.FontScale(1f)) =
        rule.setContent { DeviceConfigurationOverride(look) { CompanionApp(graph, route) { route = it } } }

    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)
    private fun heading(text: String) = rule.onNode(hasText(text) and isHeading)
    private fun button(text: String) = rule.onNode(hasText(text) and hasClickAction())
    private fun field(name: String) = rule.onNode(hasSetTextAction() and hasText(name))
    private fun bounds(text: String) = rule.onNodeWithText(text, useUnmergedTree = true).getUnclippedBoundsInRoot()
    /** An answer of the server goes on in the main thread, which runs only when the test lets it. */
    private fun waitFor(done: () -> Boolean) = rule.waitUntil(5_000) { rule.waitForIdle(); done() }
    private fun waitForText(text: String) = waitFor { rule.onAllNodes(hasText(text)).fetchSemanticsNodes().isNotEmpty() }

    private fun connect() {
        field("Address of Nous").performTextReplacement(base)
        button("Connect").performClick()
        waitForText("Code from the dashboard")
    }

    private fun pair() {
        field("Code from the dashboard").performTextInput("K7QM-2XRD")
        button("Pair this phone").performClick()
        waitFor { graph.credential.pairedFor(base) != null && !graph.pairing.state.busy }
        rule.waitForIdle()
    }

    private fun remove() {
        button("Settings").performClick()
        button("Remove this phone").performClick()
        button("Remove").performClick()
        waitForText("Connect this phone")
    }

    /** The one part that speaks by itself. Android leaves a part without a size out, and then says nothing when it gets its words. */
    private fun speaking(): SemanticsNode = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNode().also {
        assertEquals(LiveRegionMode.Polite, it.config[SemanticsProperties.LiveRegion])
        assertNotNull("known to Android", (it.root as ViewRootForTest).view.accessibilityNodeProvider.createAccessibilityNodeInfo(it.id))
    }

    private fun SemanticsNode.words() = config[SemanticsProperties.Text].joinToString { it.text }

    // ------------------------------------------------------------- the way in

    // --------------------------------------------------------------- Settings

    private val options = mapOf("project_id" to "p", "application_id" to "1:2:android:3", "api_key" to "A" + "x".repeat(38), "sender_id" to "2")

    // ------------------------------------------- large text, sideways, in the dark

    /** On a phone held sideways, in large text, the button starts below the window: only a notice that scrolls lets one reach it. */
    @Config(qualifiers = "w640dp-h360dp-land")
    @Test fun a_notice_scrolls_until_its_button_can_be_pressed() {
        graph(base); show(DeviceConfigurationOverride.FontScale(2f))
        fun reach(title: String, name: String) {
            for (at in listOf(Route.Inbox, Route.Surface("s"))) {
                rule.runOnIdle { route = at }
                waitForText(title)
                button(name).performScrollTo()
                val b = button(name).getUnclippedBoundsInRoot()
                val window = rule.onRoot().getUnclippedBoundsInRoot()
                assertTrue("$title at $at: whole in the window", b.top >= window.top && b.bottom <= window.bottom)
            }
        }
        answer = { if (it == "/a2ui/surfaces") json(403, notPaired) else null }
        rule.runOnIdle { graph.engine.connect() }
        reach(PairingWords.INBOX_NOT_PAIRED_TITLE, "Pair this phone")
        answer = { if (it == "/a2ui/surfaces") json(403, rejected) else null }
        rule.runOnIdle { graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "My phone", null), base); graph.engine.connect() }
        reach(PairingWords.INBOX_UNPAIRED_TITLE, "Pair this phone")
        answer = { if (it == "/a2ui/surfaces") json(503, "") else null }
        rule.runOnIdle { graph.engine.connect() }
        reach("Can't reach Nous", "Try again")
        rule.onNodeWithText("HTTP 503 for /a2ui/surfaces").assertExists()
        rule.runOnIdle { graph.settings.baseUrl = "http://nous.example"; graph.engine.connect() }
        reach("Use the https address", "Open Settings")
    }

    /** Every word stands out from what is around it, 4.5 to 1. A part with a colour of its own, not from the look, fails here. */
    private fun assertReadable(where: String) {
        val picture = rule.onRoot().captureToImage().toPixelMap()
        val texts = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes()
            .filter { node -> generateSequence(node) { it.parent }.none { SemanticsProperties.Disabled in it.config } && node.boundsInRoot.height > 2 }
        assertTrue(where, texts.size > 3)
        for (node in texts) {
            val text = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single().layoutInput
            val ground = node.boundsInRoot.run { picture[(right.toInt() + 2).coerceAtMost(picture.width - 1), center.y.toInt()] }
            val (dark, light) = listOf(text.style.color.luminance(), ground.luminance()).sorted()
            assertTrue("$where: ${text.text} is ${text.style.color} on $ground", (light + 0.05f) / (dark + 0.05f) >= 4.5f)
        }
    }

}
