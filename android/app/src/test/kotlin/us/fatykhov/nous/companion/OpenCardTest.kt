package us.fatykhov.nous.companion

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.assertTextEquals
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasScrollAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.DpRect
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import java.net.InetAddress
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ActivityKind
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route

private const val APP = "nous:agent:micro_app:1"
private const val GATE = "nous:agent:approval_gate:1"
private const val TITLE = "Lisbon trip budget for December"
private const val TIP = "Cook twice and walk the old town."
private const val CLOSE = "Close for good"
private const val GONE = "This card is no longer live"

/** An open card or app: the bar, the one card around the content, the footer, the states without a card, and what a screen reader is told. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class OpenCardTest {
    @get:Rule val rule = createComposeRule()
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Surface(APP))
    /** A Nous that takes every call and leaves it open until a test gives it an answer. */
    private val nous = MockWebServer()

    @Before fun aConnectedPhone() {
        nous.start(InetAddress.getByName("127.0.0.1"), 0)
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${nous.port}"
        graph.store.connection = Connection.LIVE
    }

    @After fun theServerEnds() = nous.close()

    private fun receive(envelope: String) = graph.store.apply(null, Json.parseToJsonElement(envelope).jsonObject)
    private fun change(path: String, value: String) = rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"$APP","path":"$path","value":$value}}""") }
    private fun gone(id: String = APP) = rule.runOnIdle { receive("""{"deleteSurface":{"surfaceId":"$id"}}""") }
    private fun connection(c: Connection) = rule.runOnIdle { graph.store.connection = c }

    private fun show(look: DeviceConfigurationOverride = DeviceConfigurationOverride.DarkMode(false)) =
        rule.setContent { DeviceConfigurationOverride(look) { CompanionApp(graph, route) { route = it } } }

    /** An app as the server builds it. The first three parameters are what the header and the two sections have besides their title. */
    private fun openApp(
        header: String = "", money: String = "", help: String = "", composedAt: String = "2026-12-22T14:02:00+00:00",
        look: DeviceConfigurationOverride = DeviceConfigurationOverride.DarkMode(false),
    ) {
        receive("""{"createSurface":{"surfaceId":"$APP","catalogId":"c","dataModel":{"meta":{"composedAt":"$composedAt"},"sum":"€1,840"},"components":[
            {"id":"root","component":"Column","children":["header","money","help","footer"]},
            {"id":"header","component":"AppHeader","title":"$TITLE","composedAt":{"path":"/meta/composedAt"}$header},
            {"id":"money","component":"Section","title":"By category","child":"sum"$money},
            {"id":"sum","component":"Text","text":{"path":"/sum"}},
            {"id":"help","component":"Section","title":"What would help","child":"tip"$help},
            {"id":"tip","component":"Text","text":"$TIP"},
            {"id":"footer","component":"AppFooter","agentActions":[{"id":"day","label":"Show by day"}],"showRefresh":true}]}}""")
        show(look)
    }

    private fun openGate() {
        receive("""{"createSurface":{"surfaceId":"$GATE","catalogId":"c","components":[{"id":"root","component":"Text","text":"## Which story should lead?"}],
            "metadata":{"extensions":{"com_nous_title":"Which story should lead?"}}}}""")
        route = Route.Surface(GATE)
        show()
    }

    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)
    private fun textOf(tag: String) = rule.onNodeWithTag(tag).fetchSemanticsNode().config.getOrNull(SemanticsProperties.Text)?.joinToString("") { it.text }.orEmpty()

    /** In dp, also of what is scrolled out of sight. */
    private fun box(text: String): DpRect = rule.onNodeWithText(text).getUnclippedBoundsInRoot()

    /** A button of the card, or one of the question that lies over it. */
    private fun button(label: String, asked: Boolean = false) =
        rule.onNode(hasText(label) and hasClickAction() and hasAnyAncestor(isDialog()).let { if (asked) it else !it })

    // ------------------------------------------------------------- the bar

    /** What the one part of the bar that speaks by itself says. */
    private fun said() = rule.onNodeWithTag("said").fetchSemanticsNode().config[SemanticsProperties.ContentDescription].single()

    @Test fun the_bar_has_the_whole_title_and_the_time() {
        openApp(header = ""","subtitle":"Five days to go","note":"Bookings until Sunday"""", composedAt = "2126-12-22T14:02:00+00:00")
        rule.onNodeWithText(TITLE).assert(isHeading)   // fails also when the title stands in the card a second time
        rule.onNodeWithTag("stamp").assertTextEquals("Updated Dec 22 14:02 UTC")
        for (kept in listOf("Five days to go", "Bookings until Sunday")) rule.onNodeWithText(kept).assertExists()
    }

    @Test fun a_card_that_is_no_app_is_called_card() {
        openGate()
        rule.onNodeWithText("Card").assert(isHeading)
        rule.onNodeWithText("Which story should lead?").assertExists()
        rule.onNodeWithTag("stamp").assertDoesNotExist()
    }

    @Test fun work_that_brings_nothing_ends_with_no_update() {
        openApp(composedAt = "2026-12-01T07:00:00+00:00")
        change("/meta/pendingAction", """{"id":"day","label":"Show by day","at":"2026-12-01T08:00:00+00:00","timeout_s":300}""")
        assertEquals("No update after 5m 00s", textOf("stamp"))
        assertEquals("No update", said())
        change("/meta/pendingAction", "null")
        assertEquals("", said())
        change("/meta/actionError", "\"Show by day: the action failed\"")
        assertEquals("No update", said())
        assertTrue("the bar shows the time again", textOf("stamp").startsWith("Updated Dec 1 07:00 UTC, "))
    }

    // ------------------------------------------------------------ one card

    @Test fun the_sections_share_one_card_with_a_line_between_them() {
        openApp()
        val page = rule.onNode(hasScrollAction()).getUnclippedBoundsInRoot()
        val first = box("By category")
        assertEquals("16 to the card, 16 inside it, no line", 32f, (first.top - page.top).value, 0.5f)
        assertEquals(32f, first.left.value, 0.5f)
        assertEquals("16, the line, 12", 29f, (box("What would help").top - box("€1,840").bottom).value, 0.5f)
    }

    @Test fun a_line_divides_the_subtitle_from_the_first_section() {
        openApp(header = ""","subtitle":"Five days to go"""")
        assertEquals(29f, (box("By category").top - box("Five days to go").bottom).value, 0.5f)
    }

    @Test fun a_folded_section_says_show_and_hide() {
        openApp(help = ""","layout":"accordion"""")
        rule.onNodeWithText(TIP).assertDoesNotExist()
        button("What would help").assertTextContains("Show").assertHeightIsAtLeast(48.dp).performClick()
        rule.onNodeWithText(TIP).assertExists()
        button("What would help").assertTextContains("Hide")
    }

    // --------------------------------------------------- figures from Nous

    private val figures = "Figures from Nous, not from a data source"

    @Test fun figures_that_are_all_from_nous_say_so_once_at_the_top() {
        openApp(money = ""","provenance":"model"""", help = ""","provenance":"model"""")
        assertTrue(box(figures).top < box("By category").top)
        assertEquals("under the line of the figures comes the line of the section", 29f, (box("By category").top - box(figures).bottom).value, 0.5f)
    }

    @Test fun figures_that_are_partly_from_nous_say_so_under_the_title() {
        openApp(money = ""","provenance":"source"""", help = ""","provenance":"model"""")
        assertEquals(box("What would help").bottom, box(figures).top)
    }

    // ---------------------------------------- what a screen reader is told

    @Test fun a_tick_changes_nothing_spoken() {
        openApp()
        assertEquals("", said())
        val token = rule.runOnIdle { graph.store.beginActivity(APP, ActivityKind.REFRESH, "refresh") }
        val before = rule.onNodeWithTag("said").fetchSemanticsNode().config
        val counter = textOf("stamp")
        rule.waitUntil(10_000) { textOf("stamp") != counter }
        for (seconds in listOf(counter, textOf("stamp"))) assertTrue(seconds, seconds.matches(Regex("Refreshing, \\d+s")))
        assertEquals(before, rule.onNodeWithTag("said").fetchSemanticsNode().config)
        assertEquals("Refreshing", said())
        rule.runOnIdle { graph.store.endActivityIf(APP, token, true) }
        assertEquals("Updated just now", textOf("stamp"))
        assertEquals("Updated", said())
    }
}
