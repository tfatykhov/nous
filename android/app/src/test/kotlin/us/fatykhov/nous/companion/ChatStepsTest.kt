package us.fatykhov.nous.companion

import android.os.SystemClock
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.dp
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Step
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.StepsDone
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.Working
import java.time.Duration
import org.robolectric.shadows.ShadowSystemClock

/** What a reply has done, below its words. The words and times themselves are tested against the shared cases in the core. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h1600dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatStepsTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private var steps by mutableStateOf(of(0.0))
    private var canStop by mutableStateOf(true)
    private fun step(label: String, seconds: Double, state: String = "done", detail: String? = null) = Step("k", label, detail, state, seconds, 1)
    private fun of(seconds: Double, vararg items: Step) = Steps(seconds, items.toList(), SystemClock.elapsedRealtime())
    private fun show(ended: Boolean = false) {
        rule.setContent { NousThemed(Themes.day) { Column(Modifier.width(340.dp)) { if (ended) StepsDone(steps) else Working("", null, steps, writing = false, canStop) } } }
        rule.waitForIdle()
    }
    private fun later(seconds: Long) { ShadowSystemClock.advanceBy(Duration.ofSeconds(seconds)); rule.mainClock.advanceTimeBy(1_100); rule.waitForIdle() }
    private fun says(words: String) = rule.onNodeWithText(words, useUnmergedTree = true).assertExists()
    private fun silent(words: String) = rule.onAllNodesWithText(words, substring = true, useUnmergedTree = true).assertCountEquals(0)

    @Test fun the_running_step_and_the_whole_count_on_and_the_others_stand() {
        steps = of(13.0, step("Looked in memory", 2.0), step("Searching the web", 11.0, "running", "To find a cabin"))
        show()
        rule.onNodeWithText("Nous is working").assertTextContains("13 sec")
        rule.onNodeWithText("Looked in memory").assertTextContains("2 sec")
        rule.onNodeWithText("To find a cabin").assertTextContains("Searching the web")   // one stop for a screen reader
        later(5)
        rule.onNodeWithText("Nous is working").assertTextContains("18 sec")
        says("16 sec"); says("2 sec")
        steps = of(20.0, step("Looked in memory", 2.0), step("Searching the web", 17.0, "running"))   // the server's word counts
        rule.waitForIdle()
        says("20 sec"); says("17 sec")
    }

    @Test fun a_slow_step_says_what_can_be_done() {
        steps = of(59.0, step("Using the browser", 59.0, "running"))
        show()
        silent("taking long")
        later(2)
        says("This step is taking long. You can wait or press Stop.")
        canStop = false
        says("This step is taking long.")
    }

    @Test fun earlier_steps_are_behind_a_button() {
        steps = of(30.0, *Array(5) { step("Step $it", 1.0) }, step("Now", 3.0, "running"))
        show()
        silent("Step 1"); says("Step 2")
        rule.onNodeWithText("Show 2 earlier steps").assertHeightIsAtLeast(48.dp).performClick()
        says("Step 0"); says("Step 1")
        rule.onNodeWithText("Hide 2 earlier steps").performClick()
        silent("Step 1")
        steps = of(30.0, *Array(4) { step("Step $it", 1.0) }, step("Now", 3.0, "running"))
        says("Show 1 earlier step")
    }

    @Test fun a_step_that_did_not_work_says_so() {
        steps = of(9.0, step("Used the browser", 5.0, "failed"), step("Read a page", 1.0, "stopped"))
        show()
        says("Used the browser. It did not work."); says("Read a page. Stopped.")
    }

    @Test fun an_ended_reply_opens_to_all_its_steps_and_no_time_goes_on() {
        steps = of(20.0, step("Looked in memory", 2.0), step("Used the browser", 10.0, "failed"))
        show(ended = true)
        says("2 steps, 20 sec. 1 did not work.")
        silent("Looked in memory")
        rule.onNodeWithText("Show steps").assertHeightIsAtLeast(48.dp).performClick()
        rule.onNodeWithText("Used the browser. It did not work.").assertTextContains("10 sec")
        rule.onNodeWithText("Thinking and writing").assertTextContains("8 sec")
        later(30)
        says("2 steps, 20 sec. 1 did not work.")
        rule.onNodeWithText("Hide steps").performClick()
        silent("Looked in memory")
        rule.onAllNodes(hasClickAction()).assertCountEquals(1)
    }

    @Test fun a_reply_that_took_no_time_can_be_opened() {
        steps = of(0.0, step("Looked in memory", 0.0))
        show(ended = true)
        rule.onNodeWithText("Show steps").performClick()
        rule.onNodeWithText("Looked in memory").assertTextContains("under 1 sec")
    }
}
