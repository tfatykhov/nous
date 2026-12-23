package us.fatykhov.nous.companion

import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Markdown
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.catalog.Cell
import us.fatykhov.nous.companion.ui.catalog.MarkdownBlocks
import us.fatykhov.nous.companion.ui.catalog.isToken
import us.fatykhov.nous.companion.ui.catalog.tableWidths

/** A table in a reply. The table of a card has its tests with the cards. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xxhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class TableTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val links = mutableListOf<String>()
    private var words by mutableStateOf("")
    private fun show(text: String, room: Dp = 300.dp) {
        words = text
        rule.setContent { NousThemed(Themes.day) { Box(Modifier.width(room)) {
            MarkdownBlocks(Markdown.parse(words, tables = true, quotes = true), Themes.day.text, NousType.body) { links += it }
        } } }
        rule.waitForIdle()
    }
    private fun bounds(text: String) = rule.onNodeWithText(text, useUnmergedTree = true).getUnclippedBoundsInRoot()
    private val sideways get() = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.HorizontalScrollAxisRange))
    private val scrolled get() = sideways.fetchSemanticsNode().config[SemanticsProperties.HorizontalScrollAxisRange]

    private fun cells(vararg text: String) = text.map { Cell(AnnotatedString(it), isToken(it), Color.Black) }
    /** A character is 10 wide. */
    private val tens = { _: Boolean, text: AnnotatedString -> (text.length * 10).dp }

    @Test fun columns_stand_where_the_reply_put_them() {
        show("| Cabin | Water | Price |\n|:--|:-:|--:|\n| **Birch** | near | 96 |\n| Alder | 5 km | 1,204 |")
        assertEquals(bounds("Cabin").left, bounds("Birch").left)
        assertEquals(bounds("Birch").top, bounds("96").top)
        assertEquals("figures end at one edge, that of the text", 300f, bounds("96").right.value, 1f)
        assertEquals(bounds("1,204").right, bounds("96").right)
        rule.onAllNodesWithText("*", substring = true).assertCountEquals(0)
        assertEquals("what fits does not move sideways", 0f, scrolled.maxValue())
    }

    /** The same drawing, for the other blocks that hold blocks. */
    @Test fun a_quote_stands_indented_and_is_named_for_a_screen_reader() {
        show("Before\n\n> **First** line\n>\n> Second\n\nAfter")
        rule.onNodeWithText("Quote").assertExists()
        assertEquals(bounds("First line").left, bounds("Second").left)
        assertEquals("indented", 14f, (bounds("Second").left - bounds("After").left).value, 0.5f)
        rule.onAllNodesWithText(">", substring = true).assertCountEquals(0)
    }

    @Test fun each_row_is_one_stop_for_a_screen_reader() {
        show("Before\n\n| a | b |\n|--|--|\n| c | d |\n| e | f |")
        for ((one, other) in listOf("a" to "b", "c" to "d", "e" to "f")) rule.onNode(hasText(one).and(hasText(other))).assertExists()
        rule.onAllNodes(hasText("a").and(hasText("c"))).assertCountEquals(0)
    }

    @Test fun a_short_row_ends_early_and_a_long_one_keeps_its_cells() {
        show("| a | b |\n|--|--|\n| one |\n| two | three | four |")
        assertEquals(bounds("a").left, bounds("one").left)
        assertTrue(bounds("four").left >= bounds("three").right)
    }

    @Test fun a_wide_table_moves_sideways_and_stays_there_while_the_reply_grows() {
        val row = List(5) { "some words of column $it" }.joinToString(" | ", "| ", " |")
        val table = "$row\n|--|--|--|--|--|\n$row"
        show(table)
        assertTrue(scrolled.maxValue() > 0f)
        sideways.performSemanticsAction(SemanticsActions.ScrollBy) { it(200f, 0f) }
        rule.waitForIdle()
        val at = scrolled.value()
        assertTrue(at > 0f)
        words = "$table\n| new | row |"
        rule.waitForIdle()
        rule.onNodeWithText("new", useUnmergedTree = true).assertExists()
        assertEquals(at, scrolled.value())
    }

    @Test fun columns_past_the_widest_table_are_named_as_missing() {
        val row = List(60) { "some more words in column $it" }.joinToString(" | ", "| ", " |")
        show("$row\n${"|--".repeat(60)}|\n" + "$row\n".repeat(40))
        val missing = rule.onNodeWithText("more columns are not shown.", substring = true).fetchSemanticsNode().config[SemanticsProperties.Text].single().text.substringBefore(" ").toInt()
        assertTrue("$missing", missing in 1..59)
        rule.onAllNodesWithText("some more words in column ${59 - missing}", useUnmergedTree = true).assertCountEquals(41)
        rule.onAllNodesWithText("some more words in column ${60 - missing}", useUnmergedTree = true).assertCountEquals(0)
    }

    @Test fun a_link_in_a_cell_opens() {
        show("| a |\n|--|\n| [its page](https://example.org/x) |")
        rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsActions.OnClick), useUnmergedTree = true).performSemanticsAction(SemanticsActions.OnClick)
        assertEquals(listOf("https://example.org/x"), links)
    }

    @Test fun columns_of_words_get_narrower_before_any_is_left_out() {
        val rows = List(3) { cells("a sentence with several words", "2026-12-23", "another sentence of many words") }
        fun of(most: Int) = tableWidths(3, rows, 300.dp, most.dp, false, HashMap(), tens).widths
        assertEquals(listOf(232.dp, 112.dp, 232.dp), of(576))
        assertEquals(listOf(108.dp, 112.dp, 108.dp), of(575))
        assertEquals("two columns fill the room", 300f, of(327).also { assertEquals(2, it.size) }.sumOf { it.value.toDouble() }.toFloat(), 0.01f)
    }

    @Test fun only_new_cells_are_measured_as_a_table_grows() {
        var measured = 0
        val known = HashMap<Pair<Boolean, AnnotatedString>, Dp>()
        fun grow(rows: Int) = tableWidths(3, listOf(cells("name", "price", "note")) + List(rows) { cells("name $it", "$it", "note $it") }, 300.dp, 2_730.dp, false, known) { h, t -> measured++; tens(h, t) }
        for (rows in 1..200) { grow(rows); assertEquals(3 + rows * 3, measured) }
    }
}
