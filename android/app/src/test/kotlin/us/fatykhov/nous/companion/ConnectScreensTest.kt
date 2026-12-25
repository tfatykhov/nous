package us.fatykhov.nous.companion

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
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
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.test.requestFocus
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
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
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
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Endpoints
import us.fatykhov.nous.companion.push.NoAlerts
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.TokenState
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.noAnswer
import us.fatykhov.nous.companion.ui.withoutClassName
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

    @After fun close() { graph.engine.stop(); server.close(); TokenState.lastError = null; lastCrash(ctx).delete() }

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
        button("Pair this device").performClick()
        waitFor { graph.credential.pairedFor(base) != null && !graph.pairing.state.busy }
        rule.waitForIdle()
    }

    private fun remove() {
        button("Settings").performClick()
        button("Remove this device").performScrollTo().performClick()
        button("Remove").performClick()
        waitForText("Connect this device")
    }

    /** The one part that speaks by itself. Android leaves a part without a size out, and then says nothing when it gets its words. */
    private fun speaking(): SemanticsNode = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNode().also {
        assertEquals(LiveRegionMode.Polite, it.config[SemanticsProperties.LiveRegion])
        assertNotNull("known to Android", (it.root as ViewRootForTest).view.accessibilityNodeProvider.createAccessibilityNodeInfo(it.id))
    }

    /** Without words it has no text at all: an empty one would be a stop for the screen reader. */
    private fun SemanticsNode.words() = config.getOrNull(SemanticsProperties.Text)?.joinToString { it.text }.orEmpty().also { if (it.isEmpty()) assertNull(config.getOrNull(SemanticsProperties.Text)) }

    // ------------------------------------------------------------- the way in

    @Test fun pair_screen_after_connect_and_when_refused() {
        graph(); show()
        heading("Connect this device").assertExists()
        connect()
        heading("Pair this device").assertExists()
        rule.onNodeWithText("Settings").assertDoesNotExist()   // no bar below: there is no way past this screen
        button("Back").performClick()
        field("Address of Nous").assertTextContains(base)
        connect()
        pair()
        heading("Chat").assertExists()   // the app begins there
        button("Cards").performClick()

        // Later Nous no longer accepts the phone. The list says so and offers the same screen.
        answer = { if (it == "/a2ui/surfaces") json(403, notPaired) else null }
        rule.runOnIdle { graph.credential.clear(); graph.engine.connect() }
        waitForText(PairingWords.INBOX_NOT_PAIRED_TITLE)
        button("Pair this device").performClick()
        rule.onNodeWithText("Settings").assertDoesNotExist()
        button("Back").performClick()
        heading(PairingWords.INBOX_NOT_PAIRED_TITLE).assertExists()
        button("Pair this device").performClick()
        answer = { null }
        pair()
        heading("Cards").assertExists()
        waitFor { graph.engine.refused == null }
        rule.onNodeWithText(PairingWords.INBOX_NOT_PAIRED_TITLE).assertDoesNotExist()
    }

    @Test fun a_rebuilt_screen_does_not_skip_the_pairing() {
        graph()
        val screen = StateRestorationTester(rule)
        screen.setContent { CompanionApp(graph, route) { route = it } }
        connect()
        screen.emulateSavedInstanceStateRestore()
        rule.onNodeWithText("Code from the dashboard").assertExists()
        button("Back").performClick()
        screen.emulateSavedInstanceStateRestore()
        heading("Connect this device").assertExists()
    }

    @Test fun a_pairing_that_ends_after_back_is_not_asked_for_again() {
        val release = CountDownLatch(1)
        answer = { if (it == "/a2ui/devices/redeem") release.await(5, TimeUnit.SECONDS); null }
        graph(); show()
        connect()
        field("Code from the dashboard").performTextInput("K7QM-2XRD")
        button("Pair this device").performClick()
        button("Back").performClick()
        release.countDown()
        waitFor { graph.credential.pairedFor(base) != null && !graph.pairing.state.busy }
        heading("Connect this device").assertExists()
        button("Connect").performClick()
        waitForText("Settings")
        heading("Chat").assertExists()
    }

    @Test fun an_address_that_does_not_answer_stays_and_is_named_in_plain_words() {
        answer = { if (it == "/health") json(502, "Bad Gateway") else null }
        graph(); show()
        val before = speaking()
        assertEquals("", before.words())
        field("Address of Nous").performTextReplacement(base)
        button("Connect").performClick()
        val sentence = "Nous did not answer at this address. Check that Tailscale is on and that the address is right, then try again."
        waitForText(sentence)
        assertEquals("the part that was there says it", before.id to sentence, speaking().run { id to words() })
        rule.onNodeWithText("HTTP 502").assertExists()
        field("Address of Nous").assertTextContains(base)
        assertTrue(!graph.settings.configured)

        server.close()   // nobody there at all
        button("Connect").performClick()
        waitFor { speaking().words() == sentence && rule.onAllNodes(hasText("HTTP 502")).fetchSemanticsNodes().isEmpty() }
        rule.onNodeWithText("Exception", substring = true).assertDoesNotExist()
        field("Address of Nous").performTextReplacement("$base/")
        assertEquals("an address that was not tried yet", "", speaking().words())
    }

    @Test fun only_https_is_taken_and_the_field_says_so_while_one_types() {
        graph(); show()
        fun typed(text: String, wrong: Boolean, connect: Boolean) {
            field("Address of Nous").performTextReplacement(text)
            val error = rule.onAllNodes(hasSetTextAction())[0].fetchSemanticsNode().config.getOrNull(SemanticsProperties.Error)
            val sentence = if (text.startsWith("https://") && "http://" !in text) "This is not an address. It looks like https://nous.example." else "The address has to start with https://."
            assertEquals(text, if (wrong) sentence else null, error)
            button("Connect").run { if (connect) assertIsEnabled() else assertIsNotEnabled() }
        }
        for (begun in listOf("", "h", "http", "http://", "https:/", "https://")) typed(begun, wrong = false, connect = false)
        for (text in listOf("http://n", "http://nous.example.ts.net", "HTTP://192.0.2.10:8000", "n", "nous.example.ts.net", "https//nous")) {
            typed(text, wrong = true, connect = false)
            field("Address of Nous").performTextReplacement("")
        }
        for (good in listOf("https://nous.example.ts.net", "HTTPS://nous.example.ts.net:8443")) typed(good, wrong = false, connect = true)
        for (text in listOf("https://nous.example:99999", "https://nous example%")) typed(text, wrong = true, connect = false)
        // Pasted behind the "https://" that the field begins with.
        typed("https://https://nous.example.ts.net", wrong = false, connect = true)
        field("Address of Nous").assertTextContains("https://nous.example.ts.net")
        typed("https://http://nous.example.ts.net", wrong = true, connect = false)
        assertTrue("nothing is sent", seen.isEmpty())
    }

    @Test fun of_an_address_of_the_dashboard_only_host_and_port_are_kept() {
        for (page in listOf("/dashboard", "/dashboard/v2/#/integrations", "/?a=b", "/")) {
            assertEquals("https://nous.example:8443", Endpoints.address("https://nous.example:8443$page"))
            assertEquals("https://nous.example", Endpoints.address("https://nous.example$page"))
        }
        graph(); show()
        field("Address of Nous").performTextReplacement("$base/dashboard/v2/#/integrations")
        button("Connect").performClick()
        waitForText("Code from the dashboard")
        assertEquals(base, graph.settings.baseUrl)
        assertEquals("/health", seen.first().url.encodedPath)
        pair()
    }

    @Test fun a_hardware_keyboard_leaves_the_address_with_tab_or_enter() {
        graph(); show()
        for (key in listOf(Key.Tab, Key.Enter)) {
            field("Address of Nous").requestFocus()
            field("Address of Nous").performKeyInput { pressKey(key) }
            field("Name of this device").assertIsFocused()
        }
        field("Address of Nous").assertTextContains("https://")
    }

    @Test fun a_reason_has_no_class_name() {
        graph()
        assertEquals("boom", withoutClassName("IllegalStateException: boom"))
        assertEquals("Trust anchor for certification path not found.", withoutClassName("java.security.cert.CertPathValidatorException: Trust anchor for certification path not found."))
        assertEquals("a: b", withoutClassName("a: b"))
        assertEquals("The certificate of this address was not accepted.", noAnswer(javax.net.ssl.SSLHandshakeException("x")))
        assertTrue("Tailscale" in noAnswer(java.net.ConnectException("x")))
    }

    @Test fun a_refused_code_is_named_at_its_field() {
        answer = { if (it == "/a2ui/devices/redeem") json(409, """{"error":"revoke a device first"}""") else null }
        graph(); show()
        connect()
        field("Code from the dashboard").performTextInput("K7QM-2XRD")
        button("Pair this device").performClick()
        val sentence = "Ten devices are paired already. Revoke one in the dashboard, then show a new code there."
        waitForText(sentence)
        assertEquals(sentence, speaking().words())
        assertEquals(sentence, rule.onNode(hasSetTextAction()).fetchSemanticsNode().config[SemanticsProperties.Error])
        rule.onNode(hasSetTextAction()).performTextReplacement("B4XW")
        rule.onNodeWithText(sentence).assertDoesNotExist()   // a new code is not refused yet
    }

    @Test fun a_removal_that_ends_behind_the_pair_screen_leads_to_connect() {
        val release = CountDownLatch(1)
        answer = { if (it == "/a2ui/devices/unpair") release.await(5, TimeUnit.SECONDS); null }
        graph(base, paired = true); route = Route.Settings; show()
        button("Remove this device").performScrollTo().performClick()
        button("Remove").performClick()
        waitFor { graph.credential.pairedFor(base) == null || seen.any { it.url.encodedPath == "/a2ui/devices/unpair" } }
        rule.runOnIdle { graph.credential.clear() }   // Settings now offers to pair
        button("Pair this device").performClick()
        release.countDown()
        waitForText("Connect this device")
        rule.onNodeWithText("Code from the dashboard").assertDoesNotExist()
    }

    // --------------------------------------------------------------- Settings

    @Test fun remove_asks_first_and_reports_unconfirmed() {
        answer = { if (it == "/a2ui/devices/unpair") json(500, "") else null }
        graph(base, paired = true); show()
        button("Settings").performClick()
        assertTrue("the last on the page", bounds("Remove this device").top > rule.onNodeWithText("Version", substring = true).getUnclippedBoundsInRoot().bottom)
        button("Remove this device").performScrollTo().performClick()
        heading("Remove this device from Nous?").assertExists()
        button("Keep it").performClick()
        rule.onNodeWithText("Remove this device from Nous?").assertDoesNotExist()
        assertNotNull(graph.credential.pairedFor(base))
        assertTrue("nothing is sent before the answer", seen.isEmpty())

        remove()
        val sentence = rule.onNodeWithText(PairingWords.UNPAIRED_UNCONFIRMED).assertIsDisplayed()
        assertEquals("said when the screen appears", PairingWords.UNPAIRED_UNCONFIRMED, sentence.fetchSemanticsNode().config[SemanticsProperties.PaneTitle])
        assertNull(graph.credential.pairedFor(base))
        assertTrue(!graph.settings.configured)

        answer = { null }
        connect()
        pair()
        remove()   // this time Nous confirms
        rule.onNodeWithText(PairingWords.UNPAIRED_UNCONFIRMED).assertDoesNotExist()
    }

    @Test fun removing_the_phone_deletes_the_last_crash() {
        graph(base, paired = true); show()
        lastCrash(ctx).writeText("report")
        remove()
        assertTrue(!lastCrash(ctx).exists())
    }

    /** The next Nous must not show what was answered to this one, also when a reply comes after the phone was removed. */
    @Test fun removing_the_phone_forgets_the_cards_and_the_answers() {
        graph(base, paired = true); show()
        val answered = Answered("Water the plants?", "Yes", "2026-12-22T14:05:59Z")
        rule.runOnIdle {
            listOf("kept", "waiting").forEach {
                graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"$it","catalogId":"c","components":[],"dataModel":{}}}""").jsonObject)
                graph.store.awaitReply(it)
            }
            graph.store.replied("kept", answered)
        }
        remove()
        rule.runOnIdle {
            graph.store.replied("waiting", answered)
            assertEquals(emptyMap<String, Answered>(), graph.store.answered)
            assertEquals(0, graph.store.ordered().size)
        }
    }

    @Test fun remove_pressed_twice_still_says_that_nous_did_not_confirm() {
        answer = { if (it == "/a2ui/devices/unpair") json(500, "") else null }
        graph(base, paired = true)
        var done = 0
        rule.runOnIdle { repeat(2) { graph.pairing.disconnect { done++ } } }
        waitFor { !graph.pairing.state.busy }
        assertEquals(PairingWords.UNPAIRED_UNCONFIRMED, graph.pairing.state.note)
        assertEquals("both lead to Connect", 2, done)
        assertEquals(1, seen.count { it.url.encodedPath == "/a2ui/devices/unpair" })
    }

    @Test fun settings_offer_pairing_when_answering_is_not_allowed() {
        graph(base, paired = true); route = Route.Settings; show()
        rule.onNode(hasText("Answer cards") and hasText("Allowed")).assertExists()   // one stop for a screen reader
        rule.onNodeWithText("Pair this device").assertDoesNotExist()

        rule.runOnIdle { graph.credential.clear() }
        rule.onNode(hasText("Answer cards") and hasText("Not allowed")).assertExists()
        rule.onNodeWithText(PairingWords.NOT_PAIRED).assertExists()
        button("Pair this device").performClick()
        pair()
        rule.onNode(hasText("Answer cards") and hasText("Allowed")).assertExists()   // back in Settings

        answer = { if (it == "/a2ui/surfaces") json(403, rejected) else null }
        rule.runOnIdle { graph.engine.connect() }
        waitForText(PairingWords.TOKEN_REJECTED)
        button("Pair this device").assertExists()
    }

    private val options = mapOf("project_id" to "p", "application_id" to "1:2:android:3", "api_key" to "A" + "x".repeat(38), "sender_id" to "2")

    @Test fun a_test_notification_says_what_came_of_it() {
        graph(base, paired = true); graph.settings.firebaseOptions = options; route = Route.Settings; show()
        rule.onNodeWithText("On when Nous needs you").assertExists()
        val before = speaking()
        fun sent(answered: (String) -> MockResponse?, expected: Regex) {
            answer = answered
            button("Send a test").performClick()
            waitFor { expected.matches(speaking().words()) }
            assertEquals("the part that was there says it", before.id, speaking().id)
        }
        sent({ null }, Regex("""Test sent [A-Z][a-z]{2} \d{1,2} \d\d:\d\d\."""))
        sent({ if (it == "/a2ui/push/test") json(503, "") else null }, Regex("""Not sent: Nous could not send it\. Try again later\."""))
        sent({ if (it == "/a2ui/push/test") json(403, notPaired) else null }, Regex("Not sent: this device is not paired\\."))
        server.close()
        sent({ null }, Regex("Not sent: no connection to Nous\\."))
    }

    @Test fun notifications_that_are_off_say_why() {
        graph(base, paired = true); route = Route.Settings; show()
        val cannot = "Off, because Nous cannot send them right now."
        rule.onNodeWithText(cannot).assertExists()   // Nous never gave the app what it needs for them
        rule.runOnIdle { graph.settings.firebaseOptions = options; graph.push.initialiseIfConfigured() }
        rule.onNodeWithText("On when Nous needs you").assertExists()
        rule.runOnIdle { graph.push.settle(NoAlerts.NOT_SENT) }
        rule.onNodeWithText(cannot).assertExists()
        rule.runOnIdle { graph.push.settle(null); graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("On when Nous needs you").assertExists()   // no connection: Nous still has the registration
        rule.runOnIdle { graph.push.settle(NoAlerts.NOT_PAIRED) }
        rule.onNodeWithText("Off, because this device is not paired.").assertExists()
    }

    @Test fun a_phone_that_may_not_answer_is_not_told_that_alerts_come() {
        graph(base, paired = true); graph.settings.firebaseOptions = options; route = Route.Settings; show()
        rule.onNodeWithText("On when Nous needs you").assertExists()
        answer = { if (it == "/a2ui/surfaces") json(403, rejected) else null }
        rule.runOnIdle { graph.engine.connect() }
        waitForText("Not allowed")
        rule.onNodeWithText("On when Nous needs you").assertDoesNotExist()
        rule.onNodeWithText("Off, because this device is not paired.").assertExists()
        rule.onNodeWithText("Send a test").assertDoesNotExist()   // nothing to send it to
    }

    @Test fun when_nous_cannot_send_the_button_checks_again() {
        graph(base, paired = true); route = Route.Settings; show()
        rule.onNodeWithText("Send a test").assertDoesNotExist()
        answer = { if (it == "/a2ui/push/test") json(503, "") else null }
        button("Check again").performClick()
        waitFor { speaking().words() == "Nous still cannot send them." }
        assertTrue("it asks Nous for the settings anew", seen.any { it.url.encodedPath == "/a2ui/push/config" })
        rule.runOnIdle { graph.settings.firebaseOptions = options; graph.push.settle(null) }
        rule.onNodeWithText("On when Nous needs you").assertExists()
        rule.onNodeWithText("Nous still cannot send them.").assertDoesNotExist()   // no longer true
        answer = { null }
        button("Send a test").performClick()
        waitFor { speaking().words().startsWith("Test sent ") }
    }

    @Test fun notifications_that_android_blocks_lead_to_its_settings() {
        shadowOf(ctx.getSystemService(NotificationManager::class.java)).setNotificationsEnabled(false)
        graph(base, paired = true); route = Route.Settings; show()
        rule.onNodeWithText("Off, because Android blocks them. Allow notifications for Nous in Android's settings.").assertExists()
        rule.onNodeWithText("Send a test").assertDoesNotExist()
        button("Open notification settings").performClick()
        assertEquals(Settings.ACTION_APP_NOTIFICATION_SETTINGS, shadowOf(ctx as Application).nextStartedActivity.action)
    }

    @Test fun approvals_that_are_silent_in_android_are_not_called_blocked() {
        val manager = ctx.getSystemService(NotificationManager::class.java)
        graph(base, paired = true); route = Route.Settings
        manager.deleteNotificationChannel(PushManager.CHANNEL_APPROVALS)
        manager.createNotificationChannel(NotificationChannel(PushManager.CHANNEL_APPROVALS, "Approvals", NotificationManager.IMPORTANCE_LOW))
        show()
        rule.onNodeWithText("Approvals are off or silent in Android's settings.").assertExists()
        button("Open notification settings").assertExists()
    }

    @Test fun connection_details_open_over_settings_and_back_returns() {
        graph(base, paired = true); route = Route.Settings; show()
        rule.runOnIdle { graph.engine.connect() }
        waitFor { graph.engine.lastError != null }
        button("Connection details").performScrollTo().performClick()
        heading("Connection details").assertExists()
        rule.onNode(hasText("Last problem") and hasText("stream ended")).assertExists()
        rule.onNode(hasText("Installation") and hasText(graph.settings.installationId.take(8))).assertExists()
        rule.onNode(hasText("Service") and hasText("Not set up yet")).assertExists()
        button("Back").performClick()
        heading("Settings").assertExists()
    }

    @Test fun the_licence_of_the_letters_can_be_read() {
        graph(base, paired = true); route = Route.Settings; show()
        button("Licences").performScrollTo().performClick()
        heading("Licences").assertExists()
        rule.onNodeWithText("SIL OPEN FONT LICENSE Version 1.1", substring = true).assertExists()
        button("Back").performClick()
        heading("Settings").assertExists()
    }

    // ----------------------------------------------------------- the last crash

    @Test fun connection_details_send_the_last_crash() {
        graph(base, paired = true); route = Route.Settings; show()
        button("Connection details").performScrollTo().performClick()
        rule.onNodeWithText("Last crash").assertDoesNotExist()   // there was none
        button("Back").performClick()

        val report = "0.1.57-beta Android 34 Pixel 8 2026-12-22 14:05 UTC\njava.lang.IllegalStateException: boom\n" + "\tat somewhere\n".repeat(200)
        lastCrash(ctx).writeText(report)
        button("Connection details").performScrollTo().performClick()
        heading("Last crash").assertExists()
        rule.onNodeWithText(report).assertExists()   // all that is sent can be read before
        rule.onNodeWithText("The report can quote text from a card or the chat. You choose who gets it.").assertExists()
        button("Send").performScrollTo().performClick()
        val chooser = shadowOf(ctx as Application).nextStartedActivity
        assertEquals(Intent.ACTION_CHOOSER, chooser.action)
        val send = chooser.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)!!
        assertEquals(listOf(Intent.ACTION_SEND, "text/plain", report), listOf(send.action, send.type, send.getStringExtra(Intent.EXTRA_TEXT)))
    }

    // ------------------------------------------- large text, sideways, in the dark

    @Config(qualifiers = "w360dp-h640dp")
    @Test fun connect_reachable_at_200() {
        graph(); show(DeviceConfigurationOverride.FontScale(2f))
        field("Address of Nous").performTextReplacement("https://nous.example-tailnet.ts.net")
        val shown = mutableListOf<TextLayoutResult>().also { rule.onAllNodes(hasSetTextAction())[0].fetchSemanticsNode().config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
        assertEquals("the whole address can be read", 2, shown.lineCount)
        button("Connect").performScrollTo().assertIsDisplayed().assertIsEnabled()
    }

    @Test fun settings_value_goes_under_its_label_at_200() {
        graph("https://nous.example.ts.net", paired = true); graph.settings.firebaseOptions = options; route = Route.Settings
        var size by mutableStateOf(1f)
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(size)) { CompanionApp(graph, route) { route = it } } }
        fun under(below: String, above: String) = bounds(below).top >= bounds(above).bottom
        val pairs = listOf("nous.example.ts.net" to "Address of Nous", "Send a test" to "On when Nous needs you", "Open web companion" to "Connection details")
        for ((right, left) in pairs) assertTrue("$right beside $left", bounds(right).left >= bounds(left).right && !under(right, left))
        rule.runOnIdle { size = 2f }
        for ((right, left) in pairs) assertTrue("$right under $left", under(right, left))
        val wide = listOf("Connection details", "Open web companion").map { button(it).getUnclippedBoundsInRoot().width }
        assertEquals("as wide as the page", listOf(358f, 358f), wide.map { it.value })
        rule.onNodeWithText("Version", substring = true).performScrollTo().assertIsDisplayed()
    }

    @Test fun the_distances_of_the_forms_are_the_drawn_ones() {
        graph(); show()
        fun gap(above: String, below: String) = (bounds(below).top - bounds(above).bottom).value
        assertEquals("the page's name to the fields", 24f, gap("The device reaches Nous through Tailscale. Keep Tailscale on while you use the app.", "Address of Nous") - 2f, 0.6f)
        assertEquals("from field to field", 20f, gap("Tailscale shows it. It ends in ts.net.", "Name of this device") - 2f, 0.6f)
    }

    /** A dialog is a window of its own and takes the text size from the phone, not from the screen below it. */
    @Test fun the_question_before_removing_fits_at_200() {
        org.robolectric.RuntimeEnvironment.setFontScale(2f)
        graph(base, paired = true); route = Route.Settings; show()
        button("Remove this device").performScrollTo().performClick()
        for (answer in listOf("Remove", "Keep it")) {
            assertTrue("$answer is in large text", button(answer).assertIsDisplayed().getUnclippedBoundsInRoot().height.value > 52f)
        }
    }

    @Test fun a_nous_that_does_not_answer_right_now_does_not_send_one_to_tailscale() {
        answer = { if (it == "/a2ui/surfaces") json(502, "") else null }
        graph(base, paired = true); graph.settings.firebaseOptions = options; show()
        rule.runOnIdle { graph.engine.connect() }
        waitForText("Nous is not answering right now. The app tries again by itself.")
        rule.onNodeWithText("Tailscale", substring = true).assertDoesNotExist()
        rule.onNodeWithText("still arrive", substring = true).assertDoesNotExist()   // nobody is there to send them

        server.close()   // nothing listens there any more
        rule.runOnIdle { graph.engine.connect() }
        waitForText("Check that Tailscale is on, then try again. Notifications still arrive while you're away.")
        rule.onNodeWithText("Nous is not answering", substring = true).assertDoesNotExist()
    }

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
        reach(PairingWords.INBOX_NOT_PAIRED_TITLE, "Pair this device")
        answer = { if (it == "/a2ui/surfaces") json(403, rejected) else null }
        rule.runOnIdle { graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "My phone", null), base); graph.engine.connect() }
        reach(PairingWords.INBOX_UNPAIRED_TITLE, "Pair this device")
        answer = { if (it == "/a2ui/surfaces") json(403, notPaired) else null }   // as when cards are switched off
        rule.runOnIdle { graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "My phone", null), base); graph.engine.connect() }
        reach(PairingWords.UNCHECKED_TITLE, "Try again")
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

    @Test fun every_word_can_be_read_in_the_dark() {
        answer = { if (it == "/health") json(502, "") else null }
        graph(); show(DeviceConfigurationOverride.DarkMode(true))
        field("Address of Nous").performTextReplacement(base)
        button("Connect").performClick()
        waitForText("HTTP 502")
        assertReadable("Connect, not answered")
        field("Address of Nous").performTextReplacement("nous")
        assertReadable("Connect, wrong address")
        answer = { if (it == "/a2ui/devices/redeem") json(404, """{"error":"that code is not valid"}""") else null }
        rule.onAllNodes(hasSetTextAction())[0].performTextReplacement("https://")
        connect()
        field("Code from the dashboard").performTextInput("K7QM-2XRD")
        button("Pair this device").performClick()
        waitFor { graph.pairing.state.isError }
        assertReadable("Pair, refused")
        answer = { null }
        rule.onNode(hasSetTextAction()).performTextReplacement("K7QM-2XRD")
        button("Pair this device").performClick()
        waitForText("Settings")
        button("Settings").performClick()
        rule.runOnIdle { graph.engine.stop() }   // Connect started it; a change between picture and texts would compare two states
        assertReadable("Settings")
        rule.runOnIdle { graph.credential.clear() }
        assertReadable("Settings, not paired")
        button("Connection details").performScrollTo().performClick()
        assertReadable("Connection details")
        answer = { if (it == "/a2ui/surfaces") json(503, "") else null }
        rule.runOnIdle { route = Route.Inbox; graph.engine.connect() }
        waitForText("Can't reach Nous")
        rule.runOnIdle { graph.engine.stop() }   // no retry under the picture
        assertReadable("Not connected")
    }
}
