package us.fatykhov.nous.companion

import androidx.activity.OnBackPressedDispatcher
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.PixelMap
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.graphics.toPixelMap
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.WindowInsets
import androidx.compose.ui.test.WindowSize
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.width
import androidx.core.graphics.Insets
import androidx.core.view.WindowInsetsCompat
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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
import us.fatykhov.nous.companion.ui.AppShell
import us.fatykhov.nous.companion.ui.BottomBar
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.InboxScreen
import us.fatykhov.nous.companion.ui.LocalShownBeside
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.SettingsScreen
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.WindowLayout.ONE_PANE
import us.fatykhov.nous.companion.ui.WindowLayout.PHONE
import us.fatykhov.nous.companion.ui.WindowLayout.TWO_PANES
import us.fatykhov.nous.companion.ui.layoutFor
import java.net.InetAddress

private const val TRIP = "nous:agent:micro_app:trip"
private const val TITLE = "Lisbon trip budget"
private const val CARDS = "Cards, 1 needs you"
private val SIDEWAYS = DpSize(1280.dp, 800.dp)
private val UPRIGHT = DpSize(800.dp, 1280.dp)
private val ON_A_PHONE = DpSize(390.dp, 844.dp)

/** The frame around the screens: the bar of a phone, the rail, one pane or two, and an open card that stays as it is when the window changes. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w1280dp-h1280dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class AppShellTest {
    @get:Rule val rule = createComposeRule()
    private val nous = MockWebServer()
    private lateinit var graph: AppGraph
    private lateinit var back: OnBackPressedDispatcher
    private var route by mutableStateOf<Route>(Route.Inbox)
    private var window by mutableStateOf(SIDEWAYS)
    private var textSize by mutableFloatStateOf(1f)
    private var dark by mutableStateOf(false)

    @Before fun twoAppsAndAQuestion() {
        nous.start(InetAddress.getByName("127.0.0.1"), 0)
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${nous.port}"
        graph.store.connection = Connection.LIVE
        fun days(range: IntRange) = range.joinToString("\\n\\n") { "Day $it" }
        receive(TRIP, TITLE, 0, """
            {"id":"root","component":"Column","children":["header","tabs","footer"]},
            {"id":"header","component":"AppHeader","title":"$TITLE","composedAt":"2126-12-22T14:02:00+00:00"},
            {"id":"tabs","component":"Tabs","tabs":[{"title":"Spent","child":"spent"},{"title":"Plan","child":"plan"}]},
            {"id":"spent","component":"Text","text":"What was spent"},
            {"id":"plan","component":"Column","children":["before","name","help","book","after"]},
            {"id":"before","component":"Text","text":"${days(1..20)}"},
            {"id":"name","component":"TextField","label":"Who comes along","value":{"path":"/name"}},
            {"id":"help","component":"Section","title":"What would help","layout":"accordion","child":"tip"},
            {"id":"tip","component":"Text","text":"Cook twice."},
            {"id":"book","component":"Button","child":"bookText","action":{"event":{"name":"book"}}},
            {"id":"bookText","component":"Text","text":"Book it"},
            {"id":"after","component":"Text","text":"${days(21..80)}"},
            {"id":"footer","component":"AppFooter","agentActions":[{"id":"day","label":"Show by day"}],"showRefresh":true}""")
        receive("nous:agent:micro_app:energy", "Energy use", 0, """{"id":"root","component":"Text","text":"214 kWh"}""")
        receive("nous:agent:approval_gate:story", "Which story should lead?", 2, """{"id":"root","component":"Text","text":"The travel page waits for your choice."}""")
    }

    @After fun theServerEnds() = nous.close()

    private fun receive(id: String, title: String, priority: Int, parts: String) = graph.store.apply(null, Json.parseToJsonElement(
        """{"createSurface":{"surfaceId":"$id","catalogId":"c","dataModel":{"name":""},"components":[$parts],
        "metadata":{"extensions":{"com_nous_title":"$title","com_nous_priority":$priority}}}}""").jsonObject)

    /** [edges]: what the bars of the system, a camera and the keyboard cover. */
    private fun show(edges: WindowInsetsCompat = WindowInsetsCompat.CONSUMED, content: @Composable () -> Unit = { CompanionApp(graph, route) { route = it } }) = rule.setContent {
        back = LocalOnBackPressedDispatcherOwner.current!!.onBackPressedDispatcher
        DeviceConfigurationOverride(
            DeviceConfigurationOverride.WindowInsets(edges) then DeviceConfigurationOverride.WindowSize(window)
                then DeviceConfigurationOverride.FontScale(textSize) then DeviceConfigurationOverride.DarkMode(dark),
        ) { Box(Modifier.testTag("window")) { content() } }
    }

    private fun turn(size: DpSize) = rule.runOnIdle { window = size }
    private fun go(to: Route) = rule.runOnIdle { route = to }
    private fun at() = rule.runOnIdle { route }

    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)
    private val isItem = SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Tab)
    private fun nodes(matcher: SemanticsMatcher) = rule.onAllNodes(matcher).fetchSemanticsNodes()
    private fun button(text: String) = rule.onNode(hasText(text) and hasClickAction())
    private fun box(text: String) = rule.onNodeWithText(text).getUnclippedBoundsInRoot()
    private fun heading(text: String) = rule.onNode(hasText(text) and isHeading).getUnclippedBoundsInRoot()
    /** How often a button with this word is there. */
    private fun shown(text: String) = nodes(hasText(text) and hasClickAction()).size
    private fun image() = rule.onNodeWithTag("window").captureToImage()

    /** Where the navy ground at the left ends, in a row in which nothing else stands on it. */
    private fun railWidth(p: PixelMap = image().toPixelMap()): Int = (0 until p.width).first { p[it, p.height - 3] != Themes.day.bar }

    // ----------------------------------------------------- how wide, how many

    @Test fun layout_for_window_sizes() {
        fun layout(width: Int, height: Int, rail: Int = 112) = layoutFor(width.dp, height.dp, rail.dp)
        assertEquals("a phone", PHONE, layout(390, 844))
        assertEquals("a small window beside another app", PHONE, layout(420, 800))
        assertEquals(listOf(PHONE, ONE_PANE), listOf(layout(599, 1000), layout(600, 1000)))
        assertEquals(listOf(ONE_PANE, TWO_PANES), listOf(layout(839, 1000), layout(840, 1000)))
        assertEquals(listOf(ONE_PANE, TWO_PANES), listOf(layout(1000, 479), layout(1000, 480)))
        assertEquals("a phone on its side", ONE_PANE, layout(850, 390))
        assertEquals("the right pane keeps 360 beside a rail in large text", listOf(TWO_PANES, ONE_PANE), listOf(layout(840, 1000, rail = 120), layout(840, 1000, rail = 121)))
        assertEquals("a tablet on its side and upright", listOf(TWO_PANES, ONE_PANE), listOf(layout(1280, 800), layout(800, 1280)))
    }

    @Test fun two_panes_sideways_one_upright() {
        route = Route.Surface(TRIP)
        show()
        assertEquals("the rail is 112 wide", 112, railWidth())
        val list = heading("Cards"); val card = heading(TITLE)
        assertTrue("the list has the 440 beside the rail: $list, $card", list.left >= 112.dp && list.right < 552.dp && card.left > 552.dp)
        assertEquals("both heads stand at the same height", list.top.value, card.top.value, 1f)
        assertEquals("Hide and no Back", 1 to 0, shown("Hide") to shown("Back"))
        box("What was spent")

        turn(UPRIGHT)
        assertEquals("the card alone", 0, nodes(hasText("Cards") and isHeading).size)
        assertEquals("Back and no Hide", 0 to 1, shown("Hide") to shown("Back"))
        assertTrue("beside the rail", heading(TITLE).left > 112.dp)
        box("What was spent")
        button("Back").performClick()
        assertEquals(Route.Inbox, at())
        assertEquals("the title stands over what it names", 136f to 136f, heading("Cards").left.value to box("Needs you").left.value)

        turn(SIDEWAYS)
        assertEquals("no open card: one pane, its page in the middle", (112f + 1280f) / 2, box("Needs you").let { it.left + it.right }.value / 2, 1f)
    }

    /** The parts of a card ask how wide the screen is. In a pane that is the width of the pane. */
    @Test fun a_card_in_a_narrow_pane_looks_as_on_a_phone() {
        route = Route.Surface(TRIP); window = DpSize(840.dp, 600.dp)
        show()
        assertEquals("two panes", 1, shown("Hide"))
        val (day, refresh) = listOf("Show by day", "Refresh").map { button(it).getUnclippedBoundsInRoot() }
        assertTrue("each action has a line of its own: $day, $refresh", day.bottom < refresh.top && day.width > 280.dp)
        turn(SIDEWAYS)
        assertEquals("in a wide pane they share one", button("Show by day").getUnclippedBoundsInRoot().top, button("Refresh").getUnclippedBoundsInRoot().top)
    }

    /** What a list reads to mark the row of the card that stands beside it. */
    @Test fun only_a_list_beside_a_card_is_told_which_one_it_is() {
        route = Route.Surface(TRIP)
        show { NousThemed(Themes.day) { AppShell(graph, route, alone = false, { }) { Text("${if (it is Route.Surface) "card" else "list"}: ${LocalShownBeside.current}") } } }
        assertEquals(listOf(1, 1), listOf("list: $TRIP", "card: null").map { nodes(hasText(it)).size })
        turn(UPRIGHT)
        assertEquals(listOf(0, 1), listOf("list: $TRIP", "card: null").map { nodes(hasText(it)).size })
        turn(SIDEWAYS); go(Route.Inbox)
        assertEquals(1, nodes(hasText("list: null")).size)
    }

    /** The chat has not answered yet, the cards are connected: the rail speaks for the list that is shown. */
    @Test fun a_card_opened_from_the_chat_stands_beside_the_chat() {
        route = Route.Surface(TRIP, Route.Chat)
        show { NousThemed(Themes.day) { AppShell(graph, route, alone = false, { route = it }) { Text(if (it is Route.Surface) "card" else "list $it, ${LocalShownBeside.current}") } } }
        assertEquals(1, nodes(hasText("list ${Route.Chat}, $TRIP")).size)
        rule.onNodeWithContentDescription("Chat").assertIsSelected()
        rule.onNodeWithContentDescription("Connection: connecting").assertExists()
        rule.onNodeWithContentDescription(CARDS).performClick()
        rule.onNodeWithContentDescription("Connection: live").assertExists()
    }

    // ------------------------------------------------------------ what stays

    @Test fun typed_text_and_scroll_survive_one_pane_to_two() {
        route = Route.Surface(TRIP); window = UPRIGHT
        show()
        button("Plan").performClick()
        nous.enqueue(MockResponse.Builder().code(500).build())
        button("Book it").performScrollTo().performClick()
        rule.waitUntil(5_000) { nodes(hasText("HTTP 500")).isNotEmpty() }
        button("What would help").performScrollTo().performClick()
        // From below, so that the field stands at the upper edge: a lower window then has no reason to scroll it back into view.
        button("Refresh").performScrollTo()
        rule.onNode(hasSetTextAction()).performScrollTo().performClick().performTextInput("Ada")
        /** The scroll position of the card, by far the longest page. */
        fun place() = nodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.VerticalScrollAxisRange)).map { it.config[SemanticsProperties.VerticalScrollAxisRange] }.maxBy { it.maxValue() }.value()
        val before = place()
        assertTrue("scrolled down: $before", before > 200f)
        for ((name, size) in listOf("sideways" to SIDEWAYS, "upright" to UPRIGHT, "a small window" to ON_A_PHONE, "sideways again" to SIDEWAYS)) {
            turn(size)
            assertEquals("$name: the typed text", 1, nodes(hasText("Ada") and hasSetTextAction()).size)
            rule.onNode(hasSetTextAction()).assertIsFocused()
            assertEquals("$name: the second tab", 0, nodes(hasText("What was spent")).size)
            assertEquals("$name: the open section", 1, nodes(hasText("Cook twice.")).size)
            assertEquals("$name: the error", 1, nodes(hasText("HTTP 500")).size)
            assertEquals("$name: the place", before, place(), 1f)
        }
    }

    // ------------------------------------------------------------ Hide, Back

    @Test fun the_open_row_is_marked_and_hide_closes() {
        show()
        button(TITLE).performScrollTo().performClick()
        assertEquals(Route.Surface(TRIP), at())
        button("Hide").assertHeightIsAtLeast(48.dp).performClick()
        assertEquals(Route.Inbox, at())
        assertEquals("only the list", 0 to 1, shown("Hide") to nodes(hasText("Cards") and isHeading).size)
    }

    @Test fun back_closes_the_card_first_and_then_does_what_it_does_on_a_phone() {
        fun press() = rule.runOnIdle { back.onBackPressed() }
        route = Route.Surface(TRIP); window = UPRIGHT
        show()
        turn(SIDEWAYS)   // the list appears after the card and must not catch the press
        press()
        assertEquals("the card closes", Route.Inbox, at())
        go(Route.Settings)
        press()
        assertEquals("then as on a phone: to the chat, where Back leaves the app", Route.Chat to false, at() to rule.runOnIdle { back.hasEnabledCallbacks() })
    }

    // -------------------------------------------------------------- the rail

    private fun SemanticsNode.spoken() = config[SemanticsProperties.ContentDescription].single()

    @Test fun the_rail_has_the_items_of_the_bar() {
        show()
        fun items() = nodes(isItem).map { it.spoken() to it.config[SemanticsProperties.Selected] }
        for (place in listOf(Route.Inbox, Route.Settings)) {
            go(place); turn(ON_A_PHONE)
            val bar = items()
            assertEquals("the bar at $place", listOf("Chat" to false, CARDS to (place == Route.Inbox), "Settings" to (place == Route.Settings)), bar)
            for (size in listOf(UPRIGHT, SIDEWAYS, DpSize(850.dp, 390.dp))) { turn(size); assertEquals("the rail at $place, $size", bar, items()) }
        }
        rule.onNodeWithContentDescription(CARDS).performClick()
        assertEquals(Route.Inbox, at())
        go(Route.Surface(TRIP))
        rule.onNodeWithContentDescription(CARDS).assertIsSelected()   // an open card belongs to its list
        rule.onNodeWithContentDescription("Settings").performClick()
        assertEquals("the card goes with its list", Route.Settings to 0, at() to shown("Hide"))
    }

    /** "Connecting" is longer than "Live". If the rail followed the word, the panes would jump with the connection. */
    @Test fun the_rail_is_as_wide_as_its_words_and_stays_so_when_the_connection_changes() {
        show()
        for (size in listOf(1f, 2f)) {
            rule.runOnIdle { textSize = size; graph.store.connection = Connection.LIVE }
            val width = railWidth()
            assertTrue("$width at $size", if (size == 1f) width == 112 else width > 130)
            for (state in Connection.entries) {
                rule.runOnIdle { graph.store.connection = state }
                assertEquals("$state at $size", width, railWidth())
                val pill = rule.onNode(SemanticsMatcher("the state of the connection") { it.config.getOrNull(SemanticsProperties.ContentDescription).orEmpty().any { said -> said.startsWith("Connection: ") } }).getUnclippedBoundsInRoot()
                assertTrue("$state at $size stands at the lower end of the rail: $pill", pill.right < width.dp && pill.top > 650.dp && pill.bottom < 800.dp)
                assertEveryWordIsWhole("$state at $size", until = width)
            }
            for (i in nodes(isItem).indices) rule.onAllNodes(isItem)[i].assertHeightIsAtLeast(48.dp)
        }
    }

    @Test fun every_item_can_be_reached_in_large_text_on_a_low_window() {
        window = DpSize(850.dp, 200.dp); textSize = 2f
        show()
        val item = rule.onNodeWithContentDescription("Settings").performScrollTo().getUnclippedBoundsInRoot()
        assertTrue("$item", item.top >= 0.dp && item.bottom <= 200.dp)
    }

    private fun texts() = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes()
    private fun SemanticsNode.laidOut() = mutableListOf<TextLayoutResult>().also { config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()

    /** Of the texts that end left of [until] and above [above]. */
    private fun assertEveryWordIsWhole(at: String, until: Int = Int.MAX_VALUE, above: Int = Int.MAX_VALUE) {
        val looked = texts().filter { it.boundsInRoot.right <= until && it.boundsInRoot.bottom <= above }
        assertTrue("$at: there are texts", looked.size > 1)
        for (node in looked) {
            val laid = node.laidOut(); val text = laid.layoutInput.text.text
            assertFalse("$at: cut: $text", laid.didOverflowHeight)
            for (line in 0 until laid.lineCount) {
                assertTrue("$at: cut at the side: $text", laid.getLineRight(line) - laid.getLineLeft(line) <= node.size.width + 1f)
                val end = laid.getLineEnd(line)
                if (line < laid.lineCount - 1) assertFalse("$at: broken inside a word: $text", text[end - 1].isLetterOrDigit() && text[end].isLetterOrDigit())
            }
        }
    }

    // -------------------------------------------------------------- the head

    private fun contrast(a: Color, b: Color): Float { val (low, high) = listOf(a.luminance(), b.luminance()).sorted(); return (high + 0.05f) / (low + 0.05f) }

    /** What is written for the navy bar has to be read on the pale ground of a pane too, also while Nous works on the app. */
    @Test fun every_word_can_be_read_by_day_and_in_the_dark() {
        route = Route.Surface(TRIP)
        show()
        for (night in listOf(false, true)) for (working in listOf(false, true)) {
            rule.runOnIdle { dark = night; if (working) graph.store.beginActivity(TRIP, ActivityKind.REFRESH, "refresh") else graph.store.endActivity(TRIP, false) }
            val picture = image().toPixelMap(); val texts = texts()
            assertTrue("rail, list and card have words", texts.size > 12)
            for (node in texts) {
                if (generateSequence(node) { it.parent }.any { SemanticsProperties.Disabled in it.config } || node.boundsInRoot.height < 2) continue
                val text = node.laidOut().layoutInput
                val ground = node.boundsInRoot.run { picture[(right.toInt() + 2).coerceAtMost(picture.width - 1), center.y.toInt()] }
                assertTrue("night $night, working $working: ${text.text} is ${text.style.color} on $ground", contrast(text.style.color, ground) >= 4.5f)
            }
        }
    }

    @Test fun the_time_stands_beside_the_title_and_in_large_text_below_it() {
        route = Route.Surface(TRIP)
        show()
        fun time() = rule.onNodeWithTag("stamp", useUnmergedTree = true).getUnclippedBoundsInRoot()
        assertTrue("beside: ${time()}", time().left > heading(TITLE).right && time().top < heading(TITLE).bottom)
        rule.runOnIdle { textSize = 2f }
        assertTrue("below: ${time()}", time().top >= heading(TITLE).bottom)
        assertEveryWordIsWhole("200%", above = 200)
    }

    // ------------------------------------ the bars of the system, the keyboard

    private fun edges(top: Int = 0, bottom: Int = 0, left: Int = 0, right: Int = 0, keyboard: Int = 0) = WindowInsetsCompat.Builder()
        .setInsets(WindowInsetsCompat.Type.statusBars(), Insets.of(0, top, 0, 0))
        .setInsets(WindowInsetsCompat.Type.navigationBars(), Insets.of(0, 0, 0, bottom))
        .setInsets(WindowInsetsCompat.Type.displayCutout(), Insets.of(left, 0, right, 0))
        .setInsets(WindowInsetsCompat.Type.ime(), Insets.of(0, 0, 0, keyboard)).setVisible(WindowInsetsCompat.Type.ime(), keyboard > 0).build()

    @Test fun a_navy_strip_lies_under_the_status_bar_and_a_line_between_the_panes() {
        route = Route.Surface(TRIP)
        show(edges(top = 28, bottom = 24))
        val p = image().toPixelMap()
        for (x in listOf(5, 300, 900, 1275)) assertEquals("navy under the status bar, at $x", Themes.day.bar, p[x, 20])
        for (x in listOf(300, 900, 1275)) assertEquals("the ground of the pane below it, at $x", Themes.day.bg, p[x, 30])
        for (y in listOf(40, 798)) assertEquals("the line, at $y", Themes.day.border, p[552, y])
        assertEquals("a head is 56 high", 28f + 56f / 2, heading("Cards").let { it.top + it.bottom }.value / 2, 1.5f)
    }

    @Test fun nothing_stands_behind_a_camera_or_the_keyboard() {
        route = Route.Surface(TRIP)
        show(edges(top = 28, left = 40, right = 30, keyboard = 400))
        assertEquals("the keyboard takes no pane away", 1, shown("Hide"))
        assertEquals("the rail keeps clear of the camera", 40 + 112, railWidth())
        assertTrue(rule.onNodeWithContentDescription(CARDS).getUnclippedBoundsInRoot().left >= 50.dp)
        assertEquals("the list does not do so a second time", 152f + 16f, heading("Cards").left.value, 0.5f)
        assertTrue("Hide keeps clear of the other side", button("Hide").getUnclippedBoundsInRoot().right <= 1250.dp)
        button("Plan").performClick()
        assertTrue("the field stands above the keyboard", rule.onNode(hasSetTextAction()).performScrollTo().getUnclippedBoundsInRoot().bottom <= 400.dp)
        rule.onNodeWithContentDescription("Settings").assertExists()   // the bar of a phone goes, the rail stays
    }

    // ---------------------------------------------- the order of a screen reader

    /** The head stands outside the part that scrolls, which is a group of its own. Without a group around both, the two heads would be read before the two pages. */
    @Test fun rail_list_and_card_are_read_one_after_the_other() {
        route = Route.Surface(TRIP)
        show()
        fun group(head: String) = generateSequence(rule.onNode(hasText(head) and isHeading, useUnmergedTree = true).fetchSemanticsNode()) { it.parent }
            .first { it.config.getOrNull(SemanticsProperties.IsTraversalGroup) == true }.boundsInRoot.let { it.left.toInt() to it.right.toInt() }
        assertEquals(listOf(0 to 112, 112 to 552, 553 to 1280), listOf("Nous", "Cards", TITLE).map(::group))
        turn(UPRIGHT)
        assertEquals(listOf(0 to 112, 112 to 800), listOf("Nous", TITLE).map(::group))
    }

    // -------------------------------------------------------- as on a phone

    @Test fun connect_has_no_rail() {
        graph.settings.baseUrl = ""
        show()
        assertEquals(1 to 0, shown("Connect") to nodes(isItem).size)
        assertEquals("the navy bar runs over the whole width", Themes.day.bar, image().toPixelMap()[1270, 20])
    }

    /** What stood around the screens before there was a rail. */
    @Composable private fun FormerFrame() {
        val t = if (dark) Themes.night else Themes.day
        NousThemed(t) {
            Column(Modifier.fillMaxSize().background(t.bg)) {
                val bar = route !is Route.Surface
                Box(Modifier.weight(1f).then(if (bar) Modifier.consumeWindowInsets(WindowInsets.navigationBars.only(WindowInsetsSides.Bottom)) else Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom)))) {
                    when (val r = route) {
                        Route.Inbox -> InboxScreen(graph) { }
                        Route.Settings -> SettingsScreen(graph) { }
                        is Route.Surface -> SurfaceScreen(graph, r.id) { }
                        Route.Chat -> error("not drawn here")
                    }
                }
                if (bar) BottomBar(route, 1) { }
            }
        }
    }

    @Test fun a_phone_looks_as_it_did_before() {
        window = ON_A_PHONE
        var former by mutableStateOf(true)
        show(edges(top = 28, bottom = 24)) { if (former) FormerFrame() else CompanionApp(graph, route) { } }
        fun pixels() = image().asAndroidBitmap().let { b -> IntArray(b.width * b.height).also { b.getPixels(it, 0, b.width, 0, 0, b.width, b.height) } }
        for (place in listOf(Route.Inbox, Route.Settings, Route.Surface(TRIP))) for (night in listOf(false, true)) for (size in listOf(1f, 2f)) {
            rule.runOnIdle { route = place; dark = night; textSize = size; former = true }
            val before = pixels()
            assertTrue("something is drawn", before.distinct().size > 20)
            rule.runOnIdle { former = false }
            assertArrayEquals("$place, night $night, text $size", before, pixels())
        }
    }
}
