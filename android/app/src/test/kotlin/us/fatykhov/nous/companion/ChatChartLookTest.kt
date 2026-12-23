package us.fatykhov.nous.companion

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.click
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ChatChart
import us.fatykhov.nous.companion.core.ChatChart.Plot
import us.fatykhov.nous.companion.core.ChatChart.Series
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyChart
import us.fatykhov.nous.companion.ui.Themes
import java.io.File

/** Charts in a reply. Their words and numbers are tested in the core. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w900dp-h1600dp-xhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatChartLookTest {
    @get:Rule val rule = createComposeRule()
    private data class Shown(val chart: ChatChart, val width: Int = 358, val scale: Float = 1f, val dark: Boolean = false)
    private var shown by mutableStateOf<Shown?>(null)
    private var started = false

    private fun show(s: Shown) {
        if (started) rule.runOnIdle { shown = s } else { started = true; shown = s; rule.setContent { shown?.let { key(it) {
            DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(it.scale)) { NousThemed(if (it.dark) Themes.night else Themes.day) {
                Box(Modifier.width(it.width.dp).background(LocalNousTheme.current.bg)) { ReplyChart(it.chart) }
            } }
        } } } }
        rule.waitForIdle()
    }
    private fun picture() = rule.onRoot().captureToImage().asAndroidBitmap()

    /** Every text with its place in dp: whole, inside, and apart from the others. */
    private fun texts(): List<Pair<String, Rect>> {
        picture()   // what breaks in painting shows only then
        val s = shown!!
        return rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes().map { node ->
            val text = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
            val said = text.layoutInput.text.text; val b = node.boundsInRoot
            assertFalse("$s: cut off below: $said", text.didOverflowHeight)
            for (line in 0 until text.lineCount) assertTrue("$s: cut off at the side: $said", text.getLineRight(line) - text.getLineLeft(line) <= node.size.width + 1f)
            said to Rect(b.left / PX, b.top / PX, b.right / PX, b.bottom / PX)
        }.also { all -> for ((i, a) in all.withIndex()) {
            assertTrue("$s: ${a.first} is inside: ${a.second}", a.second.left >= 0 && a.second.right <= s.width + 0.5f)
            for (b in all.drop(i + 1)) assertFalse("$s: ${a.first} ${a.second} lies on ${b.first} ${b.second}", a.second.deflate(0.5f).overlaps(b.second.deflate(0.5f)))
        } }
    }
    private fun List<Pair<String, Rect>>.at(text: String) = first { it.first == text }.second
    private fun bars(vararg values: Double?, names: List<String> = values.indices.map { "B$it" }) = Plot("Bars", true, "kg", names, listOf(Series("N", values.toList())))
    private fun line(vararg values: Double?, unit: String = "kWh") = Plot("Line", false, unit, values.indices.map { "2026-12-%02d".format(it + 1) }, listOf(Series("N", values.toList())))

    @Test fun every_shared_case_is_drawn_whole_and_is_one_stop_for_a_screen_reader() {
        val cases = Json.parseToJsonElement(File(System.getProperty("nous.repoRoot") ?: "../..", "tests/fixtures/chat/charts.json").readText()).jsonArray.map { it.jsonObject }
        for (case in cases) {
            val part = (case["part"] as? JsonObject)?.get("chart")?.jsonObject ?: continue
            for (width in listOf(256, 358, 600)) for (scale in listOf(1f, 2f)) {
                show(Shown(ChatChart.of(part)!!, width, scale, dark = scale == 2f))
                texts()
                val stops = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.ContentDescription)).fetchSemanticsNodes()
                assertEquals(listOf(case.getValue("sentence").jsonPrimitive.content), stops.map { it.config[SemanticsProperties.ContentDescription].single() })
            }
        }
    }

    @Test fun the_numbers_are_behind_a_button() {
        show(Shown(line(21.0, null, 22.5)))
        assertTrue(texts().none { it.first == "N (kWh)" })
        rule.onNodeWithText("Show numbers").assertHeightIsAtLeast(48.dp).performClick()
        assertTrue(texts().map { it.first }.containsAll(listOf("Label", "N (kWh)", "2026-12-01", "21", "–", "22.5")))
        rule.onNodeWithText("Hide numbers").performClick()
        assertTrue(texts().none { it.first == "N (kWh)" })
    }

    @Test fun a_chart_that_cannot_be_drawn_shows_its_numbers_at_once() {
        for (chart in listOf(line(null, null), line(1e308, -1e308), bars(null))) {
            show(Shown(chart))
            assertTrue(texts().any { it.first.startsWith("N (") })
            rule.onNodeWithText("Show numbers").assertDoesNotExist()
        }
    }

    @Test fun bars_become_rows_where_it_is_narrow() {
        val week = bars(5.0, 6.0, 7.0, 4.0, 3.0, 2.0, 1.0, names = List(7) { "2026-12-%02d".format(it + 1) })
        show(Shown(week, width = 600)); texts().let { assertEquals("side by side", it.at("Dec 1").top, it.at("Dec 7").top) }
        show(Shown(week, width = 358)); texts().let { assertTrue("one below the other", it.at("Dec 7").top > it.at("Dec 6").bottom) }
    }

    @Test fun both_signs_start_at_one_line_and_a_gap_is_a_dash() {
        val ink = Themes.day.token("series-1").toArgb()
        show(Shown(bars(-5.0, 10.0, null, 0.0)))
        val upright = texts(); val shot = picture()
        fun column(name: String) = (0 until shot.height).filter { shot.getPixel((upright.at(name).center.x * PX).toInt(), it) == ink }
        val up = column("B1")
        assertEquals("ten are 80 of 120", 80f, up.size / PX, 1.5f)
        assertEquals("the number below its bar", (up.last() + 1) / PX + 40, upright.at("-5 kg").top, 1.5f)
        assertEquals("a zero stands on the line", (up.last() + 1) / PX, upright.at("0 kg").bottom, 1.5f)
        assertEquals("so does a gap", upright.at("0 kg").bottom, upright.at("–").bottom, 0.6f)

        show(Shown(bars(-5.0, 10.0, null, 0.0), width = 220))
        val lying = texts(); val rows = picture()
        val y = (lying.at("B1").center.y * PX).toInt()
        val below = (y until minOf(rows.height, y + 60)).firstOrNull { row -> (0 until rows.width).count { rows.getPixel(it, row) == ink } > 60 } ?: error("no bar")
        val from = (0 until rows.width).first { rows.getPixel(it, below) == ink }
        assertEquals("a third of the track lies below zero", 110f, from / PX, 1.5f)   // it goes from 86 to 158
    }

    /** A finger names the nearest point; the value stands below the drawing until another one is touched. */
    @Test fun a_finger_on_a_line_names_its_value() {
        val two = Plot("Two", false, "pcs", listOf("A", "B", "C"), listOf(Series("Cups", listOf(4.0, 9.0, 5.0)), Series("Jugs", listOf(1.0, null, 2.0))))
        show(Shown(two))
        val places = texts(); val y = places.at("A").top - 40
        fun touch(x: Float) { rule.onRoot().performTouchInput { click(Offset(x * PX, y * PX)) }; rule.waitForIdle() }
        touch(places.at("B").center.x + 10)
        assertTrue(texts().any { it.first == "B: Cups 9 pcs, Jugs no reading" })
        touch(places.at("A").left + 1)
        assertTrue(texts().any { it.first == "A: Cups 4 pcs, Jugs 1 pcs" })
        show(Shown(line(21.0, 19.0), dark = true))
        assertTrue("another chart begins without one", texts().none { ':' in it.first })
    }

    @Test fun odd_figures_and_long_words_stay_whole() {
        val long = "W".repeat(24)
        val cases = listOf(
            bars(*Array(12) { it * 1234567.891 }), bars(-1.0, -2.0), bars(0.0, 0.0), bars(1.0, 2.0, names = listOf(long, long)), line(0.0000001, -1234567890.123), line(5.0, null, unit = "%"),
            Plot("T".repeat(80), false, "123456789012", listOf(long, long, long), List(4) { Series(long + it, listOf(1.0, it.toDouble(), null)) }),
            ChatChart.Figures("F", List(4) { ChatChart.Item(long, "1".repeat(16), "+" + "2".repeat(23), "warn") }),
            ChatChart.Figures("F", listOf(ChatChart.Item("Cracked", "2", "", "bad"))),
        )
        for (chart in cases) for (width in listOf(256, 358, 600)) for (scale in listOf(1f, 2f)) { show(Shown(chart, width, scale)); texts() }
        assertTrue("a colour has its word", texts().any { it.first == "bad" })
    }

    private companion object { const val PX = 2f }
}
