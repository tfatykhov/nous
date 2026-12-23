package us.fatykhov.nous.companion

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.LayoutDirection
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Themes

/** The line chart as drawn in PhoneReport, and with data nobody would draw. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LineChartLookTest {
    @get:Rule val rule = createComposeRule()

    /** One chart in a card [width] dp wide inside. */
    private data class Shown(
        val points: String, val series: String = BOTH, val more: String = "", val unit: String = "",
        val scale: Float = 1f, val width: Int = 326, val dark: Boolean = false, val rtl: Boolean = false, val inside: String = "",
    )

    private val graph by lazy { AppGraph(ApplicationProvider.getApplicationContext()) }
    private var shown by mutableStateOf<Shown?>(null)
    private var started = false

    /** Draws the chart up to its picture: Robolectric paints only for a picture, so what breaks in painting shows only then. Gives every text with its place in dp. */
    private fun draw(s: Shown): List<Pair<String, Rect>> {
        if (started) rule.runOnIdle { show(s) } else { started = true; show(s); rule.setContent { shown?.let { key(it) { Chart(it) } } } }
        picture()
        return rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes().map { node ->
            val text = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
            val said = text.layoutInput.text.text; val b = node.boundsInRoot
            assertFalse("$s: cut off below: $said", text.didOverflowHeight)
            for (line in 0 until text.lineCount) assertTrue("$s: cut off at the side: $said", text.getLineRight(line) - text.getLineLeft(line) <= node.size.width + 1f)
            assertEquals("$s: covered: $said", node.size.width to node.size.height, b.width.toInt() to b.height.toInt())
            said to Rect(b.left / PX, b.top / PX, b.right / PX, b.bottom / PX)
        }
    }

    private fun picture() = rule.onRoot().captureToImage().asAndroidBitmap()

    private fun show(s: Shown) {
        val chart = """"component":"LineChart","path":"/l","series":${s.series}${s.more}"""
        val parts = if (s.inside.isEmpty()) """{"id":"root",$chart}""" else """{"id":"root",${s.inside}},{"id":"chart",$chart}"""
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{"l":{"kind":"series","unit":"${s.unit}","points":${s.points}}},"components":[$parts]}}""").jsonObject)
        shown = s
    }

    @Composable private fun Chart(s: Shown) {
        DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(s.scale) then DeviceConfigurationOverride.LayoutDirection(if (s.rtl) LayoutDirection.Rtl else LayoutDirection.Ltr)) {
            NousThemed(if (s.dark) Themes.night else Themes.day) {
                Box(Modifier.width(s.width.dp).background(LocalNousTheme.current.surface)) {
                    CompositionLocalProvider(LocalSurfaceHost provides SurfaceHost(graph, "s")) { Render("root", null, 0, emptyList()) }
                }
            }
        }
    }

    private fun List<Pair<String, Rect>>.at(text: String) = single { it.first == text }.second
    private val Rect.middle get() = center.y

    @Test fun values_labels_and_names_stand_where_they_are_drawn() {
        for (s in listOf(Shown(REPORT), Shown(REPORT, dark = true), Shown(REPORT, rtl = true))) {
            val texts = draw(s); val t = if (s.dark) Themes.night else Themes.day
            assertEquals("each text once", listOf("15", "10", "5", "1st", "10th", "20th", "December", "November").sorted(), texts.map { it.first }.sorted())
            val (top, half, low) = listOf("15", "10", "5").map { texts.at(it) }
            assertEquals("a line every 60", 60f, half.middle - top.middle, 0.6f); assertEquals(60f, low.middle - half.middle, 0.6f)
            assertEquals("values end at their lines", top.right, low.right, 0.6f)
            val left = top.right + 8; val december = texts.at("December"); val november = texts.at("November"); val right = december.left - 11
            assertEquals("the first label starts at the first point", left, texts.at("1st").left, 0.6f)
            assertEquals("the middle one stands under its point", left + (right - left) * 9 / 19, texts.at("10th").center.x, 0.6f)
            assertEquals("the last one too", right, texts.at("20th").center.x, 0.6f)
            assertTrue("below the lines", texts.at("1st").top >= low.middle)
            assertEquals("December ends at 10", half.middle, december.middle, 0.6f)
            assertEquals("November ends at 13", half.middle - 36, november.middle, 0.6f)
            assertTrue("the names use the width", december.right <= 326 && november.right <= 326 && maxOf(december.right, november.right) >= 325)
            val shot = picture()
            fun ink(x: Float, y: Float) = shot.getPixel((x * PX).toInt(), (y * PX).toInt())
            assertEquals("the dot of December", t.mark.toArgb(), ink(right, december.middle)); assertEquals("the ring of November", t.surface.toArgb() to t.field.toArgb(), ink(right, november.middle) to ink(right, november.middle + 3.75f))
            assertEquals("a line beside 15", t.chartGrid.toArgb(), ink((left + right) / 2, top.middle))
        }
    }

    /** Two dark lines looked the same, above all at night: each has a pattern of its own, the first is thicker, and the legend shows the same. */
    @Test fun every_line_differs_by_more_than_its_colour() {
        val four = """[{"key":"q"},{"key":"w"},{"key":"e"},{"key":"r"}]"""; val names = listOf("q", "w", "e", "r")
        fun flat(last: String) = """[{"q":1,"w":2,"e":3,"r":4},{"q":1,"w":2,"e":3,"r":4},{"q":1,"w":2,"e":3,"r":$last}]"""
        for (dark in listOf(false, true)) {
            val inks = listOf(1, 2, 3, 4).map { (if (dark) Themes.night else Themes.day).token("series-$it").toArgb() }
            val texts = draw(Shown(flat("4"), four, dark = dark)); val shot = picture(); val from = texts.at("0").right + 8
            val drawn = names.mapIndexed { i, name -> pattern(shot, inks[i], from + 1, texts.at(name).left - 18, texts.at(name).middle).drop(1).dropLast(1).ifEmpty { listOf("line") }.toSet() }
            assertEquals(listOf(setOf("line"), setOf("dash"), setOf("dot"), setOf("dash", "dot")), drawn)
            fun thick(i: Int) = (0..40).maxOf { x -> (-8..8).count { near(shot.getPixel(((from + 20) * PX).toInt() + x, (texts.at(names[i]).middle * PX).toInt() + it), inks[i]) } }
            for (i in 1..3) assertTrue("the first is thicker", thick(0) > thick(i))

            val legend = draw(Shown(flat("null"), four, dark = dark)); val below = picture()
            assertEquals("the legend shows the same", drawn, names.mapIndexed { i, name -> legend.at(name).let { pattern(below, inks[i], it.left - 40, it.left - 8, it.middle) }.toSet() })
        }
    }

    private fun near(a: Int, b: Int) = listOf(0, 8, 16).all { Math.abs((a shr it and 255) - (b shr it and 255)) < 40 }

    /** What a row of the picture meets of a colour, in order. */
    private fun pattern(shot: android.graphics.Bitmap, ink: Int, from: Float, to: Float, y: Float): List<String> =
        ((from * PX).toInt()..(to * PX).toInt()).joinToString("") { if (near(shot.getPixel(it, (y * PX).toInt()), ink)) "x" else " " }.split(' ').filter { it.isNotEmpty() }
            .map { if (it.length > 40) "line" else if (it.length > 8) "dash" else "dot" }

    /** Names of ends that are close, of a line that stops early, or too wide for the end: the legend below, and never both. */
    @Test fun close_line_ends_keep_the_legend() {
        fun ends(december: String, november: String) = """[{"t":"1st","december":8,"november":9},{"t":"2nd","december":$december,"november":$november}]"""
        val stopsEarly = ends("10", "null"); val one = """[{"t":"1st","december":8,"november":14}]"""
        for (s in listOf(Shown(ends("10", "10.3")), Shown(ends("10", "10.8"), SHORT, scale = 2f), Shown(stopsEarly), Shown(one), Shown(REPORT, scale = 2f), Shown(REPORT, NAMES_TOO_LONG))) {
            val texts = draw(s); val names = texts.filter { "ember" in it.first || it.first in setOf("Dec", "Nov") }
            assertEquals("$s: each name once", 2, names.size)
            val lowest = texts.filter { it.first in setOf("1st", "2nd", "20th") }.maxOf { it.second.bottom }
            for ((name, place) in names) assertTrue("$s: $name stands below", place.top >= lowest)
        }
        for (s in listOf(Shown(ends("10", "10.8"), SHORT), Shown(ends("10", "13")))) {   // 24 and 36 dp apart
            val texts = draw(s); assertEquals("$s: each name once", 2, texts.count { it.first.startsWith("Dec") || it.first.startsWith("Nov") })
            for ((name, place) in texts.filter { it.first.startsWith("Dec") || it.first.startsWith("Nov") }) assertTrue("$s: $name stands at its end", place.bottom < texts.at("2nd").top && place.left > texts.at("2nd").center.x)
        }
    }

    @Test fun x_labels_show_text_as_sent_and_dates_as_dec_1() {
        fun below(vararg t: String) = draw(Shown(t.joinToString(",", "[", "]") { """{"t":"$it","v":1}""" }, ONE)).map { it.first } - setOf("0.9", "1", "1.1", "v")
        assertEquals(listOf("1st", "10th", "20th"), below("1st", "10th", "20th"))
        assertEquals(listOf("Dec 1", "Dec 10", "Dec 20"), below("2026-12-01", "2026-12-10T00:00:00+00:00", "2026-12-20 00:00:00"))
    }

    @Test fun a_short_unit_stands_at_each_line_a_word_once_above_them() {
        fun around(unit: String) = draw(Shown(REPORT, unit = unit)).map { it.first } - setOf("1st", "10th", "20th", "December", "November")
        assertEquals(listOf("€5", "€10", "€15"), around("€")); assertEquals(listOf("5%", "10%", "15%"), around("%"))
        assertEquals(listOf("kWh", "5", "10", "15"), around("kWh"))
    }

    /** Nothing crashes, is cut off or lies on something else, whatever comes. */
    @Test fun odd_data_is_drawn_whole_and_nothing_covers_anything() {
        fun row(vararg a: Any?) = a.mapIndexed { i, v -> """{"t":"${i + 1}. Dec","december":$v,"november":${if (i % 2 == 0) 3 else null}}""" }.joinToString(",", "[", "]")
        val long = "The first Monday after the longest night of the year"
        val cases = mapOf(
            "one point" to Shown(row(5)), "one reading" to Shown(row(null, 5, null), DECEMBER), "two points" to Shown(row(1, 2)),
            "all equal" to Shown(row(5, 5, 5), DECEMBER), "all zero" to Shown(row(0, 0, 0), DECEMBER), "below zero" to Shown(row(-48, 3, -7)), "only below zero" to Shown(row(-48, -3, -7), DECEMBER),
            "gaps" to Shown(row(1, null, 3, 4, null)), "nothing at the end" to Shown(row(1, 2, null), DECEMBER), "nothing at the start" to Shown(row(null, 2, 9), DECEMBER),
            "millions" to Shown(row(1_000_100, 1_000_300), DECEMBER), "a trillion of them" to Shown(row("9e17", "-9e17")), "side by side far out" to Shown(row("1e17", "100000000000000016"), DECEMBER),
            "without end" to Shown(row("1.7e308", "-1.7e308", 4)), "the longest values" to Shown(row("-1.2345678901234565e299", "-1.2345678901234563e299"), DECEMBER), "tiny" to Shown(row("4.9e-324", "3e-9")),
            "no labels" to Shown("""[{"december":1},{"december":4}]""", DECEMBER), "some labels" to Shown("""[{"december":1},{"t":"b","december":4},{"t":null,"december":2}]""", DECEMBER),
            "long labels" to Shown("""[{"t":"$long","december":1},{"t":"$long","december":2},{"t":"$long","december":3}]""", DECEMBER), "one long label" to Shown("""[{"t":"$long","december":1}]""", DECEMBER),
            "hours" to Shown("""[{"t":"2026-12-22T00:00:00Z","december":1},{"t":"2026-12-22T11:00:00Z","december":2},{"t":"2026-12-22T23:00:00Z","december":3}]""", DECEMBER),
            "a unit and a title" to Shown(REPORT, more = ""","label":"What Nous decided each day","yLabel":"Decisions a day"""", unit = "decisions"),
            "four lines" to Shown("""[{"t":"a","q":1,"w":2,"e":3,"r":4},{"t":"b","q":1,"w":5,"e":9,"r":13}]""", """[{"key":"q"},{"key":"w","tone":"warn"},{"key":"e"},{"key":"r"}]"""),
            "a line without data" to Shown(REPORT, """[{"key":"december"},{"key":"october","label":"October"}]"""), "a long name" to Shown(REPORT, NAMES_TOO_LONG),
        )
        for ((name, case) in cases) for (scale in listOf(1f, 2f)) for (width in listOf(326, 256)) {
            val s = case.copy(scale = scale, width = width, dark = scale == 2f); val texts = draw(s)
            assertTrue("$name: drawn", rule.onNodeWithTag("linechart").fetchSemanticsNode().config[SemanticsProperties.ContentDescription].single().isNotEmpty())
            for ((i, a) in texts.withIndex()) {
                assertTrue("$name $scale $width: ${a.first} is inside: ${a.second}", a.second.left >= 0 && a.second.top >= 0 && a.second.right <= width + 0.5f)
                for (b in texts.drop(i + 1)) assertFalse("$name $scale $width: ${a.first} ${a.second} lies on ${b.first} ${b.second}", a.second.deflate(0.5f).overlaps(b.second.deflate(0.5f)))
            }
        }
    }

    @Test fun a_chart_in_a_sideways_list_or_a_narrow_place_is_drawn() {
        assertTrue(draw(Shown(REPORT, inside = """"component":"List","direction":"horizontal","children":["chart"]""")).at("20th").left > 150)
        for (width in listOf(90, 40, 1)) { rule.runOnIdle { show(Shown(REPORT, width = width)) }; picture() }
    }

    /** The values, the labels and the names are for the eye: a screen reader stops once and hears them as one sentence. */
    @Test fun a_screen_reader_stops_once() {
        draw(Shown(REPORT, more = ""","label":"kWh a day""""))
        val chart = rule.onNodeWithTag("linechart").fetchSemanticsNode()
        assertEquals("kWh a day, 1st to 20th. December ends at 10, November at 13.", chart.config[SemanticsProperties.ContentDescription].single())
        assertEquals(Role.Image, chart.config[SemanticsProperties.Role])
        val stops = rule.onAllNodes(SemanticsMatcher("says something") { SemanticsProperties.Text in it.config || SemanticsProperties.ContentDescription in it.config }).fetchSemanticsNodes()
        assertEquals(listOf(chart.id), stops.map { it.id })
    }

    private companion object {
        const val PX = 2f   // xhdpi
        const val ONE = """[{"key":"v"}]"""
        const val DECEMBER = """[{"key":"december","label":"December"}]"""
        const val BOTH = """[{"key":"december","label":"December"},{"key":"november","label":"November"}]"""
        const val SHORT = """[{"key":"december","label":"Dec"},{"key":"november","label":"Nov"}]"""
        const val NAMES_TOO_LONG = """[{"key":"december","label":"December of this year"},{"key":"november","label":"November of this year"}]"""
        /** The approved drawing: two months over each other, their days as text. */
        val REPORT = listOf(12, 11, 13, 12, 10, 9, 8, 11, 12, 13, 12, 11, 10, 9, 11, 11, 10, 9, 10, 10).zip(listOf(12, 11, 12, 13, 12, 11, 10, 12, 13, 14, 13, 12, 11, 10, 11, 12, 11, 10, 9, 13))
            .mapIndexed { i, (december, november) -> """{"t":"${if (i == 0) "1st" else "${i + 1}th"}","december":$december,"november":$november}""" }.joinToString(",", "[", "]")
    }
}
