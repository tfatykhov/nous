package us.fatykhov.nous.companion

import android.os.Looper
import android.os.SystemClock
import android.view.View
import androidx.activity.OnBackPressedDispatcher
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.toPixelMap
import androidx.compose.ui.platform.ViewRootForTest
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.assertTextEquals
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasAnyDescendant
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasScrollAction
import androidx.compose.ui.test.hasTestTag
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.DpRect
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import java.net.InetAddress
import java.time.Instant
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ActivityKind
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.Themes

private const val APP = "nous:agent:micro_app:1"
private const val GATE = "nous:agent:approval_gate:1"
private const val TITLE = "Lisbon trip budget for December"
private const val TIP = "Cook twice and walk the old town."
private const val CLOSE = "Close for good"
private const val GONE = "This card is no longer live"

/** An open card or app: the bar, the content on the page itself, the footer, the states without a card, and what a screen reader is told. */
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
        rule.setContent { back = LocalOnBackPressedDispatcherOwner.current!!.onBackPressedDispatcher; DeviceConfigurationOverride(look) { CompanionApp(graph, route) { route = it } } }
    private lateinit var back: OnBackPressedDispatcher
    private fun systemBack() { rule.runOnIdle { back.onBackPressed() }; rule.waitForIdle() }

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

    /** The words of a part that speaks by itself. While it has none the property is not there: with an empty one TalkBack stops at the part and says nothing. */
    private fun wordsOf(node: SemanticsNode) = node.config.getOrNull(SemanticsProperties.ContentDescription)?.single()?.also { assertTrue("a silent stop", it.isNotEmpty()) }.orEmpty()
    /** What the one part of the bar that speaks by itself says. */
    private fun said() = wordsOf(rule.onNodeWithTag("said").fetchSemanticsNode())

    @Test fun the_bar_has_the_whole_title_and_the_time() {
        openApp(header = ""","subtitle":"Five days to go","note":"Bookings until Sunday"""", composedAt = "2126-12-22T14:02:00+00:00")
        rule.onNodeWithText(TITLE).assert(isHeading)   // fails also when the title stands in the card a second time
        rule.onNodeWithTag("stamp").assertTextEquals("Updated Dec 22 14:02")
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
        rule.onNodeWithText("No update came").assertExists()
        assertEquals("No update came. Show by day", said())
        button("Close").assertHeightIsAtLeast(48.dp).performScrollTo().performClick()
        rule.onNodeWithTag("bar").assertDoesNotExist()
        assertEquals("", said())
        change("/meta/pendingAction", "null")
        change("/meta/actionError", "\"The forecast was unavailable. Try again later.\"")
        assertEquals("Update failed. The forecast was unavailable. Try again later.", said())
        assertTrue("the head has the time as before", textOf("stamp").startsWith("Updated Dec 1 07:00, "))
        button("Refresh").performScrollTo().performClick()
        rule.onNodeWithText("Update failed").assertDoesNotExist()
    }

    @Test fun back_from_the_settings_leads_to_the_card_at_its_place_unless_it_has_ended() {
        openApp(help = ""","caption":"${"One more thing. ".repeat(200)}"""")
        rule.onNodeWithText(CLOSE).performScrollTo()
        val place = box(CLOSE).top
        rule.runOnIdle { route = Route.Settings }
        rule.onNodeWithText("Appearance").assertExists()
        systemBack()
        assertEquals(Route.Surface(APP), route)
        assertEquals("where it was scrolled to", place, box(CLOSE).top)
        rule.runOnIdle { route = Route.Settings }
        gone()
        systemBack()
        assertEquals(Route.Chat, route)
    }

    @Test fun a_device_that_nous_refuses_does_not_come_back_to_the_card() {
        openApp()
        rule.runOnIdle { route = Route.Settings }
        rule.runOnIdle { graph.engine.connect(); graph.engine.tokenRejected() }
        systemBack()
        assertEquals(Route.Chat, route)
    }

    @Test fun a_section_is_dim_until_the_wait_is_over_and_not_longer() {
        openApp()
        fun look() = rule.onNodeWithText("By category").captureToImage().toPixelMap().run { (0 until width * height).map { this[it % width, it / width] } }
        val clear = look()
        change("/meta/pendingAction", """{"id":"day","label":"Show by day","at":"${Instant.now().minusSeconds(290)}","timeout_s":300}""")
        assertTrue("dim", look() != clear)
        rule.mainClock.advanceTimeBy(5_000); assertTrue("still", look() != clear)
        rule.mainClock.advanceTimeBy(5_500); assertTrue("clear again", look() == clear)
    }

    /** An action of Nous that began just now, as the server stamps it. */
    private fun nousWorks() = change("/meta/pendingAction", """{"id":"day","label":"Show by day","at":"${Instant.now()}","timeout_s":300,"subtask_id":"t1"}""")
    private fun step(step: String) = rule.runOnIdle { graph.store.cardStep(Json.parseToJsonElement("""{"surfaceId":"$APP","taskId":"t1","step":$step}""").jsonObject) }

    @Test fun the_bar_names_the_action_and_the_step() {
        openApp()
        nousWorks()
        rule.onNodeWithText("Nous is working").assertExists()   // also after a restart: only the card knows of it
        step("""{"kind":"search","label":"Searching the web"}""")
        rule.onNode(hasTestTag("bar") and hasAnyDescendant(hasText("Show by day") and hasText("Searching the web"))).assertExists()
        assertEquals("a step is not read out", "Show by day. Nous is working", said())
        connection(Connection.ERROR); connection(Connection.LIVE)
        rule.onNodeWithText("Searching the web").assertDoesNotExist()
        change("/meta/composedAt", "\"${Instant.now().plusSeconds(5)}\"")
        change("/meta/pendingAction", "null")
        rule.onNodeWithText("Updated").assertExists()
        assertEquals("Updated", said())
    }

    @Test fun the_bar_stays_in_view_and_leaves_the_last_button_free() {
        openApp()
        change("/sum", "\"${"One more line of the plan. ".repeat(150)}\"")
        change("/meta/actionError", "\"The forecast was unavailable.\"")
        val screen = rule.onRoot().getUnclippedBoundsInRoot()
        fun bar() = rule.onNodeWithTag("bar").getUnclippedBoundsInRoot()
        fun move(by: Float) = rule.onNode(hasScrollAction()).performSemanticsAction(SemanticsActions.ScrollBy) { it(0f, by) }
        assertEquals("at the start", 12f, (screen.bottom - bar().bottom).value, 1f)
        move(1_500f); rule.waitForIdle()
        assertEquals("in the middle", 12f, (screen.bottom - bar().bottom).value, 1f)
        move(1_000_000f); rule.waitForIdle()
        assertEquals("at the end, in its own place", 16f, (screen.bottom - bar().bottom).value, 1f)
        assertTrue("below the last button", bar().top >= button(CLOSE).getUnclippedBoundsInRoot().bottom)
        button(CLOSE).performClick()
        rule.onNode(isDialog()).assertExists()
    }

    private fun openButton() {
        receive("""{"createSurface":{"surfaceId":"$GATE","catalogId":"c","components":[{"id":"root","component":"Column","children":["q","yes"]},{"id":"q","component":"Text","text":"Which story should lead?"},
            {"id":"yes","component":"Button","child":"yes_l","action":{"event":{"name":"yes"}}},{"id":"yes_l","component":"Text","text":"Harbour at night"}]}}""")
        route = Route.Surface(GATE)
        show()
        rule.waitForIdle(); SystemClock.sleep(600)
    }

    @Test fun a_slow_button_ends_with_the_words_of_nous_and_not_with_updated() {
        openButton()
        button("Harbour at night").performClick()
        rule.onNodeWithTag("bar").assertDoesNotExist()   // most answers come sooner
        rule.waitUntil(5_000) { rule.onAllNodes(hasTestTag("bar")).fetchSemanticsNodes().isNotEmpty() }
        assertEquals("Harbour at night. Nous is working", said())
        nous.enqueue(MockResponse.Builder().code(200).body("""{"ok":true,"message":"Sent to Nous"}""").build())
        rule.waitUntil(5_000) { rule.onAllNodes(hasText("Sent to Nous")).fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Updated").assertDoesNotExist()
        assertEquals("the button says it already", "", said())
    }

    @Test fun a_slow_button_that_fails_says_why_below_itself() {
        openButton()
        button("Harbour at night").performClick()
        rule.waitUntil(5_000) { rule.onAllNodes(hasTestTag("bar")).fetchSemanticsNodes().isNotEmpty() }
        nous.enqueue(MockResponse.Builder().code(500).build())
        rule.waitUntil(5_000) { rule.onAllNodes(hasTestTag("bar")).fetchSemanticsNodes().isEmpty() }
        rule.onNodeWithText("HTTP 500").assertExists()
    }

    @Test fun a_refresh_that_brings_nothing_gives_up_also_when_the_card_was_left() {
        nous.enqueue(MockResponse.Builder().code(200).body("""{"ok":true,"value":{"seq":99}}""").build())
        openApp()
        button("Refresh").performScrollTo().performClick()
        rule.waitUntil(5_000) { rule.runOnIdle { graph.store.activity[APP]?.holdFor != null } }
        rule.runOnIdle { route = Route.Inbox }
        rule.waitForIdle()
        shadowOf(Looper.getMainLooper()).idleFor(11, TimeUnit.SECONDS)
        assertEquals("No update came", rule.runOnIdle { graph.store.work(APP, System.currentTimeMillis())?.title })
    }

    // ------------------------------------------------------------ one card

    /** 16 dp, the line, 12 dp; two more or less are the gap that the column around the parts keeps. */
    private fun assertLineBetween(above: DpRect, below: DpRect) = assertEquals("the line and its distances", 29f, (below.top - above.bottom).value, 2.1f)

    @Test fun the_sections_stand_on_the_page_with_a_line_between_them() {
        openApp()
        val page = rule.onNode(hasScrollAction()).getUnclippedBoundsInRoot()
        val first = box("By category")
        assertEquals("16 from the edge, no frame and no line", 16f, (first.top - page.top).value, 0.5f)
        assertEquals(16f, first.left.value, 0.5f)
        assertLineBetween(box("€1,840"), box("What would help"))
    }

    @Test fun a_line_divides_the_subtitle_from_the_first_section() {
        openApp(header = ""","subtitle":"Five days to go"""")
        assertLineBetween(box("Five days to go"), box("By category"))
    }

    @Test fun a_folded_section_says_show_and_hide() {
        openApp(help = ""","layout":"accordion"""")
        rule.onNodeWithText(TIP).assertDoesNotExist()
        button("What would help").assertTextContains("Show").assertHeightIsAtLeast(48.dp).performClick()
        rule.onNodeWithText(TIP).assertExists()
        button("What would help").assertTextContains("Hide")
    }

    @Test fun a_section_without_a_title_has_no_empty_heading() {
        openApp()
        val headings = rule.onAllNodes(isHeading).fetchSemanticsNodes().size
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$APP","components":[{"id":"help","component":"Section","title":" ","child":"tip"}]}}""") }
        assertEquals(headings - 1, rule.onAllNodes(isHeading).fetchSemanticsNodes().size)
        assertLineBetween(box("€1,840"), box(TIP))
    }

    /** The second section with layout grid-2: a row of two figures. */
    private fun showFigures(second: String) = rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$APP","components":[
        {"id":"help","component":"Section","title":"What would help","layout":"grid-2","child":"two"},
        {"id":"two","component":"Row","children":["spent","left"]},
        {"id":"spent","component":"MetricCard","label":"Spent","value":"€920","delta":{"path":"/less"}},{"id":"left","component":"MetricCard","label":"Left","value":"$second"}]}}""") }

    @Test fun two_figures_stand_beside_each_other_when_both_fit() {
        openApp()
        showFigures("€1,000")
        assertEquals(box("€920").top, box("€1,000").top)
        assertEquals("equal parts, 8 dp apart", (390f - 32f - 8f) / 2 + 8f, (box("€1,000").left - box("€920").left).value, 1f)
        // The sentence under a figure may break, the figure itself may not.
        change("/less", "\"18 less than Nov 1 to 20\"")
        assertEquals(box("€920").top, box("€1,000").top)
        nothingIsCut()
        showFigures("€1,000 until the end of the month")
        assertTrue("under each other", box("€920").bottom < box("€1,000 until the end of the month").top)
        assertEquals(box("€920").left, box("€1,000 until the end of the month").left)
    }

    private fun showEnergy() = rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$APP","components":[
        {"id":"help","component":"Section","title":"December so far","layout":"grid-2","child":"two"},
        {"id":"two","component":"Row","children":["used","pay"]},
        {"id":"used","component":"MetricCard","label":"used","value":"214","unit":"kWh","delta":"18 less than Nov 1 to 20"},
        {"id":"pay","component":"MetricCard","label":"to pay","value":"64","unit":"€","delta":"€6 less than Nov 1 to 20"}]}}""") }

    @Config(qualifiers = "w360dp-h740dp")
    @Test fun on_a_narrow_phone_the_energy_figures_still_stand_beside_each_other() {
        openApp()
        showEnergy()
        assertEquals(box("214 kWh").top, box("€64").top)
        nothingIsCut()
    }

    // --------------------------------------------------- figures from Nous

    private val figures = "Figures from Nous, not from a data source"

    @Test fun figures_that_are_all_from_nous_say_so_once_at_the_top() {
        openApp(money = ""","provenance":"model"""", help = ""","provenance":"model"""")
        assertTrue(box(figures).top < box("By category").top)
        assertLineBetween(box(figures), box("By category"))
    }

    @Test fun figures_that_are_partly_from_nous_say_so_under_the_title() {
        openApp(money = ""","provenance":"source"""", help = ""","provenance":"model"""")
        assertEquals(box("What would help").bottom, box(figures).top)
    }

    // ---------------------------------------------------------- the footer

    @Test fun on_a_phone_an_action_has_a_line_of_its_own() {
        openApp()
        val (day, refresh, close) = listOf("Show by day", "Refresh", CLOSE).map { button(it).getUnclippedBoundsInRoot() }
        assertEquals("from edge to edge of the content", 16f to 374f, day.left.value to day.right.value)
        assertEquals("under it, 8 dp away", 8f, (refresh.top - day.bottom).value, 0.5f)
        assertEquals("beside each other", refresh.top, close.top)
        assertEquals("the words of the quiet button end where the line ends", 374f + 12f, close.right.value, 0.5f)
        assertEquals("Refresh fills the rest", 8f, (close.left - refresh.right).value, 0.5f)
        assertLineBetween(box(TIP), day)
    }

    @Config(qualifiers = "w800dp-h1280dp")
    @Test fun from_600_dp_the_actions_stand_in_one_row() {
        openApp()
        val (day, refresh, close) = listOf("Show by day", "Refresh", CLOSE).map { button(it).getUnclippedBoundsInRoot() }
        assertEquals(setOf(day.top), setOf(refresh.top, close.top))
        assertEquals("as wide as their words", 8f, (refresh.left - day.right).value, 0.5f)
        assertTrue("close stands apart, at the end", (close.left - refresh.right).value > 100f)
    }

    /** No text is cut, and none reaches over the side of the screen. */
    private fun nothingIsCut() {
        val width = rule.onRoot().fetchSemanticsNode().size.width
        for (node in rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes()) {
            val text = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
            // The width of a line, not its right edge or `hasVisualOverflow`: this result is laid out as wide as the place, not as wide as the text.
            val cut = text.didOverflowHeight || (0 until text.lineCount).any { text.getLineRight(it) - text.getLineLeft(it) > text.size.width + 1 }
            assertFalse("cut: ${text.layoutInput.text}", cut)
            assertTrue("over the side: ${text.layoutInput.text}", node.positionInRoot.x >= 0 && node.positionInRoot.x + node.size.width <= width)
        }
    }

    @Test fun footer_stacks_at_200() {
        openApp(look = DeviceConfigurationOverride.FontScale(2f))
        val all = listOf("Show by day", "Refresh", CLOSE).map { button(it).assertHeightIsAtLeast(48.dp).getUnclippedBoundsInRoot() }
        assertTrue("the action has a line of its own", all.drop(1).all { all[0].bottom < it.top })
        nothingIsCut()
    }

    @Test fun close_for_good_asks_first() {
        openApp()
        rule.onNodeWithContentDescription("$CLOSE, $TITLE").performScrollTo().performClick()
        for (words in listOf("Close $TITLE for good?", "Nous would have to build it again.")) rule.onNodeWithText(words).assertExists()
        button("Keep it", asked = true).performClick()
        rule.onNode(isDialog()).assertDoesNotExist()
        assertNull("nothing was sent", nous.takeRequest(300, TimeUnit.MILLISECONDS))
        button(CLOSE).performClick()
        button(CLOSE, asked = true).performClick()
        assertTrue(nous.takeRequest(5, TimeUnit.SECONDS)!!.body!!.utf8().contains("\"app.close\""))
        rule.onNode(isDialog()).assertDoesNotExist()
        for (label in listOf("Show by day", "Refresh", CLOSE)) button(label).assertIsNotEnabled()
    }

    /** Nous can take the press and still not close the app: then it says why, and the footer is free again. */
    @Test fun an_app_that_nous_did_not_close_says_so_and_can_be_pressed_again() {
        nous.enqueue(MockResponse.Builder().code(200).body("""{"ok":true,"message":"the app is still open","resolved":false}""").build())
        nous.enqueue(MockResponse.Builder().code(200).body("""{"ok":true,"message":"","resolved":false}""").build())
        openApp()
        fun close() { button(CLOSE).performScrollTo().performClick(); button(CLOSE, asked = true).performClick() }
        fun waitFor(words: String) = rule.waitUntil(5_000) { rule.onAllNodes(hasContentDescription(words)).fetchSemanticsNodes().isNotEmpty() }
        close()
        waitFor("the app is still open")
        for (label in listOf("Show by day", "Refresh", CLOSE)) button(label).assertIsEnabled()
        close()
        waitFor("Nous did not close this app. Press again to retry.")   // without words of its own
    }

    @Test fun a_question_that_can_no_longer_be_carried_out_goes_away() {
        openApp()
        button(CLOSE).performScrollTo().performClick()
        connection(Connection.ERROR)
        rule.onNode(isDialog()).assertDoesNotExist()
    }

    @Test fun a_pressed_action_turns_until_the_reply() {
        openApp()
        button("Refresh").performScrollTo().performClick()
        rule.onNode(hasTestTag("busy") and hasAnyAncestor(hasText("Refresh"))).assertExists()
        for (label in listOf("Show by day", "Refresh", CLOSE)) button(label).assertIsNotEnabled()
        rule.onNodeWithText("Refreshing").assertExists()
        assertTrue(textOf("stamp"), textOf("stamp").startsWith("Updated "))
        nous.enqueue(MockResponse.Builder().code(500).build())
        rule.waitUntil(5_000) { said() == "Update failed. HTTP 500" }
        button("Refresh").assertIsEnabled()
    }

    @Test fun a_refused_action_offers_pairing() {
        nous.enqueue(MockResponse.Builder().code(403).body("""{"error":{"code":"OWNER_PROOF_REQUIRED","message":"m"}}""").build())
        openApp()
        button("Show by day").performScrollTo().performClick()
        rule.waitUntil(5_000) { said() == "Update failed. ${PairingWords.TAP_NOT_PAIRED}" }
        button("Pair this device").performScrollTo().performClick()
        rule.onNodeWithText("Code from the dashboard").assertExists()
    }

    // ---------------------------------------------- without a card to show

    @Test fun a_closed_card_has_a_heading() {
        openApp()
        gone()
        rule.onNodeWithText(GONE).assert(isHeading)
    }

    @Test fun an_answered_card_shows_the_answer_until_one_goes_back() {
        openGate()
        rule.runOnIdle { graph.store.keepAnswered(GATE, Answered("Which story should lead?", "Harbour at night", "2026-12-22T14:05:00+00:00")) }
        gone(GATE)
        rule.onNodeWithText("Which story should lead?").assert(isHeading)
        for (words in listOf("You answered: Harbour at night.", "Nous has your answer. Dec 22 14:05")) rule.onNodeWithText(words).assertExists()
        rule.onNodeWithText(GONE).assertDoesNotExist()
        rule.runOnIdle { graph.store.keepAnswered(GATE, Answered("Which story should lead?", "The harbour, please!", "2026-12-22T14:05:00+00:00")) }
        rule.onNodeWithText("You answered: The harbour, please!").assertExists()
        rule.onNodeWithText("Back").performClick()
        assertEquals(Route.Inbox, route)
        assertTrue(graph.store.answered.isEmpty())
    }

    @Test fun an_answer_is_forgotten_when_another_card_is_opened() {
        openGate()
        rule.runOnIdle { graph.store.keepAnswered(GATE, Answered("Which story should lead?", "Harbour at night", "2026-12-22T14:05:00+00:00")) }
        rule.runOnIdle { route = Route.Surface(APP) }   // as from a notification, without "Back"
        rule.waitForIdle()
        assertTrue(graph.store.answered.isEmpty())
    }

    /** Two pages, the second one open. */
    private fun openPages(id: String): (String) -> Unit {
        fun pages(nonce: String) = receive("""{"createSurface":{"surfaceId":"$id","catalogId":"c","metadata":{"extensions":{"com_nous_nonce":"$nonce"}},"components":[
            {"id":"root","component":"Tabs","tabs":[{"title":"One","child":"one"},{"title":"Two","child":"two"}]},
            {"id":"one","component":"Text","text":"First page"},{"id":"two","component":"Text","text":"Second page"}]}}""")
        pages("n1")
        route = Route.Surface(id)
        show()
        rule.onNodeWithText("Two").performClick()
        rule.onNodeWithText("Second page").assertExists()
        return { nonce -> rule.runOnIdle { pages(nonce) } }
    }

    @Test fun a_card_that_nous_replaces_starts_afresh() {
        val send = openPages(GATE)
        send("n1")
        rule.onNodeWithText("Second page").assertExists()   // the same card, sent again after a reconnect
        send("n2")
        rule.onNodeWithText("First page").assertExists()
    }

    @Test fun an_open_card_that_was_just_redrawn_rests_for_a_moment() {
        fun ask(words: String, nonce: String) = receive("""{"createSurface":{"surfaceId":"$GATE","catalogId":"c","metadata":{"extensions":{"com_nous_nonce":"$nonce"}},"components":[
            {"id":"root","component":"Column","children":["q","yes"]},{"id":"q","component":"Text","text":"$words"},
            {"id":"yes","component":"Button","child":"yes_l","action":{"event":{"name":"yes"}}},{"id":"yes_l","component":"Text","text":"Send it"}]}}""")
        fun still() { rule.waitForIdle(); SystemClock.sleep(600) }
        fun sent() = rule.runOnIdle { graph.sending.keys.toList() }
        ask("First text", "n1")
        route = Route.Surface(GATE)
        show()
        still()
        rule.runOnIdle { ask("Second text", "n2") }
        button("Send it").performClick()
        assertEquals(emptyList<String>(), sent())
        rule.onNodeWithText("This card just moved or changed. Check it and press again.").assertExists()
        still()
        button("Send it").performClick()
        assertEquals(listOf(GATE), sent())
    }

    @Test fun an_app_that_nous_updates_stays_as_it_was_left() {
        openPages(APP)("n2")
        rule.onNodeWithText("Second page").assertExists()
    }

    @Test fun a_card_without_a_connection_says_so_and_waits() {
        openApp()
        connection(Connection.ERROR)
        assertTrue(box("Offline. This card may be out of date. Its buttons work again when the connection is back.").bottom < box("By category").top)
        for (label in listOf("Show by day", "Refresh", CLOSE)) button(label).assertIsNotEnabled()
        connection(Connection.RESYNCING)
        rule.onNodeWithText("Connecting…").assertExists()
        rule.onNodeWithText("By category").assertDoesNotExist()
        connection(Connection.LIVE)
        rule.onNodeWithText("By category").assertExists()
    }

    @Config(qualifiers = "w360dp-h740dp")
    @Test fun every_state_fits_at_200() {
        openApp(header = ""","subtitle":"Five days to go"""", help = ""","layout":"accordion","provenance":"model"""", look = DeviceConfigurationOverride.FontScale(2f))
        nothingIsCut()
        change("/meta/pendingAction", """{"id":"day","label":"Show by day","at":"2026-12-01T08:00:00+00:00","timeout_s":300}""")
        nothingIsCut()
        connection(Connection.ERROR)
        nothingIsCut()
        connection(Connection.LIVE)
        gone()
        nothingIsCut()
        rule.runOnIdle { graph.store.keepAnswered(APP, Answered(TITLE, "Harbour at night", "2026-12-22T14:05:00+00:00")) }
        nothingIsCut()
    }

    @Test fun in_the_dark_the_bar_the_card_and_what_is_left_of_it_are_dark() {
        openApp(look = DeviceConfigurationOverride.DarkMode(true))
        /** Left of the words, on the line they stand on. */
        fun ground(text: String) = rule.onNodeWithText(text, useUnmergedTree = true).fetchSemanticsNode().boundsInRoot.let { rule.onRoot().captureToImage().toPixelMap()[it.left.toInt() - 2, it.center.y.toInt()] }
        assertEquals(Themes.night.bar, ground("Back"))
        assertEquals("no frame", Themes.night.bg, ground("By category"))
        gone()
        assertEquals(Themes.night.bg, ground(GONE))
        rule.runOnIdle { graph.store.keepAnswered(APP, Answered("Lisbon", "Yes", "2026-12-22T14:05:00+00:00")) }
        assertEquals("quiet, so not brighter than a live card", Themes.night.bg, ground("Lisbon"))
    }

    // ---------------------------------------- what a screen reader is told

    @Test fun a_tick_changes_nothing_spoken() {
        openApp()
        assertEquals("", said())
        val token = rule.runOnIdle { graph.store.beginActivity(APP, ActivityKind.REFRESH, "refresh") }
        val before = rule.onNodeWithTag("said").fetchSemanticsNode().config
        SystemClock.sleep(1_100); rule.mainClock.advanceTimeBy(3_000); rule.waitForIdle()
        assertEquals(before, rule.onNodeWithTag("said").fetchSemanticsNode().config)
        assertEquals("Refreshing. Nous is working", said())
        rule.runOnIdle { graph.store.endActivityIf(APP, token, true) }
        rule.onNodeWithText("Refreshing, ", substring = true).assertExists()   // what it was and how long it took
        assertEquals("Updated", said())
    }

    @Test fun an_update_keeps_the_same_node() {
        openApp()
        fun ids(sum: String) = listOf(rule.onNodeWithText(sum), rule.onNodeWithText(TIP), button("Show by day")).map { it.fetchSemanticsNode().id }
        val before = ids("€1,840")
        change("/sum", "\"€1,900\"")
        assertEquals("a new value", before, ids("€1,900"))
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"$APP","components":[
                {"id":"root","component":"Column","children":["header","news","money","help","footer"]},
                {"id":"news","component":"Section","title":"Since Sunday","child":"more"},
                {"id":"more","component":"Text","text":"€140 more"}]}}""")
        }
        assertTrue(box("Since Sunday").top < box("By category").top)
        assertEquals("a new part above them", before, ids("€1,900"))
    }

    /** The words of every part that speaks by itself, by the id of the part. */
    private fun speaking() = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion), useUnmergedTree = true).fetchSemanticsNodes().associate {
        assertEquals(LiveRegionMode.Polite, it.config[SemanticsProperties.LiveRegion])
        assertTrue("Android knows it, or it stays silent when it gets its words", (it.root as ViewRootForTest).view.accessibilityNodeProvider.createAccessibilityNodeInfo(it.id)?.liveRegion == View.ACCESSIBILITY_LIVE_REGION_POLITE)
        it.id to wordsOf(it)
    }

    @Test fun only_the_named_changes_are_live() {
        openApp()
        val parts = speaking().keys
        fun says(vararg words: String) {
            val now = speaking()
            assertTrue("the parts that speak were there before", parts.containsAll(now.keys))
            assertEquals(words.toList(), now.values.filter { it.isNotEmpty() })
        }
        says()
        change("/sum", "\"€1,900\"")
        says()
        val token = rule.runOnIdle { graph.store.beginActivity(APP, ActivityKind.ACT, "day") }
        says("Updating the card. Nous is working")
        rule.runOnIdle { graph.store.endActivityIf(APP, token, false) }
        says()
        change("/meta/actionError", "\"Show by day: nothing changed\"")
        says("Update failed. Show by day: nothing changed")
        change("/meta/actionError", "null")
        connection(Connection.ERROR)
        says("Offline")
        connection(Connection.RESYNCING)
        says("Offline")   // the same words while the app tries again: they are read out once
        connection(Connection.LIVE)
        assertEquals("", said())
        gone()
        says(GONE)
        rule.runOnIdle { graph.store.keepAnswered(APP, Answered(TITLE, "Harbour at night", "2026-12-22T14:05:00+00:00")) }
        says("You answered: Harbour at night")
    }
}
