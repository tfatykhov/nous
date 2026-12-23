package us.fatykhov.nous.companion

import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Themes

@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xhdpi")
class BarUnitTest {
    @get:Rule val rule = createComposeRule()

    @Test fun bars_and_sparklines_show_the_unit_of_their_series() {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        fun series(unit: String) = """{"kind":"series","unit":"$unit","points":[{"t":"Rent","v":920},{"t":"Left","v":-5}]}"""
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{"euro":${series("€")},"power":${series("kWh")}},"components":[
            {"id":"root","component":"Column","children":["side","up","spark","power"]},
            {"id":"side","component":"BarChart","path":"/euro","orientation":"horizontal"},
            {"id":"up","component":"BarChart","path":"/euro"},
            {"id":"spark","component":"Sparkline","path":"/euro"},
            {"id":"power","component":"BarChart","path":"/power"}]}}""").jsonObject)
        rule.setContent { NousThemed(Themes.day) { CompositionLocalProvider(LocalSurfaceHost provides SurfaceHost(graph, "s")) { Render("root", null, 0, emptyList()) } } }
        rule.onAllNodesWithText("€920").assertCountEquals(2)
        rule.onAllNodesWithText("-€5").assertCountEquals(3)
        rule.onAllNodesWithText("920 kWh").assertCountEquals(1)
    }

    private fun show(model: String, parts: String) {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":$model,"components":[{"id":"root","component":"Column","children":["a","b"]},$parts]}}""").jsonObject)
        rule.setContent { NousThemed(Themes.day) { CompositionLocalProvider(LocalSurfaceHost provides SurfaceHost(graph, "s")) { Render("root", null, 0, emptyList()) } } }
    }

    @Test fun a_tile_shows_the_sign_of_a_currency_before_the_number() {
        show("{}", """{"id":"a","component":"MetricCard","label":"to pay","value":"64","unit":"€"},{"id":"b","component":"ScoreCard","title":"Left","value":"-5","unit":"€","items":[]}""")
        rule.onAllNodesWithText("€64").assertCountEquals(1)
        rule.onAllNodesWithText("-€5").assertCountEquals(1)
    }

    @Test fun the_names_under_the_bars_stand_whole_and_a_day_without_its_year() {
        fun series(vararg names: String) = names.joinToString(",", """{"kind":"series","points":[""", "]}") { """{"t":"$it","v":3}""" }
        show("""{"kinds":${series("episodes", "decisions")},"days":${series("2026-12-16", "2026-12-17")}}""", """{"id":"a","component":"BarChart","path":"/kinds"},{"id":"b","component":"BarChart","path":"/days"}""")
        for (name in listOf("episodes", "decisions", "12-16", "12-17")) rule.onAllNodesWithText(name).assertCountEquals(1)
    }

    @Test fun a_chart_without_figures_says_so_in_plain_words() {
        show("""{"list":[1,2],"none":{"kind":"series","points":[]}}""", """{"id":"a","component":"BarChart","path":"/list"},{"id":"b","component":"LineChart","path":"/none","series":[{"key":"v"}]}""")
        rule.onAllNodesWithText("This chart has no figures yet.").assertCountEquals(2)
    }

    @Test fun fewer_points_are_named_in_plain_words() {
        show("""{"p":{"kind":"series","points":[{"v":1},{"v":2}],"meta":{"downsampled_from":900}}}""", """{"id":"a","component":"Sparkline","path":"/p"},{"id":"b","component":"Divider"}""")
        rule.onAllNodesWithText("Shown with fewer points.").assertCountEquals(1)
    }
}
