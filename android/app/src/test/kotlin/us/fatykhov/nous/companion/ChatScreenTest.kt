package us.fatykhov.nous.companion

import android.content.ClipboardManager
import android.graphics.Bitmap
import android.os.SystemClock
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.ForcedSize
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.SemanticsNodeInteraction
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertHasNoClickAction
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasScrollToIndexAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeDown
import androidx.compose.ui.test.swipeUp
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.channels.Channel
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import kotlinx.serialization.json.putJsonObject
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
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowSystemClock
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatChart
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.Markdown
import us.fatykhov.nous.companion.core.QuickCard
import us.fatykhov.nous.companion.core.Step
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.ChatPlace
import us.fatykhov.nous.companion.ui.ChatScreen
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Themes
import java.io.File
import java.net.InetAddress
import java.time.Instant
import java.util.TimeZone

private val YEAR = java.time.Year.now()   // a day of another year is written with its year
private val AT = "$YEAR-12-22T14:00:00+00:00"
/** Just inside the left edge of a reply, at one pixel per dp. */
private const val LEFT = 18
private const val MOVED = "Shown again further down"

/** The conversation: who said what, what Nous is doing, and that the list follows its end but never moves a reader who has scrolled up. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatScreenTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private lateinit var graph: AppGraph
    private lateinit var held: Chat
    private val changes = mutableIntStateOf(0)
    private val chat = { changes.intValue; held }
    private val place = ChatPlace()
    private val opened = mutableListOf<String>()

    /** Notes what is asked for and never answers, so that only the test changes what the chat holds. */
    private val asked = mutableListOf<String>()
    private var reading = 0
    private val sent = mutableListOf<String>()
    private var posted: Http.Response? = null
    private val silent = object : Http {
        override suspend fun get(path: String): Http.Response {
            asked += path; reading++
            try { awaitCancellation() } finally { reading-- }
        }
        override suspend fun postJson(path: String, body: String): Http.Response { sent += body; return posted ?: awaitCancellation() }
        override suspend fun putJson(path: String, body: String): Http.Response = awaitCancellation()
        override suspend fun delete(path: String): Http.Response = awaitCancellation()
        override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = awaitCancellation()
    }

    @Before fun aChat() {
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        held = Chat(silent, File(graph.appContext.cacheDir, "chat.json"), graph.mainScope, hasDeviceToken = { true })
        held.onChange { changes.intValue++ }
    }

    // ------------------------------------------------------------------ what the chat holds

    private fun set(field: String, value: Any) = Chat::class.java.getDeclaredField(field).run { isAccessible = true; set(held, value) }

    /** What an answer of the server would leave behind. */
    private fun hold(messages: List<ChatMessage>, state: ChatState = ChatState.LIVE, hasOlder: Boolean = false, loadingOlder: Boolean = false) {
        rule.runOnIdle {
            set("messages", messages); set("state", state); set("hasOlder", hasOlder); set("loadingOlder", loadingOlder)
            changes.intValue++
        }
        rule.waitForIdle()
    }

    private fun text(words: String) = ChatPart.Text(words, Markdown.parse(words, quotes = true))
    private fun app(id: String = "s", title: String = "Lisbon trip budget", state: String = "open") = ChatPart.Surface(id, title, "micro_app", state, null)
    private fun yours(id: Long, words: String, at: String = AT) = ChatMessage(id, "user", "companion", "done", null, "c-$id", "s-1", at, null, listOf(text(words)))
    private fun reply(id: Long, vararg parts: ChatPart, status: String = "done", activity: String? = null, at: String = AT, role: String = "assistant") =
        ChatMessage(id, role, "companion", status, id - 1, null, "s-1", at, activity, parts.toList())
    private fun growing(id: Long, vararg parts: ChatPart, activity: String = "writing") = reply(id, *parts, status = "running", activity = activity)
    private fun newChat(id: Long, at: String = AT) = ChatMessage(id, "new", "companion", "done", null, null, null, at, null, emptyList())
    /** Questions with odd ids and answers with even ones, each of one line. */
    private fun talk(ids: LongRange, at: String = AT) = ids.map { if (it % 2 == 1L) yours(it, "question $it", at) else reply(it, text("answer $it"), at = at) }
    private fun lines(count: Int) = text((1..count).joinToString("\n\n") { "line $it" })

    // ------------------------------------------------------------------ the screen

    private var shown by mutableStateOf(true)
    private fun open(fontScale: Float = 1f, size: DpSize = DpSize(390.dp, 844.dp)) {
        rule.setContent {
            DeviceConfigurationOverride(DeviceConfigurationOverride.ForcedSize(size) then DeviceConfigurationOverride.FontScale(fontScale)) {
                NousThemed(Themes.day) { if (shown) ChatScreen(graph, chat, place, openCard = { opened += it }, openCards = {}, openSettings = {}) }
            }
        }
        rule.waitForIdle()
    }

    private val list get() = rule.onNode(hasScrollToIndexAction())
    private fun top(words: String): Dp = rule.onNodeWithText(words).getUnclippedBoundsInRoot().top
    private fun count(words: String) = rule.onAllNodesWithText(words).fetchSemanticsNodes().size
    private fun atTheEnd() = assertFalse("the end is out of view", place.list.canScrollForward)
    /** The last line of a reply made of [lines] is in view. */
    private fun showsLine(count: Int) { rule.onNodeWithText("line $count", substring = true, useUnmergedTree = true).assertIsDisplayed(); atTheEnd() }

    /** Drags by [distance] and lifts the finger after a pause, so nothing goes on moving. */
    private fun drag(distance: Dp, lift: Boolean = true) {
        list.performTouchInput {
            down(center)
            repeat(10) { moveBy(Offset(0f, distance.toPx() / 10)) }
            if (lift) { advanceEventTime(1_000); move(); up() }
        }
        rule.waitForIdle()
    }

    /** Runs [change] and checks that the row with [words] stays exactly where it was. */
    private fun staysPut(words: String, change: () -> Unit) {
        val before = top(words)
        change()
        rule.waitForIdle()
        assertEquals("\"$words\" has moved", before, top(words))
    }

    // ------------------------------------------------------------------ who said what

    @Test fun a_reply_outside_a_card_draws_its_markdown() {
        hold(listOf(yours(1, "What is open?"), reply(2, text("**Airport** transfer\n\n- one\n- two"))))
        open()
        rule.onNodeWithText("Airport transfer").assertIsDisplayed()
        rule.onNodeWithText("one", substring = true).assertIsDisplayed()
        rule.onAllNodesWithText("**", substring = true).assertCountEquals(0)
    }

    @Test fun a_tapped_answer_is_led_to_also_when_the_first_messages_make_the_chat_narrower() {
        var wide by mutableStateOf(380.dp)
        graph.answer = 8
        rule.setContent { Box(Modifier.width(wide)) { NousThemed(Themes.day) { ChatScreen(graph, chat, place, {}, {}, {}) } } }
        rule.waitForIdle()
        rule.runOnIdle { wide = 360.dp; set("messages", talk(1L..7L) + reply(8, lines(48)) + yours(9, "question 9")); set("state", ChatState.LIVE); changes.intValue++ }   // the numbers in the rail come with them
        rule.waitForIdle()
        assertEquals("the answer is at the top", 7, place.list.firstVisibleItemIndex)
    }

    // ------------------------------------------------------------------ what could be said next

    private val next = listOf("Set a **monitor** for every new update of the garden plan", "Show it as a table")

    @Test fun next_steps_stand_whole_under_the_newest_reply_also_with_large_letters() {
        hold(listOf(yours(1, "q"), reply(2, text("a")).copy(next = next), yours(3, "q"), reply(4, text("b")).copy(next = next)))
        open(fontScale = 2f)
        val (first, second) = next.map { rule.onNodeWithText(it).assertIsDisplayed().getUnclippedBoundsInRoot() }   // once each, and as they are
        assertTrue("one below the other", second.top >= first.bottom)
        for (one in listOf(first, second)) assertTrue("inside the screen", one.left >= 0.dp && one.right <= 390.dp)
    }

    @Test fun a_next_step_whose_reply_broke_off_is_not_sent_again_as_a_message() {
        val lost = reply(4, status = "failed")
        hold(listOf(yours(3, "Show it as a table"), lost)); open()
        assertEquals(1, count("Send again"))
        hold(listOf(yours(3, "Show it as a table").copy(clientId = "next:2"), lost))
        assertEquals(0, count("Send again"))
    }

    @Test fun a_message_of_a_page_names_it_leads_to_it_and_is_never_sent_again_as_the_owners_own() {
        val words = "Why are the seeds late?"; val lost = reply(4, status = "failed")
        fun of(clientId: String, page: ChatPart.Page?) = yours(3, words).copy(clientId = clientId, parts = listOf(ChatPart.Text(words, emptyList(), page = page)))
        hold(listOf(of("c-3", null), lost)); open(); assertEquals(1, count("Send again"))
        hold(listOf(of("next:page:c-3", null), lost)); assertEquals("a server that names no page", 0, count("Send again"))
        hold(listOf(of("card:page:garden", null), lost)); assertEquals("Use a card instead", 0, count("Send again"))
        hold(listOf(of("c-3", ChatPart.Page("garden", "Garden this week")), lost)); assertEquals("one that keeps the id", 0, count("Send again"))
        rule.onNodeWithText("From the page “Garden this week”").assertIsDisplayed().assertHasNoClickAction()
        rule.runOnIdle { graph.store.apply(null, buildJsonObject { putJsonObject("createSurface") { put("surfaceId", "garden"); put("catalogId", "c"); putJsonObject("dataModel") {}; putJsonArray("components") { addJsonObject { put("id", "root"); put("component", "PageFrame"); put("version", 1) } } } }) }
        rule.waitForIdle(); rule.onNodeWithText("From the page “Garden this week”").performClick(); rule.waitForIdle()
        assertEquals("garden", graph.page)
    }

    @Test fun a_next_step_counts_half_a_second_after_it_came_and_one_that_is_gone_goes_into_the_field() {
        hold(listOf(yours(1, "q"), reply(2, text("a")).copy(next = next)))
        rule.runOnIdle { held.draft = "First this." }
        open()
        rule.onNodeWithText(next[1]).performClick()
        assertEquals("too soon", emptyList<String>(), sent)
        ShadowSystemClock.advanceBy(java.time.Duration.ofMillis(600))
        posted = Http.Response(409, """{"error":{"code":"STEP_GONE","message":"The chat has moved on."}}""", emptyMap())
        rule.onNodeWithText(next[1]).performClick()
        rule.waitUntil(5_000) { count("The chat has moved on.") == 1 }
        assertEquals(1, sent.size)
        assertEquals("the buttons are gone", 0, count(next[0]))
        rule.onNodeWithText("First this.\n${next[1]}").assertIsFocused()
    }

    @Test fun your_own_text_keeps_its_stars() {
        hold(listOf(yours(1, "**Do** it\n- now")))
        open()
        rule.onNodeWithText("**Do** it\n- now").assertIsDisplayed()
    }

    @Test fun the_parts_of_a_reply_keep_their_order() {
        hold(listOf(yours(1, "q"), reply(2, text("before"), app(), text("after"))))
        open()
        assertTrue(top("before") < top("Lisbon trip budget"))
        assertTrue(top("Lisbon trip budget") < top("after"))
    }

    @Test fun an_unknown_role_is_a_plain_message_and_an_unknown_part_one_line() {
        hold(listOf(reply(2, text("From a **task**"), ChatPart.Unknown("video"), role = "result")))
        open()
        rule.onNodeWithText("From a task").assertIsDisplayed()
        rule.onNodeWithText("This needs a newer app.").assertIsDisplayed()
    }

    @Test fun each_day_of_the_phone_begins_with_its_heading() {
        val zone = TimeZone.getDefault()
        try {
            TimeZone.setDefault(TimeZone.getTimeZone("America/New_York"))   // the day begins at 05:00 UTC
            hold(talk(1L..2L, "$YEAR-12-22T04:59:00+00:00") + talk(3L..4L, "$YEAR-12-22T05:01:00+00:00"))
            open()
            val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)
            rule.onNodeWithText("21 December").assert(isHeading)
            rule.onNodeWithText("22 December").assert(isHeading)
            assertTrue(top("21 December") < top("question 1"))
            assertTrue(top("answer 2") < top("22 December"))
            assertTrue(top("22 December") < top("question 3"))
        } finally {
            TimeZone.setDefault(zone)
        }
    }

    @Test fun a_message_tapped_on_a_new_day_stands_under_that_day() {
        hold(talk(1L..2L, "2020-01-01T10:00:00+00:00"))
        open()
        rule.runOnIdle { held.draft = "typed today"; held.send() }
        val today = java.time.format.DateTimeFormatter.ofPattern("d MMMM", java.util.Locale.US).format(java.time.LocalDate.now())
        assertTrue(top("1 January 2020") < top("question 1"))
        assertTrue(top("answer 2") < top(today))
        assertTrue(top(today) < top("typed today"))
    }

    // ------------------------------------------------------------------ what Nous is doing

    private val allWords = listOf(
        "Waits its turn", "Nous is thinking", "Nous is working on it", "Nous is writing", "Stopped", "Nous could not finish this reply",
        "This reply was cut off", "Send again", "Nous finishes this reply. You see it when chat is on again.",
    )
    private fun says(vararg words: String) = assertEquals(words.toList(), allWords.filter { count(it) > 0 })

    @Test fun each_status_has_its_words() {
        open()
        fun of(status: String, activity: String?, vararg parts: ChatPart) = hold(listOf(yours(1, "q"), reply(2, *parts, status = status, activity = activity)))
        val some = text("some text")
        of("running", "waiting"); says("Nous is thinking")
        of("running", "thinking"); says("Nous is thinking")
        of("running", "tool"); says("Nous is working on it")
        of("running", "something new", some); says("Nous is working on it")
        of("running", null); says("Nous is working on it")
        of("running", "writing", text(" ")); says("Nous is writing")
        of("running", "writing", some); says("Nous is writing")
        of("stopped", null, some); says("Stopped")
        of("failed", null, some); says("Nous could not finish this reply")
        of("interrupted", null, some); says("This reply was cut off")
        of("failed", null); says("Nous could not finish this reply", "Send again")
        of("interrupted", null); says("This reply was cut off", "Send again")
        of("done", null, some); says()
        of("a new status", null, some); says()
    }

    @Test fun a_reply_that_waits_is_named_under_its_question() {
        hold(listOf(yours(1, "first"), growing(2, text("so far")), yours(3, "second"), growing(4, activity = "waiting")))
        open()
        says("Waits its turn", "Nous is writing")
        rule.onNode(hasContentDescription("You: second")).assert(hasText("Waits its turn"))
        hold(listOf(yours(1, "first"), reply(2, text("so far")), yours(3, "second"), growing(4, activity = "waiting")))
        says("Nous is thinking")
    }

    @Test fun what_is_said_about_a_question_with_a_file_stands_below_the_file() {
        val file = ChatFile(ChatFile.Kind.FILE, "00000000-0000-4000-8000-000000000001", "seeds.pdf", "application/pdf", 10, null, null, null)
        hold(listOf(yours(1, "first"), growing(2, text("so far")), yours(3, "second").let { it.copy(parts = it.parts + ChatPart.File(file)) }, growing(4, activity = "waiting")))
        open()
        assertTrue(rule.onNodeWithText("Waits its turn").getUnclippedBoundsInRoot().top >= rule.onNodeWithText("seeds.pdf", substring = true).getUnclippedBoundsInRoot().bottom)
    }

    @Test fun send_again_sends_the_same_words() {
        hold(listOf(yours(1, "What did the tram cost?"), reply(2, status = "failed")))
        open()
        rule.onNodeWithText("Send again").assertIsEnabled().performClick()
        assertEquals("What did the tram cost?", held.entries.single().text)
        hold(held.messages, ChatState.NOT_CONNECTED)
        rule.onNodeWithText("Send again").assertIsNotEnabled()
    }

    /** How many times of more than 40 seconds are there. */
    private fun times() = (41..59).sumOf { count("$it sec") }

    @Test fun only_work_that_goes_on_shows_the_time_since_the_question() {
        val asked = Instant.ofEpochMilli(System.currentTimeMillis() - 41_000).toString()
        open()
        hold(listOf(reply(2, status = "running", activity = "tool", at = asked)))
        assertEquals(1, times())
        rule.onAllNodesWithText("Details").assertCountEquals(0)
        hold(listOf(reply(2, text("some text"), status = "running", activity = "writing", at = asked)))
        assertEquals(1, times())
        hold(listOf(reply(2, status = "stopped", at = asked)))
        assertEquals(0, times())
    }

    @Test fun a_running_reply_under_chat_off_says_it_will_be_finished() {
        val asked = Instant.ofEpochMilli(System.currentTimeMillis() - 45_000).toString()
        val talk = listOf(yours(1, "q"), reply(2, text("so far"), status = "running", activity = "tool", at = asked))
        open()
        for (state in listOf(ChatState.OFF, ChatState.NOT_ALLOWED)) {
            hold(talk, state)
            rule.onNodeWithText("so far").assertIsDisplayed()
            says("Nous finishes this reply. You see it when chat is on again.")
            assertEquals(0, times())
        }
        hold(talk, ChatState.NOT_CONNECTED)
        says("Nous is working on it")
    }

    private fun steps(vararg items: Step) = Steps(20.0, items.toList(), SystemClock.elapsedRealtime())
    private val searching = Step("search", "Searching the web", null, "running", 11.0, 1)

    @Test fun what_the_owner_attached_stands_at_the_right_also_without_words() {
        fun file(kind: ChatFile.Kind, name: String, type: String, side: Int? = null) = ChatPart.File(ChatFile(kind, "00000000-0000-4000-8000-00000000000${kind.ordinal}", name, type, 9, side, side, null))
        val picture = file(ChatFile.Kind.IMAGE, "kiln.png", "image/png", 200); val paper = file(ChatFile.Kind.FILE, "plan.pdf", "application/pdf")
        open()
        File(graph.appContext.cacheDir, "chat-files").run { deleteRecursively(); mkdirs(); File(this, picture.file.id).outputStream().use { Bitmap.createBitmap(200, 200, Bitmap.Config.ARGB_8888).compress(Bitmap.CompressFormat.PNG, 100, it) } }
        hold(listOf(yours(1, "").copy(parts = listOf(picture, paper)), reply(2, text("Thank you."))))
        val at = rule.onNodeWithContentDescription("You: Picture: kiln.png").getUnclippedBoundsInRoot()
        assertEquals("at the right edge", 374f, at.right.value, 1f); assertEquals(200f, (at.right - at.left).value, 1f)
        rule.onNodeWithText("plan.pdf").assertExists()
        rule.onNodeWithText("This needs a newer app.").assertDoesNotExist()
        hold(listOf(yours(1, "").copy(parts = listOf(text("Is it hot?"), picture)), reply(2, status = "failed")))
        assertTrue(rule.onNodeWithText("Is it hot?").getUnclippedBoundsInRoot().bottom <= rule.onNodeWithContentDescription("You: Picture: kiln.png").getUnclippedBoundsInRoot().top)
        says("Nous could not finish this reply")   // no "Send again": the picture would be missing
    }

    /** Top and height of every sign on the screen, looked for at the left edge of a reply, below the bar. */
    private fun signs(): List<Pair<Int, Int>> {
        val shot = rule.onRoot().captureToImage().asAndroidBitmap(); val plate = Themes.day.sign.toArgb()
        val runs = mutableListOf<Pair<Int, Int>>(); var from = -1
        for (y in 100 until shot.height) if (shot.getPixel(LEFT, y) == plate) { if (from < 0) from = y } else if (from >= 0) { runs += from to y - from; from = -1 }
        return runs.filter { it.second > 12 }   // the corners are round, a letter is smaller
    }

    @Test fun the_newest_reply_ends_with_the_still_sign_until_the_owner_writes_again() {
        open()
        val old = listOf(yours(1, "q"), reply(2, text("some text")))
        hold(old)
        val alone = signs().single()
        assertTrue("$alone", alone.second in 18..24)
        assertTrue("below the words", alone.first > rule.onNodeWithText("some text").getUnclippedBoundsInRoot().bottom.value)
        for (end in listOf("stopped", "failed", "interrupted")) { hold(listOf(yours(1, "q"), reply(2, text("some text"), status = end))); assertEquals(end, 1, signs().size) }
        hold(listOf(yours(1, "q"), reply(2, status = "failed"))); assertEquals("without a word", 1, signs().size)
        hold(old + newChat(3)); assertEquals("a New chat is no message", 1, signs().size)
        hold(old + yours(3, "and?")); assertEquals(0, signs().size)
        hold(old + yours(3, "and?") + reply(4, text("more"))); assertEquals("only the newest", 1, signs().size)
        val steps = steps(Step("search", "Searched the web", null, "done", 11.0, 1))
        hold(listOf(yours(1, "q"), reply(2, text("some text")).copy(steps = steps))); assertEquals("in the same place with steps", alone, signs().single())
        hold(listOf(yours(1, "q"), reply(2, text("some text")).copy(steps = steps), yours(3, "and?"), reply(4, text("more")))); assertEquals("older steps keep theirs", 2, signs().size)
    }

    @Test fun a_reply_is_read_aloud_by_a_press_and_the_same_button_stops_it() {
        open()
        fun read() = rule.onAllNodesWithContentDescription("Read aloud")
        fun stop() = rule.onAllNodesWithContentDescription("Stop reading")
        hold(listOf(yours(1, "q"), growing(2, text("some")))); read().assertCountEquals(0)
        hold(listOf(yours(1, "q"), reply(2, text("```python\nprint(3)\n```"), app()))); read().assertCountEquals(0)
        hold(listOf(yours(1, "q"), reply(2, text("some **words**"), status = "stopped"), yours(3, "and?"), reply(4, text("more"))))
        read().assertCountEquals(2); stop().assertCountEquals(0); assertNull("nothing begins by itself", graph.sounds.reading)
        read()[0].assertHeightIsAtLeast(48.dp).performClick(); assertEquals(2L, graph.sounds.reading)
        stop().assertCountEquals(1); read()[0].performClick(); assertEquals("another one", 4L, graph.sounds.reading)
        stop()[0].performClick(); assertNull(graph.sounds.reading); read().assertCountEquals(2)
        read()[1].performClick(); rule.onNodeWithText("New chat").performClick(); assertNull("a New chat ends it, before the server knows", graph.sounds.reading)
        read()[1].performClick(); rule.activityRule.scenario.moveToState(androidx.lifecycle.Lifecycle.State.CREATED); assertNull("at once with the lock", graph.sounds.reading)
        rule.activityRule.scenario.moveToState(androidx.lifecycle.Lifecycle.State.RESUMED); rule.waitForIdle(); assertNull(graph.sounds.reading)
        read()[1].performClick(); rule.runOnIdle { org.robolectric.Shadows.shadowOf(org.robolectric.shadows.ShadowTextToSpeech.getLastTextToSpeechInstance()).onInitListener.onInit(android.speech.tts.TextToSpeech.ERROR) }
        rule.onNodeWithText("This device has no English voice installed.").assertExists(); read().assertCountEquals(2)
    }

    @Test fun every_ended_reply_with_words_is_copied_from_its_last_line() {
        open()
        fun copy() = rule.onAllNodesWithContentDescription("Copy this reply")
        fun taken() = rule.activity.getSystemService(ClipboardManager::class.java).primaryClip?.getItemAt(0)?.text?.toString()
        hold(listOf(yours(1, "q"), growing(2, text("some")))); copy().assertCountEquals(0)
        hold(listOf(yours(1, "q"), reply(2, app()))); copy().assertCountEquals(0)
        hold(listOf(yours(1, "q"), reply(2, status = "failed"))); copy().assertCountEquals(0)
        val steps = steps(Step("search", "Searched the web", null, "done", 11.0, 1))
        for ((i, one) in listOf(
            reply(2, text("some **words**")), reply(2, text("some **words**"), status = "stopped"), reply(2, text("some **words**"), app(), status = "stopped"), reply(2, text("some **words**")).copy(steps = steps),
        ).withIndex()) {
            hold(listOf(yours(1, "q"), one, yours(3, "and?"), reply(4, text("more $i"))))
            copy().assertCountEquals(2); copy()[0].assertHeightIsAtLeast(48.dp).performClick(); assertEquals("some words", taken())
            copy()[1].performClick(); assertEquals("more $i", taken())
        }
        // Beside the words for the end, and before "Details".
        assertTrue(copy()[0].getUnclippedBoundsInRoot().right <= rule.onNodeWithText("Details").getUnclippedBoundsInRoot().left)
    }

    @Test fun the_moving_sign_turns_into_the_still_one() {
        open()
        hold(listOf(yours(1, "q"), growing(2, text("some text"))))
        assertTrue("${signs()}", signs().single().second in 32..40)
        rule.mainClock.autoAdvance = false
        rule.runOnUiThread { set("messages", listOf(yours(1, "q"), reply(2, text("some text")))); changes.intValue++ }
        var last = 40; val heights = mutableListOf<Int>()
        repeat(20) { rule.mainClock.advanceTimeByFrame(); heights += signs().single().second }
        for (h in heights) { assertTrue("$heights", h <= last); last = h }
        assertTrue("$heights", heights.any { it in 25..31 } && last in 18..24)
    }

    @Test fun steps_stand_in_place_of_the_words_for_what_nous_is_doing() {
        val asked = Instant.ofEpochMilli(System.currentTimeMillis() - 41_000).toString()
        val running = reply(2, text("so far"), status = "running", activity = "tool", at = asked).copy(steps = steps(searching))
        open()
        hold(listOf(yours(1, "q"), running))
        says()
        assertEquals("the server's time", 0, times())
        assertTrue(top("so far") < top("Searching the web"))
        rule.onNodeWithText("Details").assertExists()

        hold(listOf(yours(1, "q"), running.copy(steps = null)))
        says("Nous is working on it")

        hold(listOf(yours(1, "q"), running), ChatState.OFF)
        says("Nous finishes this reply. You see it when chat is on again.")
        assertEquals(0, count("Searching the web") + count("Details"))

        hold(listOf(yours(1, "q"), running.copy(status = "stopped", steps = steps(searching.copy(state = "stopped")))))
        says("Stopped")
        assertEquals(1, count("1 step, 20 sec."))
    }

    @Test fun old_reply_grows_above_the_new_chat_line() {
        fun talk(old: ChatMessage) = listOf(yours(1, "q"), old, newChat(3, "2026-12-22T14:05:00+00:00"), yours(4, "next"))
        hold(talk(growing(2, text("It grows"))))
        open()
        val line = "New chat, 14:05"
        rule.onNodeWithText(line).assert(hasText("Nous is still finishing its last answer."))
        assertTrue(top("It grows") < top(line))
        hold(talk(growing(2, text("It grows and grows"))))
        assertTrue(top("It grows and grows") < top(line))
        hold(talk(reply(2, text("It has grown"))))
        assertTrue(top("It has grown") < top(line))
        rule.onAllNodesWithText("Nous is still finishing its last answer.").assertCountEquals(0)
        hold(talk(growing(2, text("It grows"))) + reply(5, text("done")) + newChat(6, "2026-12-22T14:06:00+00:00"))
        rule.onNodeWithText(line).assert(hasText("Nous is still finishing its last answer."))
        assertEquals("not under a later line: the answer above that one is done", 1, count("Nous is still finishing its last answer."))
    }

    @Test fun new_chat_needs_a_connection_and_goes_with_the_field_when_the_chat_is_closed() {
        open()
        hold(talk(1L..2L))
        rule.onNodeWithText("Live").assertIsDisplayed()
        rule.onNodeWithText("New chat").assertIsEnabled()
        for ((state, words) in listOf(ChatState.NOT_CONNECTED to "Offline", ChatState.LOADING to "Connecting")) {
            hold(talk(1L..2L), state)
            rule.onNodeWithText(words).assertIsDisplayed()
            rule.onNodeWithText("New chat").assertIsNotEnabled()
            rule.onAllNodes(hasSetTextAction()).assertCountEquals(1)
        }
        for (state in listOf(ChatState.OFF, ChatState.NOT_ALLOWED, ChatState.NOT_PAIRED, ChatState.SIGN_IN, ChatState.NO_CHAT)) {
            hold(talk(1L..2L), state)
            assertEquals("New chat, $state", 0, count("New chat"))
            assertEquals("the field, $state", 0, rule.onAllNodes(hasSetTextAction()).fetchSemanticsNodes().size)
            rule.onNodeWithText("answer 2").assertIsDisplayed()
        }
    }

    @Test fun new_chat_is_paused_where_one_has_just_begun() {
        open()
        hold(emptyList())
        rule.onNodeWithText("New chat").assertIsNotEnabled()
        hold(talk(1L..2L) + newChat(3))
        rule.onNodeWithText("New chat").assertIsNotEnabled()
        hold(talk(1L..2L) + newChat(3) + yours(4, "next"))
        rule.onNodeWithText("New chat").assertIsEnabled().performClick()
        assertEquals(listOf(null), held.entries.map { it.text })
        rule.onNodeWithText("New chat").assertIsNotEnabled()

        val refused = File(graph.appContext.cacheDir, "refused.json")
        refused.writeText("""{"draft":"","entries":[{"client_id":"c","text":null,"at":0,"refusal":"No."}]}""")
        held = Chat(silent, refused, graph.mainScope, hasDeviceToken = { true })
        hold(talk(1L..2L))
        rule.onNodeWithText("New chat").assertIsEnabled()
    }

    // ------------------------------------------------------------------ what is drawn again

    /** Counts how often it is asked for what it holds. */
    private class Counted<T>(private val all: List<T>) : List<T> by all {
        var reads = 0
        override val size: Int get() { reads++; return all.size }
        override fun get(index: Int): T { reads++; return all[index] }
        override fun iterator(): Iterator<T> { reads++; return all.iterator() }
        override fun equals(other: Any?) = all == other
        override fun hashCode() = all.hashCode()
    }

    /** As the server sends it. */
    private fun page(messages: List<ChatMessage>) = buildJsonObject {
        put("rev", "r"); put("reset", false); put("more", false)
        putJsonArray("messages") {
            for (m in messages) addJsonObject {
                put("id", m.id); put("role", m.role); put("origin", m.origin); put("status", m.status); put("reply_to", m.replyTo)
                put("client_id", m.clientId); put("session", m.session); put("at", m.at)
                if (m.activity != null) putJsonObject("activity") { put("state", m.activity) }
                putJsonArray("parts") {
                    for (p in m.parts) addJsonObject {
                        if (p is ChatPart.Text) { put("type", "text"); put("text", p.text) }
                        if (p is ChatPart.Surface) { put("type", "surface"); put("surface_id", p.surfaceId); put("title", p.title); put("kind", p.kind); put("state", p.state) }
                    }
                }
            }
        }
    }.toString()

    @Test fun growing_text_draws_only_its_row_again() {
        // The real chat reads pages, and every page brings all messages again.
        val pages = Channel<String>(Channel.UNLIMITED)
        val server = object : Http by silent { override suspend fun get(path: String) = Http.Response(200, pages.receive(), emptyMap()) }
        held = Chat(server, File(graph.appContext.cacheDir, "pages.json"), graph.mainScope, Dispatchers.Unconfined, hasDeviceToken = { true })
        held.onChange { changes.intValue++ }
        fun words(more: String) {
            pages.trySend(page(talk(1L..61L) + reply(62, text("an older answer")) + yours(63, "next") + growing(64, text("its first part"), app(), text(more))))
            rule.waitUntil { (held.messages.lastOrNull()?.parts?.last() as? ChatPart.Text)?.text == more }
        }
        rule.runOnIdle { held.onScreen(true) }
        words("It")
        // The chat and the making of the rows read what every reply holds. The far one is never drawn: what the others are read more often is their drawing.
        fun part(id: Long) = held.messages.first { it.id == id }.parts[0] as ChatPart.Text
        val farBlocks = Counted(part(2).blocks); val first = Counted(part(64).blocks)
        val far = Counted<ChatPart>(listOf(part(2).copy(blocks = farBlocks))); val near = Counted<ChatPart>(listOf(part(62)))
        hold(held.messages.map {
            when (it.id) { 2L -> it.copy(parts = far); 62L -> it.copy(parts = near); 64L -> it.copy(parts = listOf(part(64).copy(blocks = first)) + it.parts.drop(1)); else -> it }
        })
        fun drawn() = near.reads - far.reads to first.reads - farBlocks.reads
        open()
        for (shown in listOf("It", "an older answer")) rule.onNodeWithText(shown).assertIsDisplayed()
        val once = drawn()
        assertTrue("nothing was counted: $once", once.first > 0 && once.second > 0)
        for (more in listOf("It grows", "It grows and grows")) { words(more); rule.onNodeWithText(more).assertIsDisplayed() }
        rule.runOnIdle { held.draft = "typed" }
        rule.waitForIdle()
        assertEquals("a finished reply, and the finished part of the growing one", once, drawn())
        assertTrue("the chat has not kept what it held", held.messages.first { it.id == 62L }.parts === near && part(64).blocks === first)
    }

    // ------------------------------------------------------------------ the end of the list

    @Test fun the_list_opens_at_its_end() {
        open()
        hold(talk(1L..60L), hasOlder = true)
        rule.onNodeWithText("answer 60").assertIsDisplayed()
        atTheEnd()
        assertTrue("nobody has scrolled to the older messages", asked.none { "before=" in it })
    }

    @Test fun a_screen_that_is_built_anew_starts_at_the_end_too() {
        hold(talk(1L..60L), hasOlder = true)
        open()
        rule.onNodeWithText("answer 60").assertIsDisplayed()
        atTheEnd()
        assertTrue("it has not passed the older messages", asked.none { "before=" in it })
    }

    @Test fun following_does_not_glide() {
        val talk = talk(1L..30L) + yours(31, "a long one")
        hold(talk + growing(32, lines(3)))
        open()
        rule.mainClock.autoAdvance = false
        hold(talk + growing(32, lines(30)))
        repeat(3) { rule.mainClock.advanceTimeByFrame(); rule.waitForIdle() }
        showsLine(30)
    }

    @Test fun a_short_conversation_starts_at_the_top() {
        hold(talk(1L..2L))
        open()
        assertTrue(top("answer 2") < 300.dp)
    }

    @Test fun a_reply_taller_than_the_screen_still_ends_at_its_last_line() {
        hold(talk(1L..20L) + yours(21, "a long one") + growing(22, lines(2)))
        open()
        for (count in listOf(30, 60, 61, 90)) {
            hold(talk(1L..20L) + yours(21, "a long one") + growing(22, lines(count)))
            showsLine(count)
        }
        hold(talk(1L..20L) + yours(21, "a long one") + reply(22, lines(90)))
        atTheEnd()
    }

    @Test fun the_end_stays_in_view_when_the_room_gets_smaller() {
        var height by mutableStateOf(844.dp)
        hold(talk(1L..40L))
        rule.setContent {
            DeviceConfigurationOverride(DeviceConfigurationOverride.ForcedSize(DpSize(390.dp, height))) {
                NousThemed(Themes.day) { ChatScreen(graph, chat, place, openCard = {}, openCards = {}, openSettings = {}) }
            }
        }
        rule.runOnIdle { height = 500.dp }
        rule.onNodeWithText("answer 40").assertIsDisplayed()
        atTheEnd()
    }

    @Test fun a_notice_taller_than_its_room_is_shown_to_its_end() {
        open(fontScale = 2f, size = DpSize(390.dp, 240.dp))
        hold(talk(1L..4L), ChatState.NOT_CONNECTED)
        place.list.layoutInfo.run { assertTrue("the notice fits", visibleItemsInfo.last().size > viewportSize.height) }
        atTheEnd()
    }

    @Test fun growth_during_a_drag_does_not_scroll() {
        val talk = talk(1L..30L) + yours(31, "a long one")
        hold(talk + growing(32, lines(3)))
        open()
        drag(200.dp, lift = false)
        staysPut("answer 28") { hold(talk + growing(32, lines(30))) }
        list.performTouchInput { advanceEventTime(1_000); move(); up() }
        staysPut("answer 28") { hold(talk + growing(32, lines(60))) }
    }

    private val plot = ChatPart.Chart(ChatChart.Plot("Workshop energy", false, "kWh", List(40) { "reading $it" }, listOf(ChatChart.Series("Meter", List(40) { it + 100.0 }))))

    private fun opensWhereOneReads(show: String, hide: String, reply: ChatMessage) {
        hold(talk(1L..19L) + reply)
        open()
        atTheEnd()
        val before = top(show)
        rule.onNodeWithText(show).performClick()
        rule.waitForIdle()
        assertEquals(before.value, top(hide).value, 1f)
        assertTrue("it goes on below", place.list.canScrollForward && !place.following)
        rule.onNodeWithText(hide).performClick()
        rule.waitForIdle()
        assertTrue("the end is in view again, and followed", place.following)
        atTheEnd()
    }

    @Test fun the_numbers_of_the_last_chart_open_where_one_reads() = opensWhereOneReads("Show numbers", "Hide numbers", reply(20, plot))

    @Test fun a_finger_that_rests_at_the_end_does_not_stop_the_following() {
        val talk = talk(1L..30L) + yours(31, "a long one")
        hold(talk + growing(32, lines(3)))
        open()
        drag(200.dp)
        drag((-600).dp, lift = false)
        hold(talk + growing(32, lines(6)))
        assertTrue("nothing moves under the finger", place.list.canScrollForward)
        list.performTouchInput { advanceEventTime(1_000); move(); up() }
        rule.waitForIdle()
        showsLine(6)
        hold(talk + growing(32, lines(40)))
        showsLine(40)
    }

    @Test fun a_reader_who_has_scrolled_up_stays_while_the_reply_grows() {
        val talk = talk(1L..30L) + yours(31, "a long one")
        hold(talk + growing(32, lines(3)))
        open()
        drag(300.dp)
        staysPut("answer 24") { for (count in listOf(4, 30, 60)) hold(talk + growing(32, lines(count))) }
        staysPut("answer 24") { hold(talk + reply(32, lines(60)) + talk(33L..40L)) }
    }

    @Test fun a_reader_inside_the_growing_reply_stays() {
        hold(listOf(yours(1, "a long one"), growing(2, text("first words\n\n" + "more words ".repeat(400)), app(title = "in the middle"), lines(5))))
        open()
        drag(400.dp)
        assertTrue("the reply has begun above the screen", place.list.firstVisibleItemIndex == 1 && place.list.firstVisibleItemScrollOffset > 0)
        staysPut("in the middle") { hold(listOf(yours(1, "a long one"), growing(2, text("first words\n\n" + "more words ".repeat(400)), app(title = "in the middle"), lines(60)))) }
    }

    @Test fun back_at_the_end_the_list_follows_again() {
        val talk = talk(1L..30L) + yours(31, "a long one")
        hold(talk + growing(32, lines(3)))
        open()
        drag(300.dp)
        hold(talk + growing(32, lines(6)))
        repeat(3) { list.performTouchInput { swipeUp() }; rule.waitForIdle() }
        showsLine(6)
        hold(talk + growing(32, lines(60)))
        showsLine(60)
    }

    @Test fun sending_brings_the_reader_to_the_end() {
        hold(talk(1L..40L))
        open()
        drag(500.dp)
        assertTrue(place.list.canScrollForward)
        rule.runOnIdle { held.draft = "one more thing"; held.send() }
        rule.onNodeWithText("one more thing").assertIsDisplayed()
        atTheEnd()
        drag(500.dp)
        staysPut("answer 30") { rule.runOnIdle { held.draft = "typing moves nothing" } }
    }

    @Test fun an_app_in_a_message_above_that_grows_does_not_move_the_reader() {
        fun talk(title: String) = talk(1L..20L) + yours(21, "q") + reply(22, app(title = title)) + talk(23L..60L)
        hold(talk("An app"))
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(24) }
        staysPut("answer 30") { hold(talk("An app that grows ".repeat(60))) }
        rule.runOnIdle { place.following = true }
        rule.waitForIdle()
        atTheEnd()
    }

    // ------------------------------------------------------------------ older messages

    @Test fun scrolled_up_reader_does_not_move_when_an_older_page_of_the_same_day_arrives() {
        hold(talk(51L..100L), hasOlder = true)
        open()
        repeat(12) { list.performTouchInput { swipeDown() }; rule.waitForIdle() }
        assertFalse("not at the top", place.list.canScrollBackward)
        rule.onAllNodesWithText("22 December").assertCountEquals(0)
        staysPut("question 51") { hold(talk(1L..100L)) }
        assertTrue(place.list.canScrollBackward)
    }

    @Test fun scrolled_up_reader_does_not_move_when_an_older_page_of_another_day_arrives() {
        hold(talk(51L..100L), hasOlder = true)
        open()
        repeat(12) { list.performTouchInput { swipeDown() }; rule.waitForIdle() }
        staysPut("question 51") { hold(talk(1L..50L, "2026-12-21T10:00:00+00:00") + talk(51L..100L)) }
        assertTrue(top("22 December") < top("question 51"))
    }

    @Test fun older_messages_are_asked_for_near_the_top() {
        hold(talk(51L..100L), hasOlder = true)
        open()
        fun olderPages() = asked.count { it.endsWith("?before=51&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1") }
        assertEquals(0, olderPages())
        repeat(12) { list.performTouchInput { swipeDown() }; rule.waitForIdle() }
        assertEquals("one at a time", 1, olderPages())
        rule.onNodeWithText("Loading earlier").assertIsDisplayed()
        hold(talk(51L..100L), hasOlder = true, loadingOlder = false)   // the page was lost
        assertEquals("not asked for again by itself", 1, olderPages())
        rule.onAllNodesWithText("Loading earlier").assertCountEquals(0)
        list.performTouchInput { swipeDown() }
        rule.waitForIdle()
        assertEquals("the next scroll asks again", 2, olderPages())
    }

    // ------------------------------------------------------------------ a card that has moved

    @Test fun a_tap_on_the_old_place_goes_to_the_newest() {
        hold(listOf(yours(1, "q"), reply(2, text("the old place"), app())) + talk(3L..60L) + yours(61, "again") + reply(62, text("the new place"), app()) + talk(63L..90L))
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(0) }
        rule.onNodeWithText(MOVED).performClick()
        rule.waitForIdle()
        rule.onNodeWithText("the new place").assertIsDisplayed()
        staysPut("the new place") { hold(held.messages + talk(91L..100L)) }
    }

    /** A card that is live here, with ten lines of its own. */
    private fun receiveCard(root: String = """"component":"Column","children":["a","b","c","d","e"]""") = graph.store.apply(null, kotlinx.serialization.json.Json.parseToJsonElement(
        """{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{},"components":[{"id":"root",$root},
        ${"abcde".toList().joinToString { """{"id":"$it","component":"Text","text":"row $it\n\nsecond $it"}""" }}]}}""") as kotlinx.serialization.json.JsonObject)

    private fun card(state: String = "open") = ChatPart.Surface("s", "Three rooms", "report", state, null)

    @Test fun a_move_leaves_the_text_below_in_place() {
        receiveCard()
        val before = talk(1L..20L) + yours(21, "q") + reply(22, card()) + talk(23L..40L)
        hold(before)
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(21) }
        staysPut("question 23") { hold(before + reply(42, card())) }
        rule.onNodeWithText(MOVED).assertIsDisplayed()
        val tall = top("question 23") - top(MOVED)
        rule.runOnIdle { place.list.requestScrollToItem(0) }
        rule.waitForIdle()
        rule.runOnIdle { place.list.requestScrollToItem(21) }
        rule.waitForIdle()
        assertTrue("small again once its row has left the screen", top("question 23") - top(MOVED) < tall / 2)
    }

    @Test fun an_answer_leaves_the_text_below_in_place() {
        receiveCard()
        hold(talk(1L..20L) + yours(21, "q") + reply(22, card()) + talk(23L..40L))
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(21) }
        staysPut("question 23") { rule.runOnIdle { graph.store.keepAnswered("s", Answered("Three rooms", "Yes", "2026-12-22T14:05:00+00:00")) } }
        rule.onNodeWithText("You answered: Yes", substring = true).assertIsDisplayed()
    }

    /** A closed card stays as it is until the reply to its answer is here, so it can get lower long after its message has changed. */
    @Test fun a_card_that_closes_late_leaves_the_text_below_in_place() {
        receiveCard()
        fun talk(state: String) = talk(1L..20L) + yours(21, "q") + reply(22, card(state)) + talk(23L..26L)
        hold(talk("open"))
        open()
        rule.runOnIdle { graph.sending["s"] = Unit }
        hold(talk("closed"))
        atTheEnd()
        rule.onNodeWithText("row a", substring = true).assertExists()
        rule.runOnIdle { place.following = false }
        hold(talk("closed") + talk(27L..60L))
        staysPut("question 23") { rule.runOnIdle { graph.sending.remove("s") } }
        rule.onNodeWithText("row a", substring = true).assertDoesNotExist()
    }

    @Test fun a_very_tall_card_can_be_answered() {
        receiveCard()
        graph.store.apply(null, buildJsonObject { putJsonObject("updateComponents") {
            put("surfaceId", "s"); putJsonArray("components") { addJsonObject { put("id", "root"); put("component", "Text"); put("text", "W\n".repeat(40_000)) } }
        } })
        hold(talk(1L..2L) + yours(3, "q") + reply(4, card()) + talk(5L..6L))
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(3) }
        open()
        place.list.layoutInfo.run { assertTrue("the card is not tall enough", visibleItemsInfo.maxOf { it.size } > 262_142) }
        rule.runOnIdle { graph.store.keepAnswered("s", Answered("Three rooms", "Yes", "2026-12-22T14:05:00+00:00")) }
        rule.onNodeWithText("You answered: Yes", substring = true).assertExists()
    }

    @Test fun a_section_that_the_reader_folds_gets_lower() {
        receiveCard(root = """"component":"Section","layout":"accordion","title":"Details","child":"a"""")
        hold(talk(1L..20L) + yours(21, "q") + reply(22, card()) + talk(23L..60L))
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(21) }
        rule.waitForIdle()
        val folded = top("question 23")
        rule.onNodeWithText("Details").performClick()
        assertTrue("it has not opened", top("question 23") > folded)
        rule.runOnIdle { graph.sending["s"] = Unit }   // a button of the card that leaves it as it is
        rule.runOnIdle { graph.sending.remove("s") }
        rule.onNodeWithText("Details").performClick()
        assertEquals(folded, top("question 23"))
    }

    @Test fun at_the_end_the_old_place_is_small_at_once() {
        receiveCard()
        val before = listOf(yours(1, "q"), reply(2, card()), yours(3, "again"))
        fun between() = top("again") - top("q")   // the end may scroll both
        hold(before)
        open()
        val tall = between()
        hold(before + growing(4, text("the new place")))
        assertEquals(tall, between())
        hold(before + growing(4, card()))
        assertTrue("${between()} of $tall", between() < tall / 2)
    }

    // ------------------------------------------------------------------ a button that has moved

    /** A Nous that takes every call and leaves it open, so a press that counts stays in [AppGraph.sending]. */
    private val nous = MockWebServer()
    @After fun theServerEnds() = nous.close()

    /** The card "s" with one button. The chat holds [messages]; the reader has scrolled up to the row [at], or is at the end. */
    private fun openWithButton(messages: List<ChatMessage>, at: Int? = null) {
        nous.start(InetAddress.getByName("127.0.0.1"), 0)
        graph.settings.baseUrl = "http://127.0.0.1:${nous.port}"
        graph.store.connection = Connection.LIVE
        receiveCard(root = """"component":"Button","child":"a","action":{"event":{"name":"yes"}}""")
        hold(messages)
        open()
        if (at != null) rule.runOnIdle { place.following = false; place.list.requestScrollToItem(at) }
        still()
    }

    /** Lets time pass, as when a person looks at the chat before pressing. */
    private fun still() { rule.waitForIdle(); SystemClock.sleep(600) }
    private fun button() = rule.onNodeWithText("row a", substring = true)
    private fun buttonTop() = button().getUnclippedBoundsInRoot().top
    private fun assertSent(vararg cards: String) = rule.runOnIdle { assertEquals(cards.toList(), graph.sending.keys.toList()) }

    /** The button takes no answer now and says why, and a moment later it takes one. */
    private fun assertRests() {
        button().performClick()
        assertSent()
        assertEquals(1, count("This card just moved or changed. Check it and press again."))
        still()
        button().performClick()
        assertSent("s")
    }

    @Test fun a_press_just_after_a_new_reply_pushed_the_card_up_sends_nothing() {
        val talk = talk(1L..20L) + yours(21, "q") + reply(22, card())
        openWithButton(talk)
        val before = buttonTop()
        hold(talk + yours(23, "next") + reply(24, lines(3)))
        assertTrue("it has not moved", buttonTop() < before)
        assertRests()
    }

    @Test fun a_card_that_loads_late_holds_the_buttons_below_it_in_the_same_reply() {
        val late = ChatPart.Surface("late", "Four trains", "report", "open", null)
        openWithButton(talk(1L..20L) + yours(21, "q") + reply(22, late, card()) + talk(23L..60L), at = 21)
        val before = buttonTop()
        fun row() = place.list.run { firstVisibleItemIndex to firstVisibleItemScrollOffset }
        val row = row()
        rule.runOnIdle { graph.store.apply(null, buildJsonObject { putJsonObject("createSurface") {
            put("surfaceId", "late"); put("catalogId", "c")
            putJsonArray("components") { addJsonObject { put("id", "root"); put("component", "Text"); put("text", "08:05\n\n09:05\n\n10:05\n\n11:05") } }
        } }) }
        assertTrue("it has not moved", buttonTop() > before)
        assertEquals("the reply itself stays", row, row())
        assertRests()
    }

    @Test fun a_card_that_nous_replaces_in_place_holds_its_buttons() {
        openWithButton(talk(1L..20L) + yours(21, "q") + reply(22, card()) + talk(23L..26L))
        val before = buttonTop()
        rule.runOnIdle { graph.store.apply(null, buildJsonObject { putJsonObject("createSurface") {
            put("surfaceId", "s"); put("catalogId", "c")
            putJsonObject("metadata") { putJsonObject("extensions") { put("com_nous_nonce", "next") } }
            putJsonArray("components") {
                addJsonObject { put("id", "root"); put("component", "Button"); put("child", "a"); putJsonObject("action") { putJsonObject("event") { put("name", "yes") } } }
                addJsonObject { put("id", "a"); put("component", "Text"); put("text", "row a\n\nsecond a") }
            }
        } }) }
        assertEquals("the same place", before, buttonTop())
        assertRests()
    }

    /** The card stands in two replies, and both are on the screen. */
    private val twice = talk(1L..20L) + reply(22, card()) + talk(23L..26L) + reply(28, card()) + talk(29L..60L)

    @Test fun a_press_just_after_going_to_the_newer_card_sends_nothing() {
        openWithButton(twice, at = 19)
        val before = buttonTop()
        rule.onNodeWithText(MOVED).performClick()
        assertTrue("it has not moved", buttonTop() < before)
        assertRests()
    }

    @Test fun going_to_the_newer_card_shows_it_also_below_a_long_text() {
        receiveCard()
        hold(talk(1L..20L) + reply(22, card()) + talk(23L..26L) + reply(28, lines(60), card()) + talk(29L..60L))
        open()
        rule.runOnIdle { place.following = false; place.list.requestScrollToItem(19) }
        rule.onNodeWithText(MOVED).performClick()
        rule.onNodeWithText("row a", substring = true).assertIsDisplayed()
    }

    /** A screen reader can press while the list still glides. */
    @Test fun going_to_the_newer_card_while_the_list_glides_holds_its_buttons_too() {
        openWithButton(twice, at = 17)
        rule.mainClock.autoAdvance = false
        list.performTouchInput { swipeUp(bottom - 10f, bottom - 110f, 50) }
        repeat(2) { rule.mainClock.advanceTimeByFrame() }
        assertTrue("it does not glide", place.list.isScrollInProgress)
        val before = buttonTop()
        rule.onNodeWithText(MOVED).performSemanticsAction(SemanticsActions.OnClick)
        repeat(3) { rule.mainClock.advanceTimeByFrame() }
        assertTrue("it has not moved", buttonTop() < before)
        rule.mainClock.autoAdvance = true
        assertRests()
    }

    @Test fun after_a_drag_by_hand_a_press_counts_at_once() {
        openWithButton(talk(1L..20L) + yours(21, "q") + reply(22, card()) + talk(23L..60L), at = 21)
        val before = buttonTop()
        drag(200.dp)
        assertTrue("it has not moved", buttonTop() > before)
        button().performClick()
        assertSent("s")
    }

    @Test fun scrolled_up_a_reply_growing_below_leaves_the_buttons_alive() {
        val talk = talk(1L..20L) + yours(21, "q") + reply(22, card()) + yours(23, "a long one")
        openWithButton(talk + growing(24, lines(30)), at = 21)
        hold(talk + growing(24, lines(60)))
        button().performClick()
        assertSent("s")
    }

    // ------------------------------------------------------------------ reading

    @Test fun the_chat_is_read_only_while_it_is_shown() {
        open()
        assertEquals(1, reading)
        rule.runOnIdle { shown = false }
        rule.waitForIdle()
        assertEquals(0, reading)
        rule.runOnIdle { shown = true }
        rule.waitForIdle()
        assertEquals(1, reading)
        for ((state, reads) in listOf(Lifecycle.State.STARTED to 0, Lifecycle.State.RESUMED to 1)) {   // another app in front, and back
            rule.activityRule.scenario.moveToState(state)
            rule.waitForIdle()
            assertEquals("$state", reads, reading)
        }
    }

    // ------------------------------------------------------------------ screen reader and large text

    private fun SemanticsNodeInteraction.words() = fetchSemanticsNode().config.run {
        getOrNull(SemanticsProperties.ContentDescription).orEmpty() + getOrNull(SemanticsProperties.Text).orEmpty().map { it.text }
    }

    @Test fun says_who_and_card_buttons_stay_separate() {
        hold(listOf(yours(1, "Add what changed."), reply(2, text("Added."), app(), text("Shall I tell you?"), status = "stopped")))
        open()
        assertEquals("You: Add what changed.", rule.onNodeWithText("Add what changed.").words().first())
        assertEquals(listOf("Nous:", "Added."), rule.onNode(hasContentDescription("Nous:")).words())
        assertEquals("the end joins the text", listOf("Shall I tell you?", "Stopped"), rule.onNodeWithText("Shall I tell you?").words())
        assertFalse("Added." in rule.onNodeWithText("Lisbon trip budget").words())
    }

    /** What a screen reader is told by itself. */
    private fun aloud() = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNodes().flatMap { node ->
        node.config.getOrNull(SemanticsProperties.ContentDescription).orEmpty() + node.config.getOrNull(SemanticsProperties.Text).orEmpty().map { it.text }
    }.filter { it.isNotEmpty() }

    private fun aMomentLater() { rule.mainClock.advanceTimeBy(3_000); rule.waitForIdle() }

    @Test fun each_step_is_said_once_without_its_time_or_a_later_reason() {
        fun working(vararg items: Step) = hold(listOf(yours(1, "q"), growing(2, activity = "tool").copy(steps = steps(*items))))
        hold(listOf(yours(1, "q")))
        open()
        working(searching)
        assertEquals(listOf("Nous is working on it. Searching the web"), aloud())
        aMomentLater()
        working(searching.copy(seconds = 14.0, detail = "To find a cabin"))
        assertEquals(emptyList<String>(), aloud())
        working(searching.copy(label = "Searched the web", state = "done"), Step("browser", "Using the browser", null, "running", 0.0, 1))
        assertEquals(listOf("Using the browser"), aloud())
    }

    @Test fun growing_text_announces_nothing_and_the_end_is_said_once() {
        val talk = talk(1L..2L)
        open()
        hold(talk)
        assertEquals("what was there before is no news", emptyList<String>(), aloud())
        hold(talk + yours(3, "q") + growing(4, activity = "tool"))
        assertEquals(listOf("Nous is working on it"), aloud())
        aMomentLater()
        for (words in listOf("It", "It **grows**", "It **grows** and grows")) {
            hold(talk + yours(3, "q") + growing(4, text(words)))
            assertEquals(emptyList<String>(), aloud())
        }
        hold(talk + yours(3, "q") + reply(4, text("It **grows** and grows.")))
        assertEquals(listOf("Nous has answered. It grows and grows."), aloud())
        aMomentLater()
        assertEquals(emptyList<String>(), aloud())
        hold(talk + yours(3, "q") + reply(4, text("It **grows** and grows.")), hasOlder = true)
        assertEquals("only once", emptyList<String>(), aloud())
    }

    @Test fun a_chart_is_said_with_the_reply() {
        open()
        hold(listOf(yours(1, "q"), growing(2)))
        aMomentLater()
        hold(listOf(yours(1, "q"), reply(2, text("Here."), ChatPart.Chart(ChatChart.Figures("Week", listOf(ChatChart.Item("Fired", "42", "", "")))), text("Done."))))
        assertEquals(listOf("Nous has answered. Here.\nWeek, Fired 42.\nDone."), aloud())
    }

    @Test fun a_quick_question_is_said_as_one_while_it_is_open() {
        open()
        fun card(state: String) = ChatPart.Card(QuickCard("c", "When?", null, emptyList(), listOf(QuickCard.Button("b1", "Now")), Long.MAX_VALUE, state, null))
        hold(listOf(yours(1, "q"), growing(2))); aMomentLater()
        val first = listOf(yours(1, "q"), reply(2, card("open")))
        hold(first); assertEquals(listOf("Nous has answered. Quick question: When?"), aloud()); aMomentLater()
        hold(first + yours(3, "and?") + growing(4)); aMomentLater()
        hold(first + yours(3, "and?") + reply(4, card("answered"))); assertEquals(listOf("Nous has answered. When?"), aloud())
    }

    @Test fun a_quote_is_said_as_one() {
        open()
        hold(listOf(yours(1, "q"), growing(2)))
        aMomentLater()
        hold(listOf(yours(1, "q"), reply(2, text("It says:\n> Be **brief**.\n\nDone."))))
        assertEquals(listOf("Nous has answered. It says:\nQuote: Be brief.\nDone."), aloud())
    }

    @Test fun a_long_reply_and_one_that_broke_off_are_said_in_short() {
        open()
        hold(listOf(yours(1, "q"), growing(2)))
        hold(listOf(yours(1, "q"), reply(2, text("word ".repeat(80)))))
        aMomentLater()
        hold(listOf(yours(1, "q"), growing(2)))
        aMomentLater()
        hold(listOf(yours(1, "q"), reply(2, text("word ".repeat(80)))))
        assertEquals(listOf("Nous has answered."), aloud())
        aMomentLater()
        hold(listOf(yours(1, "q"), growing(2)))
        aMomentLater()
        hold(listOf(yours(1, "q"), reply(2, text("so far"), status = "stopped")))
        assertEquals(listOf("Stopped"), aloud())
    }

    @Test fun a_reply_that_is_there_all_at_once_is_said_and_an_older_page_is_not() {
        open()
        hold(talk(51L..52L), hasOlder = true)
        hold(talk(1L..52L))
        assertEquals("an older page is no news", emptyList<String>(), aloud())
        hold(talk(1L..56L))
        assertEquals("only the newest", listOf("Nous has answered. answer 56"), aloud())
        aMomentLater()
        val waiting = talk(1L..56L) + yours(57, "q") + growing(58, text("so far")) + yours(59, "next")
        hold(waiting + growing(60, activity = "waiting"))
        assertEquals(listOf("Nous is working on it"), aloud())
        aMomentLater()
        hold(waiting.map { if (it.id == 58L) reply(58, text("done")) else it } + growing(60, activity = "waiting"))
        assertEquals("the next one begins", listOf("Nous has answered. done. Nous is working on it"), aloud())
    }

    @Test fun a_lost_connection_and_a_new_chat_are_said() {
        open()
        hold(talk(1L..2L))
        hold(talk(1L..2L), ChatState.NOT_CONNECTED)
        assertEquals(listOf("No connection to Nous"), aloud())
        aMomentLater()
        hold(talk(1L..2L))
        assertEquals(listOf("Connected again"), aloud())
        aMomentLater()
        rule.onNodeWithText("New chat").assertHasClickAction().performClick()
        assertEquals(listOf("New chat started"), aloud())
    }

    @Test fun a_phone_that_is_not_checked_has_a_connection() {
        open()
        hold(talk(1L..2L))
        rule.runOnIdle { set("unchecked", true) }
        hold(talk(1L..2L), ChatState.NOT_CONNECTED)
        rule.onNodeWithText("cards may be switched off", substring = true).assertIsDisplayed()
        rule.onAllNodesWithText("No connection to Nous").assertCountEquals(0)
        assertEquals(listOf("Nous can't check this device"), aloud())
    }

    @Test fun an_old_reply_is_no_news_when_the_connection_comes_late() {
        open()
        hold(emptyList(), ChatState.NOT_CONNECTED)
        aMomentLater()
        hold(talk(1L..2L))
        assertEquals(listOf("Connected again"), aloud())
    }

    @Test fun a_message_that_was_not_sent_is_said_once() {
        val talk = talk(1L..2L)
        hold(talk)
        open()
        val file = File(graph.appContext.cacheDir, "refused.json")
        file.writeText("""{"draft":"","entries":[{"client_id":"c","text":"q","at":0,"refusal":"It is too long."}]}""")
        held = Chat(silent, file, graph.mainScope, hasDeviceToken = { true })
        hold(talk)
        assertEquals(listOf("Not sent. It is too long."), aloud())
        aMomentLater()
        hold(talk, hasOlder = true)
        assertEquals(emptyList<String>(), aloud())
    }

    @Test fun the_spoken_node_is_no_stop_while_it_has_nothing_to_say() {
        open()
        hold(talk(1L..2L))
        assertTrue(rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNodes().none { SemanticsProperties.ContentDescription in it.config })
    }

    @Test fun large_text_360_wide_cuts_nothing_and_new_chat_is_reachable() {
        hold(listOf(
            yours(1, "How are we doing on the trip budget? Make it something I can keep open."), growing(2, activity = "tool"),
            yours(3, "Add what changed since Sunday."), growing(4, activity = "waiting"), newChat(5), yours(6, "Unbelievably-long-words-that-do-not-fit-on-one-line"), reply(7, status = "failed"),
        ))
        open(fontScale = 2f, size = DpSize(360.dp, 640.dp))
        rule.onNodeWithText("New chat").assertIsDisplayed().assertIsEnabled()
        rule.onNodeWithText("Send again").performScrollTo().assertIsDisplayed()
        for (index in 0 until place.list.layoutInfo.totalItemsCount) {
            rule.runOnIdle { place.following = false; place.list.requestScrollToItem(index) }
            rule.waitForIdle()
            for (node in rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes()) {
                val drawn = mutableListOf<TextLayoutResult>()
                node.config[SemanticsActions.GetTextLayoutResult].action?.invoke(drawn)
                // Not hasVisualOverflow: the hook lays a text out as wide as its room, so it is also true for a short one. A centred one ends far to the right.
                for (text in drawn) assertFalse("\"${text.layoutInput.text}\" is cut", text.didOverflowHeight || (0 until text.lineCount).any { text.getLineRight(it) - text.getLineLeft(it) > text.size.width + 1 })
            }
        }
    }
}
