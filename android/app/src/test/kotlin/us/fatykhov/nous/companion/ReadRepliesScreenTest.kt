package us.fatykhov.nous.companion

import android.content.Context
import android.media.AudioManager
import android.view.accessibility.AccessibilityManager
import androidx.activity.ComponentActivity
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.platform.WindowInfo
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.ForcedSize
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsOff
import androidx.compose.ui.test.assertIsOn
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isToggleable
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.then
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Settings
import us.fatykhov.nous.companion.ui.ChatPlace
import us.fatykhov.nous.companion.ui.ChatScreen
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Themes
import java.net.InetAddress
import java.util.concurrent.CopyOnWriteArrayList

/** The switch "Read replies aloud": where it stands, and that the chat, the voice and the screen are joined to it. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ReadRepliesScreenTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { it == "localhost" })
    private val asked = CopyOnWriteArrayList<String>()
    /** The questions, by their client_id, each with how its reply is. */
    private val talk = CopyOnWriteArrayList<Pair<String, String>>()
    @Volatile private var voice = """{"provider":"deepgram","voice":"v","usable":true,"voices":[{"id":"v","name":"Vera"}]}"""
    private fun answer(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun page() = talk.withIndex().joinToString(",") { (i, one) ->
        """{"id":${2 * i + 1},"role":"user","origin":"companion","status":"done","client_id":"${one.first}","session":"s","at":"2030-01-02T10:00:00+00:00","parts":[{"type":"text","text":"What is open?"}]},
           {"id":${2 * i + 2},"role":"assistant","origin":"companion","status":${one.second},"reply_to":${2 * i + 1},"session":"s","at":"2030-01-02T10:00:00+00:00","parts":[{"type":"text","text":"The market is open."}]}"""
    }
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                asked += "${request.method} ${request.url.encodedPath}"
                return when {
                    request.target == "/conversation/voice" && request.method == "GET" -> answer(200, voice)
                    request.target == "/conversation/voice" -> answer(202, "")   // the first piece is not written yet
                    request.method == "POST" -> { talk += Json.parseToJsonElement(request.body!!.utf8()).jsonObject["client_id"]!!.stringOrNull!! to WORKS; answer(202, """{"id":${2 * talk.size}}""") }
                    else -> { Thread.sleep(30); answer(200, """{"rev":"r${talk.hashCode()}","reset":false,"more":false,"messages":[${page()}]}""") }
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }

    @After fun close() { graph.chat.onScreen(false); graph.sounds.clear(); server.close() }

    private fun open(fontScale: Float = 1f, size: DpSize = DpSize(390.dp, 844.dp), window: Int? = null) {
        graph.settings.baseUrl = "http://localhost:${server.port}"
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), graph.settings.baseUrl))
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.ForcedSize(size) then DeviceConfigurationOverride.FontScale(fontScale)) {
            NousThemed(Themes.day) { CompositionLocalProvider(LocalWindowInfo provides (window?.let { wide(it) } ?: LocalWindowInfo.current)) { ChatScreen(graph, { graph.chat }, ChatPlace(), openCard = {}, openCards = {}, openSettings = {}) } }
        } }
        wait("the voice") { graph.chat.state == ChatState.LIVE && graph.sounds.chosen != null }
    }
    private fun wide(width: Int) = object : WindowInfo { override val isWindowFocused = true; override val containerSize = IntSize(width, 800); override val containerDpSize = DpSize(width.dp, 800.dp) }
    private fun wait(what: String, true_: () -> Boolean) {
        val end = System.currentTimeMillis() + 10_000
        while (true) { rule.waitForIdle(); if (true_()) return; assertTrue("never: $what", System.currentTimeMillis() < end); Thread.sleep(10) }
    }
    private val switch get() = rule.onNode(hasText("Read replies aloud") and isToggleable())
    private fun send() { val before = talk.size; rule.runOnIdle { graph.chat.draft = "What is open?" }; rule.onNodeWithText("Send").performClick(); wait("it was sent") { talk.size == before + 1 && graph.chat.messages.size == 2 * talk.size } }
    /** How the last reply is now. */
    private fun turns(how: String) { talk[talk.lastIndex] = talk.last().first to how }
    private fun turned(how: String) { turns(how); wait("the news") { graph.chat.messages.last().let { if (how == DONE) !it.running else it.voiceReady } } }

    @Test fun switched_on_the_reply_to_ones_message_begins_by_itself_and_the_switch_is_kept() {
        open()
        switch.assertIsOff(); send(); turned(READY)
        assertNull("switched off", graph.sounds.reading); assertFalse(graph.awaited)
        turned(DONE); switch.performClick(); rule.waitForIdle(); switch.assertIsOn()
        assertTrue(Settings(ctx).readReplies)
        send(); assertTrue(graph.awaited); assertNull(graph.sounds.reading)
        turned(READY); wait("it begins") { graph.sounds.reading == 4L }
        assertTrue(graph.sounds.byItself); assertFalse(graph.awaited)
        rule.onNodeWithContentDescription("Stop reading").performClick(); rule.waitForIdle()
        assertNull(graph.sounds.reading); switch.assertIsOn()
        turned(DONE); assertNull("not anew", graph.sounds.reading)
    }

    @Test fun what_got_ready_while_the_app_was_left_stays_silent() {
        open(); switch.performClick(); send()
        rule.activityRule.scenario.moveToState(Lifecycle.State.CREATED); turns(READY); Thread.sleep(100)
        rule.activityRule.scenario.moveToState(Lifecycle.State.RESUMED)
        wait("the news") { graph.chat.messages.last().voiceReady }
        assertNull(graph.sounds.reading); assertFalse(graph.awaited)
        turned(DONE); assertNull(graph.sounds.reading)
        send(); turned(READY); wait("the next one") { graph.sounds.reading == 4L }
    }

    @Test fun switching_off_ends_what_began_by_itself() {
        open(); switch.performClick(); send(); turned(READY); wait("it begins") { graph.sounds.reading == 2L }
        switch.performClick(); rule.waitForIdle()
        assertNull(graph.sounds.reading)
    }

    @Test fun with_a_screen_reader_it_is_off_and_says_why() {
        open(); switch.performClick(); send()
        rule.runOnIdle { shadowOf(ctx.getSystemService(AccessibilityManager::class.java)).setTouchExplorationEnabled(true) }
        rule.waitForIdle()
        switch.assertIsOff().assertIsNotEnabled(); rule.onNodeWithText("Off while the screen reader is on", substring = true).assertExists()
        turned(DONE); assertNull(graph.sounds.reading); assertFalse(graph.awaited)
        rule.runOnIdle { shadowOf(ctx.getSystemService(AccessibilityManager::class.java)).setTouchExplorationEnabled(false) }
        rule.waitForIdle(); switch.assertIsOn().assertIsEnabled()
    }

    @Test fun without_anything_that_could_read_there_is_no_switch() {
        voice = """{"provider":"device","voice":"v","usable":false}"""
        open(); switch.assertDoesNotExist()
        assertTrue("Attach stands beside the field", attach.bottom > field.top)
    }

    @Test fun attach_goes_on_when_the_switch_comes() {
        open(); rule.runOnIdle { graph.sounds.closed() }; rule.waitForIdle()
        switch.assertDoesNotExist(); rule.onNodeWithText("Attach").performClick()
        val before = attach; rule.runOnIdle { graph.sounds.look() }; wait("the switch") { graph.sounds.chosen != null }
        switch.assertExists(); assertTrue("it has moved", attach.top < before.top)
        rule.onNodeWithText("Files").assertExists()
    }

    private val attach get() = rule.onNodeWithText("Attach").getUnclippedBoundsInRoot()
    private val field get() = rule.onNodeWithContentDescription("Message to Nous").getUnclippedBoundsInRoot()

    private fun stands(fontScale: Float, width: Int, beside: Boolean, window: Int? = null) {
        open(fontScale, DpSize(width.dp, 760.dp), window)
        val at = switch.getUnclippedBoundsInRoot()
        assertTrue("above the field", at.bottom <= field.top && attach.bottom <= field.top)
        assertTrue("inside, $at", at.left >= 0.dp && at.right <= width.dp)
        assertEquals("beside Attach: $at, $attach", beside, at.top < attach.bottom && at.left >= attach.right)
        rule.onNodeWithTag("switch", useUnmergedTree = true).getUnclippedBoundsInRoot().let { assertTrue("whole, $it", it.right - it.left >= 50.dp && it.right <= width.dp) }
        if (beside) assertTrue("at the right edge, $at", at.right >= (width - 20).dp)
    }
    @Test fun it_stands_beside_attach() = stands(1f, 390, beside = true)
    @Test fun it_stands_beside_attach_on_a_small_phone() = stands(1.15f, 360, beside = true)
    @Test fun it_stands_beside_attach_with_large_letters() = stands(1.5f, 360, beside = true)
    @Test fun in_a_narrow_pane_of_a_tablet_the_switch_keeps_its_room() = stands(2f, 360, beside = false, window = 1280)
    @Test fun with_the_largest_letters_it_stands_below() = stands(2f, 360, beside = false)

    private companion object {
        const val WORKS = "\"running\""
        const val READY = "\"running\",\"voice_ready\":true"
        const val DONE = "\"done\""
    }
}
