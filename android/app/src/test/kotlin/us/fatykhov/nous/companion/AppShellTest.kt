package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.SystemClock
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
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.PixelMap
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.graphics.toPixelMap
import androidx.compose.ui.input.key.Key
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
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsOff
import androidx.compose.ui.test.assertIsOn
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.assertWidthIsAtLeast
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.click
import androidx.compose.ui.test.doubleClick
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyDescendant
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasScrollToIndexAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.test.requestFocus
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.width
import androidx.core.graphics.Insets
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import java.net.InetAddress
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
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
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Settings
import us.fatykhov.nous.companion.ui.BottomBar
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.InboxScreen
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.SettingsScreen
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.WindowLayout.ONE_PANE
import us.fatykhov.nous.companion.ui.WindowLayout.PHONE
import us.fatykhov.nous.companion.ui.WindowLayout.TWO_PANES
import us.fatykhov.nous.companion.ui.layoutFor

private const val TRIP = "nous:agent:micro_app:trip"
private const val TITLE = "Lisbon trip budget"
private const val CARDS = "Cards, 1 needs you"
private const val FIELD = "Message to Nous"
private val SIDEWAYS = DpSize(1280.dp, 800.dp)
private val UPRIGHT = DpSize(800.dp, 1280.dp)
private val ON_A_PHONE = DpSize(390.dp, 844.dp)

/** The frame around the screens: the bar of a phone, the rail, the chat with another pane beside it, and what stays as it is when the window changes. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w1400dp-h1280dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class AppShellTest {
    @get:Rule val rule = createComposeRule()
    private val ends = CountDownLatch(1)
    /** What the chat's first read gets: forty messages, the second last a reply with the app in it. */
    private val conversation = MockResponse.Builder().body("""{"rev":"r1","unread":0,"updates_rev":"u1","reset":false,"more":false,"messages":[${(1..40).joinToString { """
        {"id":$it,"role":"${if (it % 2 == 1) "user" else "assistant"}","origin":"companion","status":"done","reply_to":null,"client_id":null,"session":"s","at":"2126-12-22T14:00:00+00:00","activity":null,
        "parts":[{"type":"text","text":"message $it${if (it == 20) (1..900).joinToString(" ", " ") { n -> "word $n" } else ""}"}${if (it == 38) """,{"type":"surface","surface_id":"$TRIP","title":"$TITLE","kind":"micro_app","state":"open"}""" else ""}]}""" }}]}""").build()
    @Volatile private var talk = conversation
    /** Every action fails, and a read that waits for news gets none. */
    private val nous = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when {
                request.method == "POST" -> MockResponse.Builder().code(500).build()
                "seen=" in request.target -> { ends.await(30, TimeUnit.SECONDS); talk }
                else -> talk
            }
        }
    }
    private lateinit var graph: AppGraph
    private lateinit var back: OnBackPressedDispatcher
    private var route by mutableStateOf<Route>(Route.Inbox)
    private var window by mutableStateOf(SIDEWAYS)
    private var textSize by mutableFloatStateOf(1f)
    private var dark by mutableStateOf(false)

    @Before fun twoAppsAndAQuestion() {
        nous.start(InetAddress.getByName("127.0.0.1"), 0)
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox())
        val base = "http://localhost:${nous.port}"
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Tablet", null), base))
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

    @After fun theServerEnds() { graph.chat.onScreen(false); ends.countDown(); nous.close() }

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

    /** The message of a file that is not saved, wherever the person is. */
    @Test fun the_message_about_a_saved_file_covers_neither_the_field_nor_the_bar() {
        window = ON_A_PHONE; route = Route.Chat
        show(); awaitTalk()
        rule.runOnIdle { graph.downloads.chosen(android.net.Uri.parse("content://nowhere/1")) }
        rule.waitUntil(5_000) { nodes(hasText("Not saved: ")).isNotEmpty() }
        fun message() = rule.onNode(SemanticsMatcher.expectValue(SemanticsProperties.PaneTitle, "Message")).getUnclippedBoundsInRoot()
        fun low(text: String) = rule.onNodeWithContentDescription(text).getUnclippedBoundsInRoot()
        message().run { assertTrue("$this", bottom <= low(FIELD).top && bottom > low(FIELD).top - 60.dp && right <= 390.dp) }
        go(Route.Inbox); rule.waitForIdle()
        message().run { assertTrue("$this", bottom <= low(CARDS).top && bottom > low(CARDS).top - 60.dp) }
        // Beside the cards it belongs to the chat, and hides no button of a card.
        turn(SIDEWAYS); rule.waitForIdle()
        message().run { assertTrue("$this", bottom <= low(FIELD).top && right <= heading("Cards").left) }
        // A window above this one has its own.
        rule.runOnIdle { graph.view(us.fatykhov.nous.companion.data.Viewing(us.fatykhov.nous.companion.data.Saveable(us.fatykhov.nous.companion.data.FileSource.preview("k"), "a.jpg", "image/jpeg"), "A")) }
        rule.waitForIdle(); message()
    }

    /** A file is read beside the chat where two panes fit, else over it, and what it covered is there again afterwards. */
    @Test fun a_file_is_read_beside_the_chat_and_goes_with_its_screen() {
        window = SIDEWAYS; route = Route.Chat
        show(); awaitTalk(); assertTrue(nodes(hasText("Cards") and isHeading).isNotEmpty())
        val file = us.fatykhov.nous.companion.data.Saveable(us.fatykhov.nous.companion.data.FileSource.preview("notes"), "notes.md", "")
        java.io.File(us.fatykhov.nous.companion.data.FileCopies.folder(graph.appContext).apply { mkdirs() }, "notes").writeText("Green tea")
        rule.runOnIdle { graph.open(file) }
        rule.waitUntil(5_000) { nodes(hasText("Green tea")).isNotEmpty() }
        assertTrue("the chat stays", nodes(hasText("message 40")).isNotEmpty()); assertTrue(nodes(hasText("Cards") and isHeading).isEmpty())
        assertTrue(box("Green tea").left > box("message 40").right)
        press(); rule.waitForIdle()
        assertEquals(null, graph.reading); assertEquals(Route.Chat, at()); assertTrue(nodes(hasText("Cards") and isHeading).isNotEmpty())
        rule.runOnIdle { graph.open(file) }; rule.waitUntil(5_000) { nodes(hasText("Green tea")).isNotEmpty() }
        button("Hide").performClick(); rule.waitForIdle(); assertEquals(null, graph.reading)
        rule.runOnIdle { graph.open(file) }; rule.waitForIdle()
        turn(ON_A_PHONE); rule.waitUntil(5_000) { nodes(hasText("Green tea")).isNotEmpty() }
        assertEquals("over the chat", 1, shown("Close"))
        go(Route.Inbox); rule.waitForIdle()
        assertEquals("it does not cover another screen", null, graph.reading)
        rule.runOnIdle { graph.open(file); graph.details = us.fatykhov.nous.companion.data.Details(2); assertEquals("what was asked for last is shown", null, graph.reading); graph.open(file); assertEquals(null, graph.details) }
    }

    private fun turn(size: DpSize) = rule.runOnIdle { window = size }
    private fun go(to: Route) = rule.runOnIdle { route = to }
    private fun at() = rule.runOnIdle { route }
    private fun awaitTalk() = rule.waitUntil(5_000) { nodes(hasText("message 40")).isNotEmpty() }
    private fun awaitChat() = rule.waitUntil(5_000) { rule.runOnIdle { graph.chat.state } == ChatState.LIVE }
    private fun press() = rule.runOnIdle { back.onBackPressed() }

    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)
    private val isItem = SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Tab) and SemanticsMatcher.keyIsDefined(SemanticsProperties.ContentDescription)   // an app can have tabs too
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
        for ((size, layout) in listOf(
            (390 to 844) to PHONE, (599 to 1000) to PHONE, (600 to 1000) to ONE_PANE, (959 to 1000) to ONE_PANE, (960 to 1000) to TWO_PANES, (1400 to 876) to TWO_PANES,
            (960 to 479) to ONE_PANE, (960 to 480) to TWO_PANES, (900 to 400) to ONE_PANE,
        )) assertEquals("$size", layout, layoutFor(size.first.dp, size.second.dp))
    }

    @Test fun sideways_the_chat_stands_beside_the_cards_or_what_is_open() {
        route = Route.Chat; window = DpSize(1400.dp, 876.dp)
        show()
        awaitTalk()
        assertEquals("the rail is 112 wide", 112, railWidth())
        val line = image().toPixelMap().let { p -> (113 until p.width).first { p[it, 870] == Themes.day.border } }
        assertEquals("the chat has two fifths of the room", 112 + 515, line)
        val chat = heading("Chat")
        assertEquals("both heads stand at the same height", chat.top.value, heading("Cards").top.value, 1f)
        assertEquals("the title stands over what it names", heading("Cards").left.value, box("Needs you").left.value, 0.5f)
        assertEquals("a page of 688 in the middle of its pane", (line + 1 + 1400 - 688) / 2f, heading("Cards").left.value, 1f)

        button("Energy use").performScrollTo().performClick()
        assertEquals("opened beside the chat, it leads back there", Route.Surface("nous:agent:micro_app:energy", Route.Chat), at())
        assertEquals("the chat stays where it was", chat, heading("Chat"))
        assertEquals("the card took the place of the list", 0 to 1, nodes(hasText("Cards") and isHeading).size to nodes(hasText("214 kWh")).size)
        assertEquals("Hide and no Back", 1 to 0, shown("Hide") to shown("Back"))

        turn(UPRIGHT)
        assertEquals("the card covers the chat", 0, nodes(hasText("Chat") and isHeading).size)
        assertEquals("Back and no Hide", 0 to 1, shown("Hide") to shown("Back"))
        button("Back").performClick()
        assertEquals(Route.Chat, at())
        assertEquals("one pane", 0, nodes(hasText("Cards") and isHeading).size)

        turn(SIDEWAYS); go(Route.Settings)
        heading("Settings"); heading("Chat")
        press()
        heading("Cards")
    }

    /** The largest text makes the rail wider, not the panes narrower than a phone. */
    @Test fun the_smallest_window_with_two_panes_has_room_for_both_in_large_text() {
        route = Route.Surface(TRIP, Route.Chat); window = DpSize(960.dp, 600.dp)
        show()
        for (size in listOf(1f, 2f)) {
            rule.runOnIdle { textSize = size }
            assertTrue("at $size: ${railWidth()}", 960 - railWidth() - 361 >= 360)
        }
    }

    /** Then the chat's pane would only say so, and its button leads to the cards. */
    @Test fun a_phone_without_a_chat_has_one_pane() {
        talk = MockResponse.Builder().code(404).body("""{"error":{"code":"CHAT_OFF","message":"The chat is off."}}""").build()
        route = Route.Chat
        show()
        rule.waitUntil(5_000) { rule.runOnIdle { route } == Route.Inbox }
        assertEquals("the cards alone", 0 to 1, nodes(hasText("Chat") and isHeading).size to nodes(hasText("Cards") and isHeading).size)
        assertEquals("the rail leads to the chat all the same", 3, nodes(isItem).size)

        go(Route.Surface(TRIP))
        button("Plan").performClick()
        rule.onNode(hasSetTextAction()).performScrollTo().performClick().performTextInput("Ada")
        talk = MockResponse.Builder().code(500).build()
        rule.mainClock.advanceTimeBy(61_000)
        rule.waitUntil(5_000) { rule.runOnIdle { graph.chat.state } == ChatState.NOT_CONNECTED }
        assertEquals("a lost answer does not bring its column", 0, nodes(hasText("Chat") and isHeading).size)
        talk = conversation
        rule.mainClock.advanceTimeBy(61_000)
        awaitTalk()
        heading("Chat")
        rule.onNode(hasText("Ada") and hasSetTextAction()).assertIsFocused()   // the chat has come on: what is open and typed stays
    }

    @Test fun an_answered_card_goes_when_the_app_goes_to_the_background() {
        route = Route.Chat
        val life = object : LifecycleOwner { override val lifecycle = LifecycleRegistry(this) }
        fun move(to: Lifecycle.State) = rule.runOnUiThread { life.lifecycle.currentState = to }
        move(Lifecycle.State.RESUMED)
        show { CompositionLocalProvider(LocalLifecycleOwner provides life) { CompanionApp(graph, route) { route = it } } }
        rule.runOnIdle { graph.store.keepAnswered("nous:agent:approval_gate:story", Answered("Which story should lead?", "Harbour at night", "2126-12-22T14:02:00Z")) }
        fun answers() = nodes(hasText("You answered: Harbour at night.", substring = true)).size
        assertEquals(1, answers())
        move(Lifecycle.State.CREATED); move(Lifecycle.State.RESUMED)
        assertEquals(0, answers())
    }

    /** The parts of a card ask how wide the screen is. In a pane that is the width of the pane. */
    @Test fun a_card_in_a_narrow_pane_looks_as_on_a_phone() {
        route = Route.Surface(TRIP); window = DpSize(960.dp, 600.dp)
        show()
        assertEquals("two panes", 1, shown("Hide"))
        val (day, refresh) = listOf("Show by day", "Refresh").map { button(it).getUnclippedBoundsInRoot() }
        assertTrue("each action has a line of its own: $day, $refresh", day.bottom < refresh.top && day.width > 280.dp)
        turn(SIDEWAYS)
        assertEquals("in a wide pane they share one", button("Show by day").getUnclippedBoundsInRoot().top, button("Refresh").getUnclippedBoundsInRoot().top)
    }

    @Test fun the_chat_marks_the_place_of_the_app_that_stands_beside_it() {
        route = Route.Chat
        show()
        awaitTalk()
        fun marks() = nodes(hasText("Shown beside this chat", substring = true)).size
        button("Open").performClick()
        assertEquals(Route.Surface(TRIP, Route.Chat) to 1, at() to marks())
        turn(UPRIGHT); press()
        assertEquals("alone, the chat shows the app again", 0 to 1, marks() to shown("Open"))
        turn(SIDEWAYS)
        assertEquals("nothing is open", 0 to 1, marks() to shown("Open"))
    }

    @Test fun nothing_moves_in_the_chat_when_a_reader_who_scrolled_up_opens_the_app() {
        route = Route.Chat; window = DpSize(1280.dp, 600.dp)
        show()
        awaitTalk()
        rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(200f, 250f) }
        val below = box("message 39")
        for (tap in listOf("Open", "Hide")) { button(tap).performClick(); assertEquals("after $tap", below, box("message 39")) }
    }

    /** The chat and the cards have a connection each. */
    @Test fun the_rail_says_when_either_connection_is_lost() {
        route = Route.Chat
        show()
        awaitTalk()
        rule.onNodeWithContentDescription("Connection: live").assertExists()
        rule.runOnIdle { graph.store.connection = Connection.CONNECTING }
        rule.onNodeWithContentDescription("Connection: connecting").assertExists()
        turn(UPRIGHT)
        rule.onNodeWithContentDescription("Connection: live").assertExists()   // the chat alone
        go(Route.Surface(TRIP, Route.Chat))
        rule.onNodeWithContentDescription("Connection: connecting").assertExists()   // the card alone
    }

    // ------------------------------------------------------------ what stays

    @Test fun typed_text_and_scroll_survive_one_pane_to_two() {
        route = Route.Surface(TRIP); window = UPRIGHT
        show()
        button("Plan").performClick()
        button("Book it").performScrollTo()
        SystemClock.setCurrentTimeMillis(SystemClock.uptimeMillis() + 1_000)   // a button that has just moved takes no press
        button("Book it").performClick()
        rule.waitUntil(5_000) { nodes(hasContentDescription("HTTP 500")).isNotEmpty() }
        button("What would help").performScrollTo().performClick()
        // From below, so that the field stands at the upper edge: a lower window then has no reason to scroll it back into view.
        button("Refresh").performScrollTo()
        rule.onNode(hasSetTextAction()).performScrollTo().performClick().performTextInput("Ada")
        fun place() = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.VerticalScrollAxisRange) and hasAnyDescendant(hasText("Who comes along"))).fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].value()
        val before = place()
        assertTrue("scrolled down: $before", before > 200f)
        for ((name, size) in listOf("sideways" to SIDEWAYS, "upright" to UPRIGHT, "a small window" to ON_A_PHONE, "sideways again" to SIDEWAYS)) {
            turn(size)
            assertEquals("$name: the typed text", 1, nodes(hasText("Ada") and hasSetTextAction()).size)
            rule.onNode(hasSetTextAction() and hasText("Ada")).assertIsFocused()
            assertEquals("$name: the second tab", 0, nodes(hasText("What was spent")).size)
            assertEquals("$name: the open section", 1, nodes(hasText("Cook twice.")).size)
            assertEquals("$name: the error", 1, nodes(hasContentDescription("HTTP 500")).size)
            assertEquals("$name: the place", before, place(), 20f)   // less than a line: the title has another height there
        }
    }

    @Test fun the_chat_keeps_text_and_place_when_the_tablet_is_turned() {
        route = Route.Chat; window = UPRIGHT
        show()
        awaitTalk()
        rule.onNodeWithContentDescription(FIELD).performClick().performTextInput("Als")
        repeat(3) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(200f, 700f) } }
        fun first() = (1..40).first { nodes(hasText("message $it")).any { node -> node.boundsInRoot.height > 0 } }
        val before = first()
        assertTrue("scrolled up: $before", before < 15)
        for (size in listOf(SIDEWAYS, UPRIGHT, ON_A_PHONE, SIDEWAYS)) {
            turn(size)
            assertEquals("$size: the typed text", 1, nodes(hasText("Als") and hasSetTextAction()).size)
            rule.onNode(hasText("Als") and hasSetTextAction()).assertIsFocused()
            assertEquals("$size: the place", before.toFloat(), first().toFloat(), 1f)
        }
    }

    /** In a wider pane a reply is lower: what counts is the part of it that has gone by. */
    @Test fun a_reader_inside_a_long_reply_is_at_the_same_words_when_the_tablet_is_turned() {
        route = Route.Chat
        show()
        awaitTalk()
        val long = hasText("message 20 word", substring = true)
        rule.waitUntil(20_000) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(100f, 700f, 2_000) }; nodes(long).isNotEmpty() }
        repeat(2) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(100f, 700f, 2_000) } }
        fun gone() = nodes(long).single().let { (100 - it.positionInRoot.y) / it.size.height }
        val before = gone()
        assertTrue("in the middle of it: $before", before in 0.1f..0.95f)
        for (size in listOf(UPRIGHT, SIDEWAYS, ON_A_PHONE, UPRIGHT, SIDEWAYS)) { turn(size); assertEquals("$size", before, gone(), 0.05f) }
        go(Route.Surface(TRIP, Route.Chat)); turn(UPRIGHT); press()
        assertEquals("also when a card covered the chat meanwhile", before, gone(), 0.05f)
    }

    // -------------------------------------------- the owner's choice of columns

    private val handle get() = rule.onNodeWithContentDescription("Width of the chat")
    /** How wide the two panes are. */
    private fun panes() = image().toPixelMap().let { p ->
        val rail = railWidth(p); val line = (handle.fetchSemanticsNode().boundsInRoot.center.x - 0.5f).toInt()   // in the middle of the handle
        line - rail to p.width - line - 1
    }
    /** With a finger that is on the window, because the handle moves away under it. */
    private fun drag(by: Float) {
        val from = handle.fetchSemanticsNode().boundsInRoot.center
        rule.onNodeWithTag("window").performTouchInput { down(from); repeat(20) { moveBy(Offset(by / 20, 0f)) }; up() }
    }
    /** What another start of the app reads. */
    private fun kept() = rule.runOnIdle { Settings(graph.appContext) }

    @Test fun side_by_side_is_switched_off_and_on_and_what_was_open_stays() {
        route = Route.Chat; window = DpSize(1400.dp, 876.dp)
        show()
        awaitTalk()
        rule.onNodeWithContentDescription(FIELD).performClick().performTextInput("Als")
        rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(200f, 700f) }
        fun first() = (1..40).first { nodes(hasText("message $it")).any { node -> node.boundsInRoot.height > 0 } }
        val before = first()
        go(Route.Surface(TRIP, Route.Chat))
        button("Plan").performClick()
        val row = hasText("Chat and cards side by side") and hasClickAction()
        for (on in listOf(false, true)) {
            rule.runOnIdle { graph.settings.sideBySide = on }
            assertEquals("the card stays open", Route.Surface(TRIP, Route.Chat), at())
            rule.onNodeWithText("Who comes along").assertExists()
            assertEquals("with the chat beside it, or alone", if (on) 1 to 0 else 0 to 1, shown("Hide") to shown("Back"))
            assertEquals("the handle", if (on) 1 else 0, nodes(hasContentDescription("Width of the chat")).size)
            assertEquals("the rail stays", 112, railWidth())
        }
        go(Route.Settings)
        rule.onNode(row).performScrollTo().assertIsOn().assertHeightIsAtLeast(48.dp).performClick().assertIsOff()
        assertEquals("one at a time", 0, nodes(hasText("Chat") and isHeading).size)
        assertFalse(kept().sideBySide)
        go(Route.Chat)
        assertEquals("alone", 0, nodes(hasText("Cards") and isHeading).size)
        assertEquals("the typed text", 1, nodes(hasText("Als") and hasSetTextAction()).size)
        assertEquals("the place", before.toFloat(), first().toFloat(), 1f)
        go(Route.Settings)
        rule.onNode(row).performScrollTo().performClick().assertIsOn()
        heading("Chat")
        assertEquals("the typed text", 1, nodes(hasText("Als") and hasSetTextAction()).size)
        assertEquals("the place", before.toFloat(), first().toFloat(), 1f)
        turn(UPRIGHT)
        assertEquals("nothing to choose where one column has room", 0, nodes(row).size + nodes(hasContentDescription("Width of the chat")).size)
        turn(ON_A_PHONE)
        assertEquals("nor on a phone", 0, nodes(row).size + nodes(hasContentDescription("Width of the chat")).size)
    }

    @Test fun the_line_follows_the_finger_and_both_panes_stay_as_wide_as_a_phone() {
        window = DpSize(1400.dp, 876.dp)
        show()
        awaitChat()
        val usual = panes()
        assertEquals(515 to 772, usual)
        drag(118f)
        assertEquals("the finger's way without the slop", 515f + 118 - 18, panes().first.toFloat(), 2f)
        for (size in listOf(DpSize(960.dp, 600.dp), DpSize(1400.dp, 876.dp))) for (text in listOf(1f, 2f)) {
            turn(size); rule.runOnIdle { textSize = text }
            for (by in listOf(-900f, 900f)) {
                drag(by)
                val (chat, beside) = panes()
                assertEquals("$size, $text, $by: ${chat to beside}", 360, if (by < 0) chat else beside)
                assertTrue("$size, $text, $by: ${chat to beside}", chat >= 360 && beside >= 360)
                handle.assertWidthIsAtLeast(48.dp).assertHeightIsAtLeast(48.dp)
            }
        }
        rule.runOnIdle { textSize = 1f }
        handle.performTouchInput { doubleClick() }
        assertEquals("the usual widths", usual, panes())
        assertEquals(null, kept().chatShare)
    }

    @Test fun the_line_follows_the_finger_also_after_the_window_has_changed() {
        window = DpSize(1100.dp, 876.dp)
        show()
        awaitChat()
        for (size in listOf(DpSize(1100.dp, 876.dp), DpSize(1400.dp, 876.dp), DpSize(1200.dp, 876.dp))) {
            turn(size)
            for (by in listOf(60f, 40f, -50f)) {
                val before = panes().first; drag(by)
                assertEquals("$size, $by", before + by - 18 * (if (by > 0) 1 else -1), panes().first.toFloat(), 2f)
            }
        }
    }

    @Test fun the_width_is_kept_as_a_share_that_a_smaller_window_does_not_change() {
        window = DpSize(1400.dp, 876.dp)
        show()
        awaitChat()
        drag(300f)
        val wide = panes(); val share = kept().chatShare!!
        assertEquals(wide.first / 1288f, share, 0.002f)
        for (size in listOf(DpSize(960.dp, 600.dp), UPRIGHT, ON_A_PHONE)) { turn(size); assertEquals("$size", share, kept().chatShare) }
        turn(DpSize(960.dp, 600.dp))
        assertEquals("fitted to what there is", 360, panes().second)
        rule.runOnIdle { handle.fetchSemanticsNode().config[SemanticsActions.CustomActions].single { it.label == "Wider" }.action() }
        drag(200f)
        turn(DpSize(1400.dp, 876.dp))
        assertEquals("and back, also after a try to go further there", wide, panes())
    }

    @Test fun the_handle_speaks_and_obeys_the_arrow_keys() {
        window = DpSize(1400.dp, 876.dp)
        show()
        awaitChat()
        fun says() = handle.fetchSemanticsNode().config[SemanticsProperties.StateDescription]
        fun action(name: String) = rule.runOnIdle { handle.fetchSemanticsNode().config[SemanticsActions.CustomActions].single { it.label == name }.action() }
        assertEquals("40 percent", says())
        action("Wider"); assertEquals("45 percent", says())
        action("Narrower"); action("Narrower"); assertEquals("35 percent", says())
        handle.requestFocus().performKeyInput { pressKey(Key.DirectionRight); pressKey(Key.DirectionRight); pressKey(Key.DirectionRight); pressKey(Key.DirectionLeft) }
        assertEquals("45 percent", says())
        handle.assertIsFocused()
        repeat(12) { action("Wider") }
        assertEquals("at the limit", 360, panes().second)
        action("Usual width"); assertEquals("40 percent", says())
    }

    @Test fun a_long_drag_keeps_the_place_and_a_finger_on_the_handle_can_scroll() {
        route = Route.Chat; window = DpSize(1400.dp, 876.dp)
        show()
        awaitTalk()
        val long = hasText("message 20 word", substring = true)
        rule.waitUntil(20_000) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(100f, 700f, 2_000) }; nodes(long).isNotEmpty() }
        repeat(2) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(100f, 700f, 2_000) } }
        fun gone() = nodes(long).single().let { (100 - it.positionInRoot.y) / it.size.height }
        val before = gone()
        val from = handle.fetchSemanticsNode().boundsInRoot.center
        val all = rule.onNodeWithTag("window")
        all.performTouchInput { down(from) }
        for (by in listOf(20f, -20f, 20f)) { repeat(15) { all.performTouchInput { moveBy(Offset(by, 0f)) } }; assertEquals("while it moves", before, gone(), 0.05f) }
        all.performTouchInput { up() }
        assertEquals("after it", before, gone(), 0.05f)
        val width = panes()
        handle.performTouchInput { down(center - Offset(8f, 0f)); repeat(20) { moveBy(Offset(0f, 15f)) }; up() }
        assertTrue("the chat has scrolled: $before, ${gone()}", gone() < before - 0.01f)
        assertEquals("and the line stands", width, panes())
    }

    @Test fun a_long_card_keeps_its_place_while_the_line_moves() {
        val id = "nous:agent:micro_app:report"
        receive(id, "Report", 0, """{"id":"root","component":"Text","text":"${(1..40).joinToString("\\n\\n") { "part $it" + " of a long report".repeat(12) }}"}""")
        route = Route.Surface(id, Route.Chat); window = DpSize(1400.dp, 876.dp)
        show()
        awaitChat()
        rule.onNodeWithText("part 20 ", substring = true).performScrollTo()
        fun first() = (1..40).first { nodes(hasText("part $it ", substring = true)).single().boundsInRoot.let { b -> b.height > 0 && b.bottom > 150 } }
        val before = first()
        for (by in listOf(200f, 900f, -1300f, 400f)) { drag(by); assertEquals("after $by", before.toFloat(), first().toFloat(), 1f) }
    }

    /** The card's edge lies under a part of the handle. */
    @Test fun a_tap_beside_the_line_reaches_what_lies_there() {
        window = DpSize(1400.dp, 876.dp)
        show()
        awaitChat()
        drag(900f)
        fun card() = button("Energy use").performScrollTo().getUnclippedBoundsInRoot()
        turn(DpSize(1400.dp, card().let { it.top + it.bottom }))   // now it is as high as the handle
        val on = handle.getUnclippedBoundsInRoot().right - card().left
        assertTrue("the handle lies on $on of it", on > 4.dp && card().let { (it.top + it.bottom) / 2 in handle.getUnclippedBoundsInRoot().run { top..bottom } })
        handle.performTouchInput { click(center) }
        assertEquals("on the line itself", Route.Inbox, at())
        handle.performTouchInput { click(centerRight - Offset(2f, 0f)) }
        assertTrue("${at()}", at() is Route.Surface)
    }

    // ------------------------------------------------------------ Hide, Back

    @Test fun hide_and_back_close_the_card_and_then_back_leaves_the_app() {
        window = UPRIGHT
        show()
        for (close in listOf({ button("Hide").assertHeightIsAtLeast(48.dp).performClick(); Unit }, ::press)) {
            button(TITLE).performScrollTo().performClick()
            assertEquals(Route.Surface(TRIP), at())
            turn(SIDEWAYS)   // the chat appears after the card and must not catch the press
            close()
            assertEquals(Route.Inbox to 0, at() to shown("Hide"))
            assertFalse("chat and cards are both there: Back leaves the app", rule.runOnIdle { back.hasEnabledCallbacks() })
            turn(UPRIGHT)
        }
        press()
        assertEquals("the cards alone lead to the chat first", Route.Chat to false, at() to rule.runOnIdle { back.hasEnabledCallbacks() })
    }

    // -------------------------------------------------------------- the rail

    private fun SemanticsNode.spoken() = config[SemanticsProperties.ContentDescription].single()

    @Test fun the_rail_has_the_items_of_the_bar() {
        show()
        fun items() = nodes(isItem).map { it.spoken() to it.config[SemanticsProperties.Selected] }
        for (place in listOf(Route.Inbox, Route.Settings)) {
            go(place); turn(ON_A_PHONE)
            val bar = items()
            assertEquals("the bar at $place", listOf("Chat" to false, "Updates" to false, CARDS to (place == Route.Inbox), "Settings" to (place == Route.Settings)), bar)
            for (size in listOf(UPRIGHT, DpSize(850.dp, 390.dp))) { turn(size); assertEquals("the rail at $place, $size", bar, items()) }
            turn(SIDEWAYS)
            assertEquals("the same places, and both that are on the screen", bar.map { (name, on) -> name to (on || name == "Chat") }, items())
        }
        rule.onNodeWithContentDescription("Chat").performClick()
        assertEquals("beside the chat the cards come back", 1, nodes(hasText("Cards") and isHeading).size)
        go(Route.Updates)
        assertEquals("the updates take both panes", listOf("Updates"), items().filter { it.second }.map { it.first })
        rule.onNodeWithContentDescription(CARDS).performClick()
        assertEquals(Route.Inbox, at())
        for (open in listOf(Route.Chat, Route.Surface(TRIP, Route.Chat), Route.Surface(TRIP))) { go(open); rule.onNodeWithContentDescription(CARDS).assertIsSelected() }
        rule.onNodeWithContentDescription("Settings").performClick()
        assertEquals("the card goes with its list", Route.Settings to 0, at() to shown("Hide"))
    }

    // ------------------------------------------------------- a wide page

    @Test fun settings_have_two_columns_where_there_is_room() {
        graph.settings.sideBySide = false; route = Route.Settings; window = DpSize(1400.dp, 876.dp)
        show()
        val groups = listOf("This device", "Notifications", "Appearance", "Screen", "Help")
        groups.map(::heading).let { (device, alerts, look, screen, help) ->
            assertEquals("side by side", alerts.top.value, device.top.value, 0.5f)
            assertEquals("a page of 960", 960f / 2 + 12, (device.left - alerts.left).value, 1f)
            assertTrue("one under another", listOf(alerts, look, screen, help).zipWithNext().all { (a, b) -> a.left == b.left && a.bottom < b.top })
            assertEquals("the title stands over them", alerts.left.value, heading("Settings").left.value, 0.5f)
        }
        assertTrue("what removes the device is the last in its column", button("Remove this device").getUnclippedBoundsInRoot().run { top > heading("This device").bottom && left >= heading("This device").left })
        for (turned in listOf("upright" to { turn(UPRIGHT) }, "large text" to { turn(DpSize(1400.dp, 876.dp)); rule.runOnIdle { textSize = 2f } }, "beside the chat" to { rule.runOnIdle { textSize = 1f; graph.settings.sideBySide = true } })) {
            turned.second()
            val there = groups.filter { nodes(hasText(it) and isHeading).isNotEmpty() }.map(::heading) + button("Remove this device").getUnclippedBoundsInRoot()
            assertTrue("${turned.first}: one column", there.size >= 5 && there.zipWithNext().all { (a, b) -> a.bottom < b.top })
        }
        rule.onNodeWithText("Web companion").assertHasClickAction()
    }

    @Test fun without_a_chat_settings_do_not_offer_to_put_it_beside_the_cards() {
        talk = MockResponse.Builder().code(404).body("""{"error":{"code":"CHAT_OFF","message":"The chat is off."}}""").build()
        route = Route.Chat
        show()
        rule.waitUntil(5_000) { rule.runOnIdle { route } == Route.Inbox }
        go(Route.Settings)
        heading("Help")
        assertEquals(0, nodes(hasText("Chat and cards side by side")).size)
    }

    @Test fun groups_of_an_open_app_stand_in_pairs_where_there_is_room() {
        val app = "nous:agent:micro_app:house"
        val long = (1..60).joinToString(" ") { "word" }
        receive(app, "House", 0, """
            {"id":"root","component":"Column","children":["header","first","a","b","c","d","footer"]},
            {"id":"header","component":"AppHeader","title":"House"},
            {"id":"first","component":"Section","title":"In short","layout":"hero","child":"words"},{"id":"words","component":"Text","text":"$long"},
            {"id":"a","component":"Section","title":"Power","child":"at"},{"id":"at","component":"Text","text":"Less than in May"},
            {"id":"b","component":"Section","title":"Notes","layout":"accordion","child":"bt"},{"id":"bt","component":"Text","text":"Read the meter"},
            {"id":"c","component":"Section","title":"By month","child":"ct"},{"id":"ct","component":"DataTable","columns":[${"abcde".toList().joinToString { """{"key":"$it","label":"$it"}""" }}],"rows":[{"a":"1"}]},
            {"id":"d","component":"Section","title":"Next","child":"dt"},{"id":"dt","component":"Text","text":"Nothing"},
            {"id":"footer","component":"AppFooter","showRefresh":true}""")
        graph.settings.sideBySide = false; route = Route.Surface(app); window = DpSize(1400.dp, 876.dp)
        show()
        val edge = 112 + (1400 - 112 - 960) / 2f
        assertEquals("no frame: the words begin where the page does", edge, heading("In short").left.value, 0.5f)
        assertEquals("a text runs no wider than it can be read", 640f, box(long).run { right - left }.value, 12f)
        fun pair() = (heading("Notes").top - heading("Power").top).value to (heading("Notes").left - heading("Power").left).value
        assertEquals(0f to 960f / 2 + 12, pair())
        assertTrue("many columns need the whole page", heading("By month").top > heading("Power").bottom && heading("Next").top > heading("By month").bottom)
        rule.onNode(hasText("Notes") and hasClickAction()).performClick()
        rule.onNodeWithText("Read the meter").assertExists()
        turn(UPRIGHT)
        assertTrue("one under another", pair().first > 0 && pair().second == 0f)
        rule.onNodeWithText("Read the meter").assertExists()   // still open
        turn(DpSize(1400.dp, 876.dp))
        rule.onNodeWithText("Read the meter").assertExists()
    }

    /** "Connecting" is longer than "Live". If the rail followed the word, the panes would jump with the connection. */
    @Test fun the_rail_is_as_wide_as_its_words_and_stays_so_when_the_connection_changes() {
        show()
        awaitChat()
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
        awaitChat()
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
        awaitChat()
        fun time() = rule.onNodeWithTag("stamp", useUnmergedTree = true).getUnclippedBoundsInRoot()
        assertTrue("beside: ${time()}", time().left > heading(TITLE).right && time().top < heading(TITLE).bottom)
        rule.runOnIdle { textSize = 2f; window = DpSize(960.dp, 800.dp) }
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
        for (y in listOf(40, 798)) assertEquals("the line, at $y", Themes.day.border, p[112 + 467, y])
        assertEquals("a head is 56 high", 28f + 56f / 2, heading("Chat").let { it.top + it.bottom }.value / 2, 1.5f)
    }

    @Test fun nothing_stands_behind_a_camera_or_the_keyboard() {
        route = Route.Surface(TRIP)
        show(edges(top = 28, left = 40, right = 30, keyboard = 400))
        assertEquals("the keyboard takes no pane away", 1, shown("Hide"))
        assertEquals("the rail keeps clear of the camera", 40 + 112, railWidth())
        assertTrue(rule.onNodeWithContentDescription(CARDS).getUnclippedBoundsInRoot().left >= 50.dp)
        assertEquals("the chat does not do so a second time", 152f + 16f, heading("Chat").left.value, 0.5f)
        assertTrue("Hide keeps clear of the other side", button("Hide").getUnclippedBoundsInRoot().right <= 1250.dp)
        button("Plan").performClick()
        assertTrue("the field stands above the keyboard", rule.onNode(hasSetTextAction() and hasText("Who comes along")).performScrollTo().getUnclippedBoundsInRoot().bottom <= 400.dp)
        assertTrue("the chat's too", rule.onNodeWithContentDescription(FIELD).getUnclippedBoundsInRoot().bottom <= 400.dp)
        rule.onNodeWithContentDescription("Settings").assertExists()   // the bar of a phone goes, the rail stays
    }

    @Test fun on_a_phone_on_its_side_the_field_beats_the_heading() {
        window = DpSize(760.dp, 360.dp); route = Route.Chat
        show(edges(top = 28, keyboard = 235))
        rule.onNodeWithContentDescription("Settings").assertExists()   // the rail, not the bar of a phone
        awaitChat()
        val field = rule.onNodeWithContentDescription(FIELD)
        assertTrue("the field is whole", with(rule.density) { field.fetchSemanticsNode().size.height.toDp() } >= 48.dp)
        assertTrue("and above the keyboard", field.getUnclippedBoundsInRoot().let { it.top >= 28.dp && it.bottom <= 125.dp })
    }

    // ---------------------------------------------- the order of a screen reader

    /** The head stands outside the part that scrolls, which is a group of its own. Without a group around both, the two heads would be read before the two pages. */
    @Test fun rail_chat_and_card_are_read_one_after_the_other() {
        route = Route.Surface(TRIP)
        show()
        fun group(head: String) = generateSequence(rule.onNode(hasText(head) and isHeading, useUnmergedTree = true).fetchSemanticsNode()) { it.parent }
            .last { it.config.getOrNull(SemanticsProperties.IsTraversalGroup) == true }.boundsInRoot.let { it.left.toInt() to it.right.toInt() }
        assertEquals(listOf(0 to 112, 112 to 579, 580 to 1280), listOf("Nous", "Chat", TITLE).map(::group))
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
                        else -> error("not drawn here")
                    }
                }
                if (bar) BottomBar(route, 1, 0) { }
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
