package us.fatykhov.nous.companion

import android.content.ClipboardManager
import android.os.Build
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.util.ReflectionHelpers
import us.fatykhov.nous.companion.core.Markdown
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.catalog.MarkdownBlocks

/** What Nous puts into a fence: a text to send on, or code. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xxhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ReplyFenceTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val draft = "Hi Ann,\n\nthe kiln is free from Tuesday on, so we can fire the large bowls then, if the glaze is dry.\n\nBob"

    private fun show(text: String, reply: Boolean = true, growing: Boolean = false) = rule.setContent { NousThemed(Themes.day) { Box(Modifier.width(360.dp)) {
        MarkdownBlocks(Markdown.parse(text, tables = true, quotes = true), Themes.day.text, NousType.body, reply = reply, growing = growing) { }
    } } }
    private fun layout(text: String) = mutableListOf<TextLayoutResult>().also { rule.onNodeWithText(text).fetchSemanticsNode().config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
    private fun copied() = rule.activity.getSystemService(ClipboardManager::class.java).primaryClip?.getItemAt(0)?.text?.toString()
    private val sideways get() = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.HorizontalScrollAxisRange))

    @Test fun a_draft_reads_like_the_reply_and_is_copied_as_it_is() {
        show("Here it is:\n\n```\n$draft\n```")
        val style = layout(draft).layoutInput.style
        assertEquals(NousType.body.fontSize to NousType.body.fontFamily, style.fontSize to style.fontFamily)
        sideways.assertCountEquals(0)
        val button = rule.onNodeWithContentDescription("Copy this text").assertHeightIsAtLeast(48.dp)
        assertTrue("above the text", button.getUnclippedBoundsInRoot().bottom <= rule.onNodeWithText(draft).getUnclippedBoundsInRoot().top)
        button.performClick()
        assertEquals(draft, copied())
        rule.onAllNodesWithText("Copied").assertCountEquals(0)   // Android says it
    }

    @Test fun code_keeps_its_letters_and_names_its_language() {
        val code = "print('" + "a long line ".repeat(9) + "')"
        show("```python\n$code\n```")
        rule.onNodeWithText("python").assertExists()
        assertEquals(FontFamily.Monospace, layout(code).layoutInput.style.fontFamily)
        assertTrue("a long line is wrapped", layout(code).lineCount > 1)
        sideways.assertCountEquals(0)
        rule.onNodeWithContentDescription("Copy this code").performClick()
        assertEquals(code, copied())
    }

    @Test fun what_is_aligned_moves_sideways_and_is_not_wrapped() {
        val lines = "name" + " ".repeat(30) + "price" + " ".repeat(30) + "place\nbowl" + " ".repeat(30) + "12"
        show("```text\n$lines\n```")
        sideways.assertCountEquals(1)
        assertEquals(2, layout(lines).lineCount)
    }

    @Test fun before_android_13_the_button_says_it_for_two_seconds() {
        ReflectionHelpers.setStaticField(Build.VERSION::class.java, "SDK_INT", 32)
        try {
            show("```\nnpm i\n```")
            rule.mainClock.autoAdvance = false
            rule.onNodeWithContentDescription("Copy this code").performClick()
            rule.mainClock.advanceTimeBy(500)
            rule.onNodeWithText("Copied").assertExists()
            rule.mainClock.advanceTimeBy(2_000)
            rule.onAllNodesWithText("Copied").assertCountEquals(0)
            rule.onNodeWithContentDescription("Copy this code").assertExists()
        } finally { ReflectionHelpers.setStaticField(Build.VERSION::class.java, "SDK_INT", 34) }
    }

    @Test fun what_is_still_being_written_cannot_be_copied_yet() {
        show("```\nnpm i\n```\nand\n```\nnpm run", growing = true)
        rule.onAllNodesWithContentDescription("Copy this code").assertCountEquals(2)
        rule.onAllNodesWithContentDescription("Copy this code")[0].assertIsEnabled()
        rule.onAllNodesWithContentDescription("Copy this code")[1].assertIsNotEnabled().performClick()
        assertEquals(null, copied())
    }

    @Test fun a_quote_is_copied_as_words_and_only_the_outermost_one() {
        show("Here:\n\n> Hi, it's **Bob**.\n>\n> > Are you in?\n\nAnd:\n\n> Be", growing = true)
        val buttons = rule.onAllNodesWithContentDescription("Copy this quote")
        buttons.assertCountEquals(2)
        buttons[1].assertIsNotEnabled()
        buttons[0].assertHeightIsAtLeast(48.dp).performClick()
        assertEquals("Hi, it's Bob.\n\nAre you in?", copied())
        assertEquals("at the right", 360f, buttons[0].getUnclippedBoundsInRoot().right.value, 1f)
    }

    @Test fun a_card_keeps_its_quote() {
        show("> Hi", reply = false)
        rule.onAllNodesWithText("Copy").assertCountEquals(0)
    }

    @Test fun a_card_keeps_its_code_block() {
        show("```\n$draft\n```", reply = false)
        assertNotEquals(NousType.body.fontFamily, layout(draft).layoutInput.style.fontFamily)
        rule.onAllNodesWithText("Copy").assertCountEquals(0)
    }
}
