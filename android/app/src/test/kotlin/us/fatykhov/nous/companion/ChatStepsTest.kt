package us.fatykhov.nous.companion

import android.os.SystemClock
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasScrollAction
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.test.swipeUp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.height
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowSystemClock
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.Step
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Details
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyWords
import us.fatykhov.nous.companion.ui.StepsDone
import us.fatykhov.nous.companion.ui.StepsPanel
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.Working
import java.time.Duration

/** The one line of a reply and the panel with its steps. The words and times themselves are tested against the shared cases in the core. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w800dp-h1600dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatStepsTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private var steps by mutableStateOf<Steps?>(null)
    private var ended by mutableStateOf(false)
    private var wide by mutableStateOf(false)
    private var open by mutableStateOf(false)
    private var shown = 0
    private fun step(label: String, seconds: Double, state: String = "done", detail: String? = null) = Step("k", label, detail, state, seconds, 1)
    private fun of(seconds: Double, vararg items: Step) = Steps(seconds, items.toList(), SystemClock.elapsedRealtime())
    private fun line() {
        rule.setContent { NousThemed(Themes.day) { Box(Modifier.size(if (wide) 640.dp else 340.dp, 400.dp)) {
            if (ended) StepsDone(steps!!, copy = ReplyWords(2, "some words", listOf("some words"), graph.sounds), open = open, details = { open = !open }) { shown++ } else Working("Nous is thinking", null, steps, writing = false, open = open) { open = !open }
        } } }
        rule.waitForIdle()
    }
    private val graph by lazy { AppGraph(ApplicationProvider.getApplicationContext(), FakeBox()) }
    private fun panel(high: Int = 1500) {
        rule.setContent { NousThemed(Themes.day) { Box(Modifier.size(340.dp, high.dp)) {
            StepsPanel(graph, ChatMessage(2, "assistant", "companion", if (ended) "done" else "running", 1, null, "s", "2026-12-24T12:00:00+00:00", null, emptyList()).copy(steps = steps), null) { open = !open }
        } } }
        rule.waitForIdle()
    }
    private fun later(seconds: Long) { ShadowSystemClock.advanceBy(Duration.ofSeconds(seconds)); rule.mainClock.advanceTimeBy(1_100); rule.waitForIdle() }
    private fun silent(words: String) = rule.onAllNodesWithText(words, substring = true, useUnmergedTree = true).assertCountEquals(0)
    private fun bounds(words: String) = rule.onNodeWithText(words, useUnmergedTree = true).getUnclippedBoundsInRoot()

    @Test fun one_line_names_the_running_step_and_counts_the_whole_time() {
        line()
        rule.onNodeWithText("Nous is thinking").assertExists(); silent("Details")
        steps = of(13.0, step("Looked in memory", 2.0), step("Searching the web", 11.0, "running", "To find a cabin"))
        rule.onNodeWithText("Searching the web").assertTextContains("13 sec")   // one stop for a screen reader
        silent("Looked in memory"); silent("To find a cabin")
        later(5)
        rule.onNodeWithText("Searching the web").assertTextContains("18 sec")
        assertTrue("the time below the words", bounds("18 sec").top >= bounds("Searching the web").bottom)
        val top = bounds("Searching the web").top
        steps = of(20.0, step("Looked in memory", 2.0), step("Searched the web for a very long time in many places", 18.0))   // the server's word counts
        rule.onNodeWithText("Nous is working").assertTextContains("20 sec")
        assertEquals(top, bounds("Nous is working").top)
        steps = of(20.0, step("Searching the web for a very long time in many places", 18.0, "running"))
        rule.waitForIdle()
        assertEquals("one line, however long", top, bounds("Searching the web for a very long time in many places").top)
        wide = true
        rule.waitForIdle()
        assertTrue("beside the words where there is room", bounds("20 sec").left > bounds("Searching the web for a very long time in many places").right)
    }

    @Test @Config(fontScale = 2f) fun with_very_large_letters_details_stands_below_the_step() {
        steps = of(13.0, step("Searching the web for a cabin", 11.0, "running"))
        line()
        assertTrue(bounds("Details").top >= bounds("13 sec").bottom); assertEquals(bounds("13 sec").left.value, bounds("Details").left.value, 1f)
        assertTrue("the whole rest of the line is for the step", bounds("Searching the web for a cabin").right > 320.dp)
    }

    @Test fun a_slow_step_says_so() {
        steps = of(59.0, step("Using the browser", 59.0, "running"))
        line()
        silent("taking long")
        later(2)
        rule.onNodeWithText("This step is taking long.").assertExists()
    }

    @Test fun details_says_whether_it_is_open() {
        steps = of(20.0, step("Looked in memory", 2.0), step("Used the browser", 10.0, "failed"))
        ended = true
        line()
        rule.onNodeWithText("2 steps, 20 sec.").assertExists()
        rule.onAllNodes(hasClickAction()).assertCountEquals(4)   // "Copy", "Read aloud", this and what did not work
        rule.onNodeWithText("Details").assertHeightIsAtLeast(48.dp).assert(SemanticsMatcher.keyIsDefined(SemanticsActions.Expand)).performClick()
        assertTrue(open)
        rule.onNodeWithText("Details").assert(SemanticsMatcher.keyIsDefined(SemanticsActions.Collapse)).performClick()
        assertTrue(!open)
        silent("Looked in memory")
        later(30)
        rule.onNodeWithText("2 steps, 20 sec.").assertExists()
    }

    @Test fun what_did_not_work_is_named_below_the_line_and_opens_its_step() {
        steps = of(20.0, step("Looked in memory", 2.0), step("Used the browser", 10.0, "failed", "To find a cabin")); ended = true
        line()
        silent("To find a cabin")
        val buttons = bounds("Details"); val copy = bounds("Copy")
        rule.onNodeWithText("1 step did not work: Used the browser.").assertHeightIsAtLeast(48.dp).performClick()
        assertEquals(1, shown); assertTrue("Details is the other button", !open)
        steps = of(20.0, step("Looked for a saved copy of a page that has moved to another place, with many words. ".repeat(3), 10.0, "failed"))
        rule.waitForIdle()
        assertEquals("a long one moves nothing", listOf(buttons, copy), listOf(bounds("Details"), bounds("Copy")))
        steps = of(20.0, step("Looked in memory", 2.0, "failed"), step("Used the browser", 10.0, "failed")); rule.waitForIdle()
        rule.onNodeWithText("2 steps did not work.").assertExists()
        steps = of(20.0, step("Looked in memory", 2.0)); rule.waitForIdle()
        silent("did not work")
    }

    @Test fun the_panel_brings_the_step_into_view_that_was_asked_for_each_time() {
        fun seen(words: String) = bounds(words).let { it.height > 0.dp && it.top >= 0.dp && it.bottom <= 400.dp }
        steps = of(90.0, *Array(30) { step("Step $it", 1.0, if (it == 15) "failed" else "done") }); ended = true
        graph.details = Details(2, step = steps!!.firstFailed)
        panel(400)
        assertTrue("it opens there", seen("Step 15. It did not work.")); assertEquals(Details(2), graph.details)
        assertTrue("not at the very edge", bounds("Step 15. It did not work.").bottom <= 352.dp)
        repeat(4) { rule.onNode(hasScrollAction()).performTouchInput { swipeDown() } }; rule.waitForIdle()
        assertTrue("the reader may go on", seen("Step 0"))
        rule.runOnIdle { graph.details = Details(2, step = 15) }; rule.waitForIdle()
        assertTrue("again", seen("Step 15. It did not work."))
    }

    @Test fun the_panel_has_every_step_and_ends_with_the_rest_of_the_time() {
        steps = of(13.0, step("Looked in memory", 2.0), step("Read a page", 1.0, "stopped"), step("Used the browser", 4.0, "failed"), step("Searching the web", 6.0, "running", "To find a cabin"))
        panel()
        rule.onNodeWithText("What Nous is doing").assertExists()
        rule.onNodeWithText("Looked in memory").assertTextContains("2 sec")
        rule.onNodeWithText("Read a page. Stopped.").assertExists(); rule.onNodeWithText("Used the browser. It did not work.").assertTextContains("4 sec")
        rule.onNodeWithText("Searching the web").assertTextContains("To find a cabin")
        silent("Thinking and writing")
        later(5)
        rule.onNodeWithText("Searching the web").assertTextContains("11 sec"); rule.onNodeWithText("Looked in memory").assertTextContains("2 sec")
        steps = of(20.0, step("Looked in memory", 2.0), step("Searched the web", 10.0)); ended = true
        rule.onNodeWithText("What Nous did").assertExists()
        rule.onNodeWithText("Thinking and writing").assertTextContains("8 sec")
        rule.onNodeWithText("Close").assertHeightIsAtLeast(48.dp).performClick()
        assertTrue(open)
    }

    @Test fun a_reply_that_took_no_time_has_a_panel_too() {
        steps = of(0.0, step("Looked in memory", 0.0)); ended = true
        panel()
        rule.onNodeWithText("Looked in memory").assertTextContains("under 1 sec")
    }

    @Test fun new_steps_are_followed_only_from_the_end_of_the_list() {
        fun many(n: Int) = of(90.0, *Array(n) { step("Step $it", 1.0) }, step("Now $n", 3.0, "running"))
        fun seen(words: String) = bounds(words).let { it.height > 0.dp && it.top >= 0.dp && it.bottom <= 400.dp }
        steps = many(20)
        panel(400)
        assertTrue("it opens at the first", seen("Step 0"))
        steps = many(21); rule.waitForIdle()
        assertTrue("and stays there", seen("Step 0"))
        repeat(3) { rule.onNode(hasScrollAction()).performTouchInput { swipeUp() } }; rule.waitForIdle()
        steps = many(25); rule.waitForIdle()
        assertTrue("followed", seen("Now 25"))
    }
}
