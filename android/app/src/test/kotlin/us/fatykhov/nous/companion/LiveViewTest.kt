package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.graphics.Bitmap
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.activity.ComponentDialog
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.focus.FocusManager
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.WindowInsets
import androidx.compose.ui.test.WindowSize
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsNotDisplayed
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.click
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasScrollToIndexAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.core.view.WindowInsetsCompat
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowDialog
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

/** What Nous sees in its browser or on a computer, from the chat's answers and the pictures of a real socket. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LiveViewTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val asked = CopyOnWriteArrayList<String>()
    private val tokens = Collections.synchronizedSet(mutableSetOf<String?>())
    @Volatile private var steps = ""
    @Volatile private var status = "running"
    /** What stands above it in the conversation. */
    @Volatile private var earlier = ""
    @Volatile private var rev = 1
    /** What stands below it. */
    @Volatile private var next = ""
    /** The first message of the current conversation. */
    @Volatile private var begins = 1
    @Volatile private var gone = false
    @Volatile private var broken = false
    @Volatile private var slow = 0L
    private val since = java.util.concurrent.ConcurrentHashMap<String, Long>()
    private val jpeg = Buffer().also { Bitmap.createBitmap(1280, 800, Bitmap.Config.ARGB_8888).compress(Bitmap.CompressFormat.JPEG, 80, it.outputStream()) }.readByteString()
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.target
                return when {
                    path.startsWith("/conversation/views/") -> {
                        asked += path.removePrefix("/conversation/views/"); since.putIfAbsent(path.substringAfterLast('/'), System.currentTimeMillis()); tokens += request.headers[DeviceToken.HEADER]
                        if (gone) MockResponse.Builder().code(410).build() else if (broken) MockResponse.Builder().code(503).build() else MockResponse.Builder().code(200).headersDelay(slow, TimeUnit.MILLISECONDS).setHeader("Content-Type", "image/jpeg").body(Buffer().write(jpeg)).build()
                    }
                    path.startsWith("/conversation/messages") -> MockResponse.Builder().code(200).body(
                        """{"rev":"r$rev","start":$begins,"reset":false,"more":false,"messages":[$earlier
                           {"id":101,"role":"user","origin":"app","status":"done","parts":[{"type":"text","text":"Look"}],"at":"2026-12-23T12:00:00+00:00"},
                           {"id":102,"role":"assistant","origin":"app","status":"$status","reply_to":101,"parts":[],"at":"2026-12-23T12:00:01+00:00","steps":{"seconds":9,"items":[$steps]}}$next]}""",
                    ).apply { if ("seen=" in path) headersDelay(200, TimeUnit.MILLISECONDS) }.build()
                    else -> MockResponse.Builder().code(404).build()
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Chat)
    private var window by mutableStateOf(DpSize.Unspecified)
    private lateinit var focus: FocusManager

    @Before fun paired() {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { true })
        val base = "http://localhost:${server.port}"
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Tablet", null), base))
    }
    @After fun close() { rule.runOnUiThread { graph.chat.forget() }; server.close() }

    private fun step(kind: String, state: String, views: String = "") = """{"kind":"$kind","label":"Using it","detail":"To read the prices","state":"$state","seconds":4,"count":1${if (views.isEmpty()) "" else ""","views":[$views]"""}}"""
    private fun says(vararg items: String, ends: String = "running") { steps = items.joinToString(","); status = ends; rev++ }
    private fun start(at: Route = Route.Chat) { route = at; rule.setContent {
        focus = LocalFocusManager.current
        DeviceConfigurationOverride(DeviceConfigurationOverride.WindowInsets(WindowInsetsCompat.Builder().build())) {
            if (window == DpSize.Unspecified) CompanionApp(graph, route) { route = it } else DeviceConfigurationOverride(DeviceConfigurationOverride.WindowSize(window)) { CompanionApp(graph, route) { route = it } }
        }
    } }
    private fun wait(what: String, done: () -> Boolean) = try { rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); done() } } catch (e: Throwable) { throw AssertionError("never: $what; asked $asked", e) }
    private fun there(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    private fun named(text: String) = rule.onAllNodesWithContentDescription(text).fetchSemanticsNodes().isNotEmpty()

    @Test fun on_a_phone_it_stands_under_the_line_and_the_pictures_are_in_the_panel_afterwards() {
        says(step("browser", "running"))
        start()
        wait("its place") { there("The page will appear here.") && there("What Nous sees now") }
        says(step("browser", "running", """{"run":"0123456789ab","count":3}"""))
        wait("the newest picture") { named("Nous's browser, picture 3") }
        assertEquals("only the newest", listOf("0123456789ab/3"), asked.toList()); assertEquals(setOf<String?>(SAMPLE_TOKEN), tokens.toSet())
        rule.onNodeWithContentDescription("Nous's browser, picture 3").getUnclippedBoundsInRoot().run { assertEquals(280f, width.value, 1f); assertEquals(175f, height.value, 1f) }
        rule.onNodeWithContentDescription("Nous's browser, picture 3").performClick()
        wait("large") { there("Picture 3 of 3") }
        rule.onNodeWithText("Next").assertIsNotEnabled()
        says(step("browser", "running", """{"run":"0123456789ab","count":4}"""))
        wait("it follows the newest") { there("Picture 4 of 4") }
        rule.onNodeWithText("Previous").performClick()
        wait("the one before") { there("Picture 3 of 4") }
        rule.onNodeWithText("Close").performClick()
        says(step("browser", "done", """{"run":"0123456789ab","count":4}"""), ends = "done")
        wait("the reply has ended") { there("Details") && !there("What Nous sees now") }
        rule.onNodeWithText("Details").performClick()
        wait("its pictures") { there("Show 4 pictures") }
        gone = true
        rule.onNodeWithText("Show 4 pictures").performClick()
        wait("the first of them") { there("Picture 1 of 4") && there("These pictures were kept for 7 days.") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun on_a_tablet_it_takes_the_column_until_something_else_is_wanted_there() {
        val screen = """{"run":"screen-0123456789ab","count":1,"source":"computer","width":1600,"height":900}"""
        says(step("service", "done", screen), step("think", "running"))
        start(Route.Inbox)
        wait("the column, between two steps too") { named("Nous's computer, picture 1") && there("Hide") && there("To read the prices") }
        assertFalse(there("What Nous sees now"))
        rule.onNodeWithContentDescription("Nous's computer, picture 1").getUnclippedBoundsInRoot().run { assertEquals(16 / 9f, width / height, 0.02f); assertTrue(left.value > 400) }
        rule.onNodeWithText("Cards").performClick()
        wait("the cards, and it stands under the line") { there("What Nous sees now") && !there("Hide") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun from_settings_the_cards_are_the_cards() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start(Route.Settings)
        wait("Settings keeps the column") { there("What Nous sees now") && !there("Hide") }
        rule.onNodeWithText("Cards").performClick()
        rule.waitForIdle(); assertEquals(Route.Inbox, route); assertTrue(there("What Nous sees now") && !there("Hide"))
    }

    @Test fun a_lost_picture_is_asked_for_again() {
        broken = true
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("it was asked for") { asked.isNotEmpty() }
        broken = false
        wait("it comes without another one") { named("Nous's browser, picture 1") }
    }

    @Test fun large_on_a_slow_line_each_picture_comes_to_its_end_and_the_words_are_about_the_one_that_is_there() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("the first") { named("Nous's browser, picture 1") }
        rule.onNodeWithContentDescription("Nous's browser, picture 1").performClick()
        wait("large") { there("Picture 1 of 1") }
        slow = 700; asked.clear()
        val seen = mutableSetOf<String>(); var n = 1; var next = 0L
        wait("some of them, though each next one is there before the last has loaded") {
            if (System.currentTimeMillis() > next) { next = System.currentTimeMillis() + 400; n++; says(step("browser", "running", """{"run":"0123456789ab","count":$n}""")) }
            (2..n).forEach { i ->
                if (there("Picture $i of $n")) { seen += "$i"; assertTrue("picture $i is named before it can be there", since["$i"].let { it != null && System.currentTimeMillis() - it >= slow }) }
            }
            seen.size >= 3
        }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun hidden_it_stays_away_for_this_reply() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("the column") { named("Nous's browser, picture 1") }
        rule.onNodeWithText("Hide").performClick()
        wait("the cards") { !named("Nous's browser, picture 1") }
        says(step("browser", "running", """{"run":"0123456789ab","count":2}"""))
        wait("the news of it") { graph.chat.messages.last().steps!!.items.single().views.single().count == 2 }
        rule.waitForIdle(); assertFalse(named("Nous's browser, picture 2") || there("What Nous sees now"))
    }

    // ------------------------------------------ the panel of the steps

    private val doing = "What Nous is doing"
    private fun details() = rule.onNodeWithText("Details").performClick()

    @Test fun on_a_phone_the_panel_covers_the_chat_and_back_closes_only_the_panel() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("the picture") { named("Nous's browser, picture 1") }
        details()
        wait("the panel, with the picture and the reason") { there(doing) && there("Nous's browser") && there("To read the prices") }
        assertFalse("the picture has one place", there("What Nous sees now"))
        rule.onNodeWithText(doing).assert(hasAnyAncestor(isDialog()))
        says(step("browser", "done", """{"run":"0123456789ab","count":1}"""), ends = "done")
        wait("it stays for the end") { there("What Nous did") && there("Thinking and writing") && there("Show 1 picture") }
        rule.runOnUiThread { ShadowDialog.getLatestDialog().let { (it as ComponentDialog).onBackPressedDispatcher.onBackPressed() } }
        wait("the chat") { !there("What Nous did") && there("Details") }
        assertEquals(Route.Chat, route)
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun on_a_tablet_the_panel_takes_the_column_and_gives_it_back() {
        question { rule.onNodeWithText("Which glaze?").performTouchInput { click() } }   // beside the chat stands a card
        rule.mainClock.advanceTimeBy(31_000)
        wait("the picture beside the chat") { there("Hide") }
        val chat = chatWidth
        rule.onNodeWithText("Hide").performClick()
        wait("the card") { there("Which glaze?") }
        details()
        wait("the panel, with the picture that was hidden") { there(doing) && named("Nous's browser, picture 1") }
        assertFalse(there("Which glaze?") || there("What Nous sees now")); assertEquals(chat, chatWidth)
        rule.runOnUiThread { rule.activity.onBackPressedDispatcher.onBackPressed() }
        wait("the card again") { there("Which glaze?") && !there(doing) }
        assertEquals(Route.Inbox, route); assertFalse("still hidden", named("Nous's browser, picture 1"))
        details(); wait("the panel") { there(doing) }
        rule.onNodeWithText("Cards").performClick()
        wait("the cards are wanted") { there("Which glaze?") && !there(doing) }
        rule.onNodeWithText("Settings").performClick()
        wait("Settings") { !there("Which glaze?") }
        details(); wait("the panel") { there(doing) }
        rule.onNodeWithText("Settings").performClick()
        wait("Settings again") { !there(doing) }
        rule.onNodeWithText("Cards").performClick()
        details(); wait("the panel") { there(doing) }
        begins = 200; rev++
        wait("another conversation") { !there(doing) && there("Which glaze?") }
        rule.runOnIdle { assertEquals(null, graph.details) }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun after_the_panel_the_column_stands_where_it_was() {
        graph.store.connection = Connection.LIVE
        fun id(n: Int) = "nous:agent:approval_gate:g$n"
        for (n in 1..6) graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"${id(n)}","catalogId":"c","dataModel":{},
            "components":[{"id":"root","component":"Column","children":[${(1..30).joinToString { "\"t$it\"" }}]}${(1..30).joinToString("") { """,{"id":"t$it","component":"Text","text":"Line $it of $n"}""" }}],
            "metadata":{"extensions":{"com_nous_title":"Card $n","com_nous_priority":2}}}}""").jsonObject)
        says(step("think", "running"))
        start(Route.Inbox)
        wait("the cards") { there("Line 1 of 1") && there("Using it") }
        fun top(words: String) = rule.onNodeWithText(words).getUnclippedBoundsInRoot().top
        fun away(words: String) {
            rule.onNodeWithText(words).performScrollTo(); rule.waitForIdle(); val top = top(words)
            details(); wait("the panel") { there(doing) && !there(words) }
            rule.onNodeWithText("Close").performClick(); wait("back") { there(words) && !there(doing) }
            assertEquals(words, top, top(words)); rule.onNodeWithText(words).assertIsDisplayed()
        }
        away("Line 20 of 4")
        rule.runOnIdle { route = Route.Surface(id(5)) }; wait("one card") { !there("Line 20 of 4") && there("Line 1 of 5") }
        away("Line 30 of 5")
        details(); wait("the panel") { there(doing) }
        rule.runOnIdle { graph.store.apply(null, Json.parseToJsonElement("""{"deleteSurface":{"surfaceId":"${id(5)}"}}""").jsonObject) }
        rule.onNodeWithText("Close").performClick(); wait("it was closed meanwhile") { !there(doing) && !there("Line 1 of 5") }
        rule.onNodeWithText("Cards").performClick(); wait("the cards") { there("Line 1 of 1") }
        rule.onNodeWithText("Line 1 of 1").assertIsDisplayed()
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun the_picture_beside_the_chat_leads_to_the_panel_and_another_reply_replaces_it() {
        earlier = """{"id":99,"role":"user","origin":"app","status":"done","parts":[{"type":"text","text":"First"}],"at":"2026-12-23T11:00:00+00:00"},
            {"id":100,"role":"assistant","origin":"app","status":"done","reply_to":99,"parts":[{"type":"text","text":"Done."}],"at":"2026-12-23T11:00:01+00:00","steps":{"seconds":9,"items":[{"kind":"read","label":"Read the list","state":"done","seconds":4,"count":1}]}},"""
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start(Route.Inbox)
        wait("the picture beside the chat") { besideTheChat() }
        rule.onAllNodesWithText("Details").let { it.assertCountEquals(3); it[2].performClick() }
        wait("the panel") { there(doing) && named("Nous's browser, picture 1") && !there("Hide") }
        rule.onAllNodesWithText("Details")[0].performClick()
        wait("the steps of the first reply, and the picture in the chat") { there("What Nous did") && there("Read the list") && there("What Nous sees now") }
        rule.onAllNodesWithText("Details")[0].performClick()
        wait("the picture beside the chat again") { besideTheChat() && !there("What Nous did") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun the_line_of_what_did_not_work_opens_the_panel_at_that_step_each_time() {
        says((1..30).joinToString(",") { step("read", if (it == 25) "failed" else "done") }, ends = "done")
        start(Route.Inbox)
        fun failed() = rule.onNodeWithText("It did not work.", substring = true)
        fun line() = rule.onNodeWithText("1 step did not work:", substring = true).performClick()
        wait("the reply") { there("Details") }
        line(); wait("the panel") { there("What Nous did") }
        rule.waitForIdle(); failed().assertIsDisplayed()
        rule.onAllNodesWithText("Using it")[0].performScrollTo(); rule.waitForIdle(); failed().assertIsNotDisplayed()
        line(); rule.waitForIdle()
        assertTrue("it stays open", there("What Nous did")); failed().assertIsDisplayed()
    }

    /** Another question is asked, and its reply has no steps yet or the first one. */
    private fun asksAgain(id: Int, first: String?) {
        next += """,{"id":$id,"role":"user","origin":"app","status":"done","parts":[{"type":"text","text":"And $id?"}],"at":"2026-12-23T12:01:00+00:00"},
            {"id":${id + 1},"role":"assistant","origin":"app","status":"running","reply_to":$id,"parts":[],"at":"2026-12-23T12:01:01+00:00","steps":${first?.let { """{"seconds":2,"items":[{"kind":"read","label":"$it","state":"running","seconds":1,"count":1}]}""" }}}"""
        rev++
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun beside_the_chat_the_panel_goes_on_with_the_next_reply_from_its_first_step() {
        says(step("read", "done"), ends = "done")
        start(Route.Inbox)
        wait("the reply") { there("Details") }
        details(); wait("its steps") { there("What Nous did") }
        asksAgain(103, null)
        wait("the next question") { there("And 103?") }
        rule.waitForIdle(); assertTrue("it has no step yet", there("What Nous did"))
        next = ""; asksAgain(103, "Reading the list")
        wait("its first step") { there(doing) && graph.details?.reply == 104L }
        rule.onAllNodesWithText("Details")[0].performClick()
        wait("the older one") { there("What Nous did") }
        asksAgain(105, "Reading the plan")
        wait("the one after that") { there("Reading the plan") }
        rule.waitForIdle(); assertEquals("an older one stays", 102L, graph.details?.reply)
    }

    @Test fun over_the_chat_the_panel_stays_at_its_reply() {
        says(step("read", "done"), ends = "done")
        start()
        wait("the reply") { there("Details") }
        details(); wait("its steps") { there("What Nous did") }
        asksAgain(103, "Reading the list")
        wait("the next reply") { there("Reading the list") }
        rule.waitForIdle(); assertEquals(102L, graph.details?.reply); assertTrue(there("What Nous did"))
    }

    private val none = "Nous took no steps for this reply."; private val soon = "The next step appears here."
    /** The app has read that the reply has a step, or none: Nous takes a short "Thinking" away when it ends. */
    private fun read(reply: Long, steps: Boolean) { wait("the read of $reply") { graph.chat.messages.find { it.id == reply }?.let { (it.steps != null) == steps } == true }; rule.waitForIdle() }
    private fun stays(reply: Long, title: String) { assertEquals("the reply of the panel", reply, graph.details?.reply); assertTrue(title, there(title)) }
    private fun top(words: String, title: String) = rule.onNodeWithText(words, useUnmergedTree = true).getUnclippedBoundsInRoot().top - rule.onNodeWithText(title).getUnclippedBoundsInRoot().top
    private val reason = (1..400).joinToString(" ") { "reason $it" }
    private fun thinks(seconds: Int = 4) = """{"kind":"think","label":"Thinking","detail":"$reason","state":"running","seconds":$seconds,"count":1}"""

    /** Thinking is the only step, then Nous writes a sentence, then it uses tools. */
    private fun losesItsOnlyStep(sideBySide: Boolean) {
        graph.settings.sideBySide = sideBySide
        says(thinks()); start(); read(102, steps = true)
        details(); wait("the panel") { there(doing) }
        val top = top(reason, doing)
        says(); read(102, steps = false)
        stays(102, doing); assertTrue(there(soon))
        says(thinks(1)); read(102, steps = true)
        stays(102, doing); assertFalse(there(soon)); assertEquals("nothing has jumped", top.value, top(reason, doing).value, 1f)
        says(step("browser", "running")); wait("a tool") { there("To read the prices") }
        stays(102, doing)
    }
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun a_reply_that_loses_its_only_step_keeps_the_panel_side_by_side() = losesItsOnlyStep(true)
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun a_reply_that_loses_its_only_step_keeps_the_panel_beside_the_chat_alone() = losesItsOnlyStep(false)
    @Test fun a_reply_that_loses_its_only_step_keeps_the_panel_over_the_chat() = losesItsOnlyStep(true)

    private fun endsWithoutSteps(sideBySide: Boolean) {
        graph.settings.sideBySide = sideBySide
        says(step("think", "running")); start(); read(102, steps = true)
        details(); wait("the panel") { there(doing) }
        says(ends = "done"); read(102, steps = false)
        stays(102, "What Nous did"); assertTrue(there(none))
        rule.onNodeWithText("Close").performClick(); wait("only the owner closes it") { !there("What Nous did") }
    }
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun a_quick_reply_without_steps_keeps_the_panel_side_by_side() = endsWithoutSteps(true)
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun a_quick_reply_without_steps_keeps_the_panel_beside_the_chat_alone() = endsWithoutSteps(false)

    /** The panel has gone on with the next reply at its first "Thinking". */
    private fun followsAReplyThatLosesItsStep(sideBySide: Boolean) {
        graph.settings.sideBySide = sideBySide
        says(step("read", "done"), ends = "done"); start(); read(102, steps = true)
        details(); wait("its steps") { there("What Nous did") }
        asksAgain(103, "Thinking"); read(104, steps = true); wait("the next reply") { graph.details?.reply == 104L }
        next = ""; asksAgain(103, null); read(104, steps = false)
        stays(104, doing)
        next = ""; asksAgain(103, "Reading the list"); read(104, steps = true)
        stays(104, doing)
    }
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun the_next_reply_keeps_the_panel_without_its_step_side_by_side() = followsAReplyThatLosesItsStep(true)
    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun the_next_reply_keeps_the_panel_without_its_step_beside_the_chat_alone() = followsAReplyThatLosesItsStep(false)

    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun an_older_reply_stays_open_while_the_newest_loses_its_step_and_gets_one() {
        says(step("read", "done"), ends = "done")
        asksAgain(103, "Thinking"); start(); read(104, steps = true)
        rule.onAllNodesWithText("Details")[0].performClick(); wait("the older one") { there("What Nous did") }
        next = ""; asksAgain(103, null); read(104, steps = false)
        stays(102, "What Nous did")
        next = ""; asksAgain(103, "Reading the list"); read(104, steps = true)
        stays(102, "What Nous did")
    }

    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun the_chat_alone_lends_its_column_to_the_panel() {
        alone()
        val full = chatWidth
        details()
        wait("beside the chat") { there(doing) && chatWidth < full }
        rule.onNodeWithText(doing).assert(hasAnyAncestor(isDialog()).not())
        rule.onNodeWithText("Close").performClick()
        wait("the whole width") { !there(doing) && chatWidth == full }
        says(step("browser", "running", seenOnce))
        wait("the picture") { besideTheChat() }
        rule.onNodeWithText("Hide").performClick()
        details(); wait("the panel with the picture") { there(doing) && named("Nous's browser, picture 1") }
        rule.onNode(hasSetTextAction()).performTextInput("And the")
        rule.onNodeWithText("Close").performClick()
        wait("the chat alone") { !there(doing) }
        rule.waitForIdle(); assertFalse("what was hidden stays hidden", there("Hide") || named("Nous's browser, picture 1"))
    }

    @Test @Config(qualifiers = "w1318dp-h1318dp-mdpi") fun turned_the_panel_goes_along_with_the_chat_only() {
        window = DpSize(1318.dp, 824.dp)
        says(step("think", "running"))
        start()
        wait("the line") { there("Using it") }
        details(); wait("beside the chat") { there(doing) }
        window = DpSize(824.dp, 1318.dp)
        wait("over the chat") { there(doing) && rule.onAllNodes(isDialog()).fetchSemanticsNodes().isNotEmpty() }
        window = DpSize(1318.dp, 824.dp)
        wait("beside it again") { there(doing) && rule.onAllNodes(isDialog()).fetchSemanticsNodes().isEmpty() }
        rule.onNodeWithText("Cards").performClick()
        details(); wait("in place of the cards") { there(doing) }
        window = DpSize(824.dp, 1318.dp)
        wait("the cards alone, whose news of the chat has ended") { !there(doing) }
        rule.runOnIdle { assertEquals(null, graph.details) }
    }

    @Test @Config(qualifiers = "w840dp-h1300dp-mdpi") fun in_one_column_the_panel_stands_at_the_right_over_the_chat() {
        says(step("think", "running"))
        start()
        wait("the line") { there("Using it") }
        details()
        wait("the panel") { there(doing) }
        assertEquals(436f, rule.onNodeWithText(doing).getUnclippedBoundsInRoot().left.value, 1f)
        rule.onNode(isDialog()).performTouchInput { click(Offset(600f, 900f)) }
        rule.waitForIdle(); assertTrue("a tap in it", there(doing))
        rule.onNode(isDialog()).performTouchInput { click(Offset(100f, 900f)) }
        wait("a tap beside it closes it") { !there(doing) }
    }

    // ------------------------------------------ while the owner is at the cards

    /** A question with a field stands beside the chat, then Nous begins to use its browser. */
    private fun question(first: () -> Unit) {
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"nous:agent:approval_gate:glaze","catalogId":"c","dataModel":{"name":""},
            "components":[{"id":"root","component":"Column","children":["ask","name"]},{"id":"ask","component":"Text","text":"Which glaze?"},{"id":"name","component":"TextField","label":"Its name","value":{"path":"/name"}}],
            "metadata":{"extensions":{"com_nous_title":"Glaze","com_nous_priority":2}}}}""").jsonObject)
        says(step("think", "running"))
        start(Route.Inbox)
        wait("the question") { there("Which glaze?") && there("Using it") }
        first()
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        wait("under the line") { there("What Nous sees now") && named("Nous's browser, picture 1") }
        assertTrue(there("Which glaze?") && !there("Hide"))
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun a_field_with_the_focus_keeps_its_column() {
        val field = hasSetTextAction() and hasContentDescription("Message to Nous").not()
        question { rule.onNode(field).performSemanticsAction(SemanticsActions.RequestFocus) }   // no touch
        rule.mainClock.advanceTimeBy(40_000); rule.waitForIdle()
        rule.onNode(field).assertIsFocused(); assertFalse(there("Hide"))
        rule.onNodeWithContentDescription("Message to Nous").performSemanticsAction(SemanticsActions.RequestFocus)
        wait("the column once the owner writes in the chat") { there("Hide") && !there("What Nous sees now") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun a_touch_keeps_the_column_for_thirty_seconds() {
        question { rule.onNodeWithText("Which glaze?").performTouchInput { click() } }
        rule.mainClock.advanceTimeBy(15_000)
        rule.onNodeWithText("Which glaze?").performTouchInput { click() }
        rule.mainClock.advanceTimeBy(20_000); rule.waitForIdle()
        assertTrue("20 seconds after the last one", there("Which glaze?") && !there("Hide"))
        rule.mainClock.advanceTimeBy(11_000)
        wait("the column") { there("Hide") && !there("Which glaze?") }
        rule.onNodeWithContentDescription("Nous's browser, picture 1").performTouchInput { swipeDown() }
        rule.waitForIdle(); assertTrue("a touch on it does not send it away", there("Hide"))
    }

    // ------------------------------------------ the chat alone in a wide window: "side by side" is switched off

    private val seenOnce = """{"run":"0123456789ab","count":1}"""
    private val chatWidth get() = rule.onNode(hasScrollToIndexAction()).fetchSemanticsNode().size.width
    private fun besideTheChat() = there("Hide") && named("Nous's browser, picture 1")
    /** The switch is off, and above the running reply stands a conversation with a reply longer than the screen. */
    private fun alone() {
        graph.settings.sideBySide = false
        earlier = (1..20).joinToString("") { """{"id":$it,"role":"${if (it % 2 == 1) "user" else "assistant"}","origin":"app","status":"done","parts":[{"type":"text","text":"message $it${if (it == 18) (1..900).joinToString(" ", " ") { n -> "word $n" } else ""}"}],"at":"2026-12-23T11:00:00+00:00"},""" }
        says(step("think", "running"))
        start()
        wait("the chat alone") { there("message 20") && !there("Hide") }
    }

    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun the_chat_alone_lends_a_column_and_the_reader_stays_at_the_same_words() {
        alone()
        val full = chatWidth; val long = hasText("message 18 word", substring = true)
        fun gone() = rule.onAllNodes(long).fetchSemanticsNodes().single().let { (rule.onNode(hasScrollToIndexAction()).fetchSemanticsNode().positionInRoot.y - it.positionInRoot.y) / it.size.height }
        repeat(2) { rule.onNode(hasScrollToIndexAction()).performTouchInput { swipeDown(100f, 600f, 2_000) } }
        val before = gone(); assertTrue("in the middle of it: $before", before in 0.1f..0.95f)
        repeat(2) {
            says(step("browser", "running", seenOnce))
            wait("the column") { besideTheChat() && chatWidth < full }
            assertEquals("as wide as chosen or usual", 482f, chatWidth.toFloat(), 3f); assertFalse(there("What Nous sees now"))
            rule.waitForIdle(); assertEquals("the same words beside it", before, gone(), 0.03f)
            says(step("browser", "done", seenOnce), step("think", "running"), ends = if (it == 0) "running" else "done")
            if (it == 0) { rule.onNodeWithText("Cards").performClick(); wait("the cards alone") { !there("Hide") && !there("New chat") }; rule.onNodeWithText("Chat").performClick(); wait("the column again") { besideTheChat() } }
        }
        wait("the whole width again") { !there("Hide") && chatWidth == full }
        rule.waitForIdle(); assertEquals("the same words again", before, gone(), 0.03f)
        assertFalse("the switch is as it was", graph.settings.sideBySide)
    }

    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun the_end_of_the_chat_stays_in_view_when_the_column_comes_and_goes() {
        alone()
        val full = chatWidth
        fun atTheEnd() = rule.onNode(hasScrollToIndexAction()).fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange].let { it.value() >= it.maxValue() }
        assertTrue(atTheEnd())
        says(step("browser", "running", seenOnce))
        wait("the column") { besideTheChat() && chatWidth < full }
        rule.waitForIdle(); assertTrue(atTheEnd() && there("Using it"))
        rule.onNodeWithText("Hide").performClick()
        wait("the whole width") { chatWidth == full }
        rule.waitForIdle(); assertTrue(atTheEnd() && there("Using it") && !there("What Nous sees now"))
    }

    @Test @Config(qualifiers = "w1318dp-h824dp-land-mdpi") fun while_the_owner_types_the_column_neither_comes_nor_goes() {
        alone()
        val full = chatWidth; val field = rule.onNode(hasSetTextAction())
        field.performTextInput("And the")   // no keyboard on the screen: the tablet has one of its own
        says(step("browser", "running", seenOnce))
        wait("under the line") { there("What Nous sees now") }
        rule.waitForIdle(); assertEquals(full, chatWidth)
        rule.runOnIdle { focus.clearFocus() }   // the draft stays
        wait("the column") { besideTheChat() }
        val narrow = chatWidth
        field.performTextInput(" red one")
        says(step("browser", "done", seenOnce), ends = "done")
        val end = System.currentTimeMillis() + 4_500
        wait("longer than the 3 seconds") { System.currentTimeMillis() > end }
        assertTrue(besideTheChat()); assertEquals(narrow, chatWidth)
        rule.onNodeWithText("Hide").performClick()
        wait("Hide is the owner's own wish") { !there("Hide") && chatWidth == full }
    }

    @Test @Config(qualifiers = "w1318dp-h1318dp-mdpi") fun upright_it_stays_under_its_step() {
        window = DpSize(824.dp, 1318.dp)
        alone()
        says(step("browser", "running", seenOnce))
        wait("under the line") { there("What Nous sees now") && named("Nous's browser, picture 1") }
        assertFalse(there("Hide"))
        window = DpSize(1318.dp, 824.dp)
        wait("sideways the column") { besideTheChat() }
    }
}
