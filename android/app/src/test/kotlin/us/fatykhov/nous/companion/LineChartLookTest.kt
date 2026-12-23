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
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.LayoutDirection
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createComposeRule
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

/** The line chart as drawn in PhoneReport. */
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

    /** "14.5  11  7.52" stood there, without a word about what these numbers are. */
    @Test fun only_the_names_stand_under_the_lines() {
        for (scale in listOf(1f, 2f)) assertEquals(listOf("December", "November"), draw(Shown(REPORT, scale = scale)).map { it.first })
    }

    private companion object {
        const val PX = 2f   // xhdpi
        const val BOTH = """[{"key":"december","label":"December"},{"key":"november","label":"November"}]"""
        /** The approved drawing: two months over each other, their days as text. */
        val REPORT = listOf(12, 11, 13, 12, 10, 9, 8, 11, 12, 13, 12, 11, 10, 9, 11, 11, 10, 9, 10, 10).zip(listOf(12, 11, 12, 13, 12, 11, 10, 12, 13, 14, 13, 12, 11, 10, 11, 12, 11, 10, 9, 13))
            .mapIndexed { i, (december, november) -> """{"t":"${if (i == 0) "1st" else "${i + 1}th"}","december":$december,"november":$november}""" }.joinToString(",", "[", "]")
    }
}
