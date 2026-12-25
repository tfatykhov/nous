package us.fatykhov.nous.companion

import android.graphics.Bitmap
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.RangeStrip
import us.fatykhov.nous.companion.core.Tone
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.catalog.Cell
import us.fatykhov.nous.companion.ui.catalog.LocalRoom
import us.fatykhov.nous.companion.ui.catalog.tableWidths

/** F128: the strip of a usual range in a table, and goals beside each other. A pixel is a dp here, and every number is made up. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w800dp-h1200dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class RangeStripTableTest {
    @get:Rule val rule = createComposeRule()
    private var room by mutableStateOf(500)
    private var scale by mutableStateOf(1f)
    private var card by mutableStateOf("a")
    private val t = Themes.day

    private fun show(vararg cards: Pair<String, String>) {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "https://nous.invalid"
        for ((id, parts) in cards) graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"$id","catalogId":"c","components":[$parts]}}""").jsonObject)
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(scale)) { NousThemed(t) {
            Box(Modifier.width(room.dp).background(t.surface).testTag("card")) {
                CompositionLocalProvider(LocalRoom provides room.dp, LocalSurfaceHost provides SurfaceHost(graph, card)) { Render("root", null, 0, emptyList()) }
            }
        } } }
    }
    private fun at(width: Int, size: Float = 1f) = rule.runOnIdle { room = width; scale = size }
    private fun bounds(text: String) = rule.onNodeWithText(text, useUnmergedTree = true).getUnclippedBoundsInRoot()
    private fun picture(): Bitmap = rule.onNodeWithTag("card").captureToImage().asAndroidBitmap()

    private fun table(range: String, first: String, second: String) = """{"id":"root","component":"DataTable",
        "columns":[{"key":"label","label":"Reading"},{"key":"now","label":"Night","align":"end"},{"key":"usual","label":"Usual range","secondary":true$range},{"key":"way","label":"Verdict","align":"end"}],
        "rows":[{"label":"Reading A","now":"90 ms","usual":"60 to 80 ms","way":"Higher","band":$first},{"label":"Reading B","now":"50 ms","usual":"40 to 65 ms or so","way":"Usual","band":$second}]}"""
    private val ranged = ""","range":"band""""

    /** Where the dots stand, from their left to their right edge, and at which height: the first row's is in the warning's colour, the second's in the good one's. */
    private fun dots() = picture().let { b -> listOf(t.warn, t.ok).map { ink ->
        val hits = (0 until b.width).flatMap { x -> (0 until b.height).filter { y -> b.getPixel(x, y) == ink.toArgb() }.map { x to it } }
        assertTrue("a dot is drawn", hits.isNotEmpty())
        Triple(hits.minOf { it.first }, hits.maxOf { it.first } + 1, hits.map { it.second }.average())
    } }

    @Test fun the_strip_stands_beside_the_words_where_the_table_has_room_and_under_them_elsewhere() {
        show("a" to table(ranged, """{"value":90,"low":60,"high":80,"tone":"warn"}""", """{"value":50,"low":40,"high":65,"tone":"ok"}"""))
        val words = listOf("60 to 80 ms", "40 to 65 ms or so")
        for ((i, dot) in dots().withIndex()) {
            val text = bounds(words[i])
            assertTrue("beside", dot.first >= bounds(words[1]).right.value && dot.third > text.top.value && dot.third < text.bottom.value)
        }
        // Both strips begin and end alike: as the cases say, the dots stand 0.885 and 0.423 from the left.
        val (first, second) = dots().map { (it.first + it.second) / 2.0 }
        val long = (first - second) / (0.885 - 0.423) + 14
        assertTrue("$long wide", long in 70.0..162.0)
        assertTrue("it ends before the next column", dots()[0].second <= bounds("Higher").left.value)

        at(326)
        for ((i, dot) in dots().withIndex()) assertTrue("under", dot.third > bounds(words[i]).bottom.value && dot.first < bounds(words[i]).right.value + 60)
        assertEquals("the words of a row stay on one line", bounds("Reading A").top, bounds(words[0]).top)
    }

    @Test fun strips_start_and_end_at_the_same_place_in_rows_with_words_of_different_length() {
        val band = """{"value":90,"low":60,"high":80,"tone":"""
        show("a" to table(ranged, """$band"warn"}""", """$band"ok"}"""))
        for (width in listOf(500, 326)) { at(width); val (first, second) = dots(); assertEquals("at $width", first.first, second.first) }
    }

    @Test fun numbers_that_make_no_strip_leave_the_table_as_it_was() {
        show("a" to table(ranged, "null", """{"value":"50","low":40,"high":65,"tone":"ok"}"""), "b" to table("", "null", "null"))
        for (width in listOf(500, 326)) {
            at(width); rule.runOnIdle { card = "a" }; val odd = picture()
            rule.runOnIdle { card = "b" }
            assertTrue("at $width", odd.sameAs(picture()))
        }
    }

    @Test fun a_strip_stands_under_its_words_where_another_text_would_have_to_break() {
        fun cell(text: String, strip: RangeStrip? = null) = Cell(AnnotatedString(text), false, Color.Black, strip)
        // Words without a strip may use the place of one.
        val rows = listOf(listOf(cell("a sentence with several words"), cell("1 to 2", RangeStrip(0.1, 0.9, 0.5, Tone.OK))), listOf(cell("other"), cell("not known yet")))
        fun words(room: Int) = tableWidths(2, rows, room.dp, 2_000.dp, false, HashMap()) { _, text -> (text.length * 10).dp }.words   // a character is 10 wide
        assertEquals(60.dp, words(290 + 60 + 80 + 24))
        assertNull(words(290 + 60 + 80 + 23))
    }

    @Test fun a_table_inside_a_card_does_not_move_sideways_for_its_strip() {
        show("a" to """{"id":"root","component":"Card","child":"table"},""" + table(ranged, """{"value":90,"low":60,"high":80,"tone":"warn"}""", """{"value":50,"low":40,"high":65,"tone":"ok"}""").replace(""""id":"root"""", """"id":"table""""))
        for (width in 420..520 step 4) {
            at(width)
            assertEquals("at $width", 0f, rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.HorizontalScrollAxisRange)).fetchSemanticsNode().config[SemanticsProperties.HorizontalScrollAxisRange].maxValue())
        }
    }

    private fun goal(id: String, note: String) = """{"id":"$id","component":"ScoreCard","title":"Goal $id","status":"on track","tone":"ok","value":"7","items":[{"label":"Now","value":"12"}],"note":"$note"}"""
    private val goals = """{"id":"root","component":"Section","title":"Goals","layout":"grid-3","child":"r"},{"id":"r","component":"Row","children":["A","B","C"]},
        ${goal("A", "Short.")},${goal("B", "A note that is a good deal longer than the others and so needs several lines in a narrow card.")}"""

    @Test fun goals_inside_a_list_that_moves_sideways_stand_one_below_another() {
        val parts = "$goals,${goal("C", "Short too.")}".replace(""""id":"root"""", """"id":"goals"""")
        show("a" to """{"id":"root","component":"List","direction":"horizontal","children":["goals"]},$parts""")
        assertTrue(bounds("Goal C").top > bounds("Goal B").bottom)
    }

    @Test fun three_goals_stand_beside_each_other_or_one_below_another() {
        show("a" to "$goals,${goal("C", "Short too.")}", "mixed" to """$goals,{"id":"C","component":"Text","text":"Goal C"}""")
        fun columns() = listOf("A", "B", "C").map { bounds("Goal $it").left }.distinct().size
        for ((place, want) in listOf((656 to 1f) to 3, (508 to 1f) to 3, (495 to 1f) to 1, (326 to 1f) to 1, (656 to 1.3f) to 3, (656 to 1.5f) to 1)) {
            at(place.first, place.second)
            assertEquals("$place", want, columns())
        }
        at(656)
        val b = picture()
        for (x in listOf(20, 240, 460)) assertEquals("the shorter ones are as high as the longest", t.surfaceHover.toArgb(), b.getPixel(x, b.height - 6))
        rule.runOnIdle { card = "mixed" }
        assertTrue("anything else stays as it was", bounds("Goal B").top > bounds("Goal A").bottom)
    }
}
