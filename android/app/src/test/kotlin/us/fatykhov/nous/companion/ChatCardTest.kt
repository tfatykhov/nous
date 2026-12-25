package us.fatykhov.nous.companion

import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.platform.WindowInfo
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertContentDescriptionEquals
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import mockwebserver3.SocketEffect
import org.junit.After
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
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.encodeURIComponent
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.ChatCard
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import java.io.File
import java.net.InetAddress
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

private const val APP = "nous:chat:micro_app:1"
private const val ASK = "nous:chat:approval_gate:1"
private const val TITLE = "Lisbon trip budget"
private const val QUESTION = "Send the December newsletter?"
private const val CLOSED = "This was answered or closed."
private const val MOVED = "Shown again further down"
private const val FROM_NOUS = "Figures from Nous, not from a data source"

/** A card or app at its place in a reply: what the place says, first match wins, that the card is live and answered there, and that it stands in a list. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatCardTest {
    @get:Rule val rule = createComposeRule()
    private lateinit var graph: AppGraph

    private val asked = CopyOnWriteArrayList<String>()
    private val sent = CopyOnWriteArrayList<JsonObject>()
    /** What the server answers to a request such as "GET /a2ui/surfaces". */
    @Volatile private var answers: (String) -> MockResponse = { res(404) }
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val line = "${request.method} ${request.target}"
                asked += line
                if (request.method == "POST") sent += parsed(request.body!!.utf8())
                return answers(line)
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }

    private fun res(status: Int, body: String = "{}") = MockResponse.Builder().code(status).body(body).build()
    private fun parsed(json: String) = Json.parseToJsonElement(json).jsonObject

    @Before fun aConnectedPhone() {
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "http://127.0.0.1:${server.port}"
        graph.store.connection = Connection.LIVE
    }

    @After fun close() { graph.engine.stop(); graph.chat.forget(); server.close() }

    // ------------------------------------------------------------------ the cards and the list they stand in

    private fun receive(envelope: String) = graph.store.apply(null, parsed(envelope))
    private fun delete(id: String) = receive("""{"deleteSurface":{"surfaceId":"$id"}}""")

    /** An app as the server builds it. Each of [sections] is a part that shows its own name; [inSection] is what they have in common. */
    private fun app(vararg sections: String, id: String = APP, inSection: String = "", composedAt: String = "2126-12-22T14:02:00+00:00") = """{"createSurface":{"surfaceId":"$id","catalogId":"c",
        "dataModel":{"meta":{"composedAt":"$composedAt"},"title":"$TITLE"},"components":[
        {"id":"root","component":"Column","children":[${(listOf("header") + sections + "footer").joinToString { "\"$it\"" }}]},
        {"id":"header","component":"AppHeader","title":{"path":"/title"},"composedAt":{"path":"/meta/composedAt"}},
        ${sections.joinToString("") { """{"id":"$it","component":"Section","title":"About $it","child":"$it-text"$inSection},{"id":"$it-text","component":"Text","text":"$it"},""" }}
        {"id":"footer","component":"AppFooter"}]}}"""

    private fun question(id: String = ASK, nonce: String = "nonce of $id") = """{"createSurface":{"surfaceId":"$id","catalogId":"c","dataModel":{"note":""},"components":[
        {"id":"root","component":"Column","children":["title","note","yes","no"]},
        {"id":"title","component":"Text","text":"$QUESTION"},
        {"id":"note","component":"TextField","label":"Note","value":{"path":"/note"}},
        {"id":"yes","component":"Button","child":"yesText","action":{"event":{"name":"send"}}},
        {"id":"yesText","component":"Text","text":"Send it"},
        {"id":"no","component":"Button","child":"noText","action":{"event":{"name":"keep"}}},
        {"id":"noText","component":"Text","text":"Do not send"}],
        "metadata":{"extensions":{"com_nous_nonce":"$nonce"}}}}"""

    private class Place(val part: ChatPart.Surface, val message: Long = 7, val newerBelow: Boolean = false)
    private fun place(id: String, message: Long = 7, title: String = TITLE, state: String = "open", why: String? = null, newerBelow: Boolean = false) =
        Place(ChatPart.Surface(id, title, Shell.kindOf(id), state, why), message, newerBelow)

    private var places by mutableStateOf(emptyList<Place>())
    private val list = LazyListState()
    private val opened = mutableListOf<String>()
    private var wentToNewest = 0

    /** On a phone a pop-up takes the focus from the screen under it, here a test has to say so. */
    private var windowFocused by mutableStateOf(true)

    private fun show(vararg shown: Place, fontScale: Float = 1f) {
        places = shown.toList()
        rule.setContent {
            DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(fontScale)) {
                NousThemed(Themes.day) { CompositionLocalProvider(LocalWindowInfo provides object : WindowInfo { override val isWindowFocused get() = windowFocused }) {
                    LazyColumn(Modifier.testTag("list"), list) {
                        items(places, key = { it.message }) { ChatCard(graph, it.part, it.message, it.newerBelow, { wentToNewest++ }) { id -> opened += id } }
                        item { Spacer(Modifier.height(2000.dp)) }
                    }
                } }
            }
        }
    }

    private fun scrollTo(item: Int, offset: Int = 0) = rule.runOnIdle { runBlocking { list.scrollToItem(item, offset) } }
    private fun now(vararg shown: Place) = rule.runOnIdle { places = shown.toList() }
    private fun says(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    private fun shown(vararg texts: String) { for (text in texts) assertTrue("\"$text\" is missing", says(text)) }
    private fun notShown(vararg texts: String) { for (text in texts) assertFalse("\"$text\" is there", says(text)) }
    private fun until(what: String, done: () -> Boolean) = rule.waitUntil(what, 5_000) { rule.waitForIdle(); done() }

    /** Time goes by in the app, and what it asks for before and after that reaches the server and is answered. */
    private fun later(ms: Long) {
        fun answers() = repeat(20) { rule.waitForIdle(); Thread.sleep(10) }
        answers()
        rule.mainClock.advanceTimeBy(ms)
        answers()
    }

    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)

    @Test fun the_short_form_shows_the_work_at_its_title_and_at_its_end() {
        receive(app("one", "two"))
        show(place(APP))
        rule.onNodeWithTag("working", useUnmergedTree = true).assertDoesNotExist()
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"$APP","path":"/meta/pendingAction","value":{"id":"x","label":"Show by day","at":"${java.time.Instant.now()}","timeout_s":300}}}""") }
        fun top(tag: String) = rule.onNodeWithTag(tag, useUnmergedTree = true).fetchSemanticsNode().positionInRoot.y
        assertTrue("seen before one scrolls", top("working") < rule.onNodeWithText("About one").fetchSemanticsNode().positionInRoot.y)
        assertTrue("the bar ends the card", top("bar") > rule.onNodeWithText("Open").fetchSemanticsNode().positionInRoot.y)
        rule.onNodeWithContentDescription("Show by day. Nous is working").assertExists()
    }

    // ------------------------------------------------------------------ what the place says, first match wins

    @Test fun an_answered_card_says_so_in_its_place() {
        receive(question())
        show(place(ASK, title = QUESTION))
        shown("Send it")
        rule.runOnIdle { graph.store.keepAnswered(ASK, Answered(QUESTION, "Send it", "2026-12-22T14:05:00+00:00")) }
        shown(QUESTION, "You answered: Send it.", "Nous has your answer. Dec 22 14:05")
        assertEquals("one stop", 3, rule.onNodeWithText(QUESTION).fetchSemanticsNode().config[SemanticsProperties.Text].size)
        rule.onAllNodes(hasClickAction()).assertCountEquals(0)
        now(place(ASK, title = QUESTION, state = "closed", why = CLOSED))
        shown("You answered: Send it.")
        notShown(CLOSED)
    }

    @Test fun an_answer_given_in_the_chat_is_still_there_after_another_app_was_open() {
        answers = { res(200, """{"resolved":true}""") }
        receive(question())
        receive(app("one"))
        var other by mutableStateOf(false)
        rule.setContent {
            NousThemed(Themes.day) {
                if (other) SurfaceScreen(graph, APP) { other = false }
                else ChatCard(graph, place(ASK, title = QUESTION).part, 7, false, {}) { other = true }
            }
        }
        rule.onNodeWithText("Send it").performClick()
        until("the answer is taken") { says("You answered: Send it.") }
        rule.runOnIdle { other = true }
        shown("one")
        rule.onNodeWithText("Back").performClick()
        shown("You answered: Send it.")
        assertTrue("the list has let go of it", rule.runOnIdle { graph.store.answered.isEmpty() })
        // Nous asks again under the same id: that question must not hide behind the old answer.
        rule.runOnIdle { receive(question(nonce = "new")) }
        rule.onNodeWithText("Send it").assertIsEnabled()
        notShown("You answered: Send it.")
    }

    @Test fun a_closed_card_shows_the_servers_sentence_and_nothing_to_press() {
        receive(app("one"))
        show(place(APP))
        shown("one")
        now(place(APP, state = "closed", why = "Words of the server."))
        shown(TITLE, "Words of the server.")
        notShown("one")
        rule.onAllNodes(hasClickAction()).assertCountEquals(0)
    }

    @Test fun a_part_without_a_title_is_called_card() {
        show(place(APP, title = " ", state = "closed", why = CLOSED))
        shown("Card")
    }

    @Test fun one_card_in_two_replies_is_live_only_in_the_newer() {
        receive(app("one"))
        show(place(APP, 5, newerBelow = true), place(APP, 7))
        rule.onAllNodesWithText("one").assertCountEquals(1)
        rule.onAllNodesWithText(MOVED).assertCountEquals(1)
        now(place(APP, 5, newerBelow = true), place(APP, 7, newerBelow = true), place(APP, 9))
        rule.onAllNodesWithText("one").assertCountEquals(1)
        rule.onAllNodesWithText(MOVED).assertCountEquals(2)
    }

    @Test fun a_tap_on_the_old_place_goes_to_the_newest() {
        show(place(APP, newerBelow = true))
        rule.onNodeWithText(MOVED).performClick()
        assertEquals(1, wentToNewest)
        assertEquals(emptyList<String>(), opened)
    }

    @Test fun the_old_place_is_a_button_and_no_heading() {
        show(place(APP, newerBelow = true))
        rule.onNodeWithText(TITLE).assertHasClickAction().assert(!isHeading).assertHeightIsAtLeast(48.dp)
            .assert(hasText(MOVED)).assert(SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.Button))
        val press = rule.onNodeWithText(TITLE).fetchSemanticsNode().config[SemanticsActions.OnClick]
        assertEquals("go there", press.label)
    }

    @Test fun stream_refused_shows_no_loading() {
        graph.store.connection = Connection.CONNECTING
        answers = { res(403, """{"error":{"code":"OWNER_PROOF_REQUIRED","message":"m"}}""") }
        show(place(APP))
        rule.runOnIdle { graph.engine.connect() }
        until("the stream is refused") { says("Open cards are not shown on this device") }
        shown(TITLE)
        notShown("Loading", "Not connected")
    }

    @Test fun a_missing_card_says_loading_only_with_a_connection() {
        graph.store.connection = Connection.CONNECTING
        show(place(APP))
        shown(TITLE)
        notShown("Loading", "Not connected")
        for (state in listOf(Connection.ERROR, Connection.RESYNCING)) {
            rule.runOnIdle { graph.store.connection = state }
            shown(TITLE, "Not connected")
            notShown("Loading")
        }
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        shown(TITLE, "Loading")
        notShown("Not connected")
    }

    // ------------------------------------------------------------------ the short app

    @Test fun an_app_shows_two_parts_and_counts_the_rest() {
        receive(app("one", "two", "three", "four"))
        show(place(APP))
        shown(TITLE, "Updated Dec 22 14:02", "one", "two", "2 more parts")
        notShown("three", "four")
        rule.onNodeWithText(TITLE).assert(isHeading)
        rule.runOnIdle { receive(app("one", "two", "three")) }
        shown("1 more part")
        for (all in listOf(arrayOf("one", "two"), arrayOf("one"))) {
            rule.runOnIdle { receive(app(*all)) }
            shown(*all)
            rule.onAllNodesWithText("more part", substring = true).assertCountEquals(0)
        }
    }

    @Test fun an_old_app_says_its_age() {
        receive(app("one", composedAt = "2020-12-22T14:02:00+00:00"))
        show(place(APP))
        rule.onNodeWithText("Updated Dec 22 14:02, ", substring = true).assert(hasText(" weeks ago", substring = true))
    }

    @Test fun figures_from_nous_are_named_once_at_the_top() {
        receive(app("one", "two", inSection = ""","provenance":"model""""))
        show(place(APP))
        rule.onAllNodesWithText(FROM_NOUS).assertCountEquals(1)
        rule.runOnIdle { receive(app("one", "two")) }
        notShown(FROM_NOUS)
    }

    @Test fun open_goes_to_the_whole_app() {
        receive(app("one"))
        show(place(APP))
        rule.onNodeWithText("Open").assertContentDescriptionEquals("Open, $TITLE").assertHeightIsAtLeast(48.dp).performClick()
        assertEquals(listOf(APP), opened)
    }

    @Test fun an_unusual_root_shows_title_and_open() {
        receive("""{"createSurface":{"surfaceId":"$APP","catalogId":"c","components":[
            {"id":"root","component":"Row","children":["text"]},{"id":"text","component":"Text","text":"one"}]}}""")
        show(place(APP))
        rule.onNodeWithText(TITLE).assert(isHeading)
        rule.onNodeWithText("Open").performClick()
        assertEquals(listOf(APP), opened)
        notShown("one", "Close for good")
        rule.onAllNodesWithText("Updated", substring = true).assertCountEquals(0)
    }

    private fun confirm() = rule.onNode(hasText("Close for good") and hasAnyAncestor(isDialog()))

    @Test fun close_for_good_asks_first_and_goes_out_once() {
        val reply = CountDownLatch(1)
        answers = { reply.await(10, TimeUnit.SECONDS); res(409, """{"error":{"message":"The app has changed."}}""") }
        receive(app("one"))
        show(place(APP))
        rule.onNodeWithText("Close for good").assertContentDescriptionEquals("Close for good, $TITLE").assertHeightIsAtLeast(48.dp).performClick()
        shown("Close $TITLE for good?", "Nous would have to build it again.")
        rule.onNodeWithText("Keep it").performClick()
        notShown("Close $TITLE for good?")
        rule.onNodeWithText("Close for good").performClick()
        val press = confirm().fetchSemanticsNode().config[SemanticsActions.OnClick].action!!
        rule.runOnIdle { press(); press() }
        until("the call is there") { sent.isNotEmpty() }
        later(0)
        val action = sent.single()["action"]!!.jsonObject
        assertEquals(listOf("app.close", APP, "footer"), listOf("name", "surfaceId", "sourceComponentId").map { (action[it] as JsonPrimitive).content })
        rule.onNodeWithText("Close for good").assertIsNotEnabled()
        reply.countDown()
        until("the refusal is told") { says("The app has changed.") }
        rule.onNodeWithText("Close for good").assertIsEnabled()
    }

    @Test fun close_for_good_says_when_the_app_stays() {
        answers = { res(200, """{"resolved":false}""") }
        receive(app("one"))
        show(place(APP))
        rule.onNodeWithText("Close for good").performClick()
        confirm().performClick()
        until("it is told") { says("Nous did not close this app. Press again to retry.") }
    }

    @Test fun close_for_good_is_not_sent_once_the_connection_is_gone() {
        receive(app("one"))
        show(place(APP))
        rule.onNodeWithText("Close for good").performClick()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        confirm().performClick()
        rule.waitForIdle()
        assertEquals(emptyList<Any>(), sent.toList())
        assertEquals(emptySet<String>(), graph.sending.keys.toSet())
    }

    @Test fun close_for_good_pauses_without_a_connection() {
        receive(app("one"))
        show(place(APP))
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        shown("one")
        rule.onNodeWithText("Close for good").assertIsNotEnabled()
        rule.onNodeWithText("Open").assertIsEnabled()
    }

    // ------------------------------------------------------------------ live, and answered in place

    @Test fun a_question_is_whole_and_answered_in_its_place() {
        val reply = CountDownLatch(1)
        answers = { reply.await(10, TimeUnit.SECONDS); res(200, """{"resolved":true}""") }
        val other = "nous:chat:approval_gate:2"
        receive(question())
        receive(question(other))
        show(place(ASK, 5), place(other, 7))
        rule.onAllNodesWithText(QUESTION).assertCountEquals(2)
        rule.onAllNodesWithText("Send it")[0].performClick()
        until("the answer is there") { sent.isNotEmpty() }
        val action = sent.single()["action"]!!.jsonObject
        assertEquals(listOf("send", ASK, "yes"), listOf("name", "surfaceId", "sourceComponentId").map { (action[it] as JsonPrimitive).content })
        assertTrue("nonce of $ASK" in action["metadata"].toString())
        for (answer in listOf("Send it", "Do not send")) {
            rule.onAllNodesWithText(answer)[0].assertIsNotEnabled()
            rule.onAllNodesWithText(answer)[1].assertIsEnabled()
        }
        // Out of the list and back: the card is drawn anew, and still waits for the reply to its answer.
        scrollTo(2, 500)
        rule.onAllNodesWithText("Send it").assertCountEquals(0)
        scrollTo(0)
        rule.onAllNodesWithText("Send it")[0].assertIsNotEnabled()
        reply.countDown()
        until("the reply is there") { graph.sending.isEmpty() }
        assertEquals(1, sent.size)
    }

    @Test fun a_card_that_ends_before_the_reply_to_its_answer_does_not_say_closed_until_then() {
        val reply = CountDownLatch(1)
        answers = { if (it.startsWith("POST")) reply.await(10, TimeUnit.SECONDS); res(200) }
        receive(question())
        show(place(ASK, title = QUESTION))
        rule.onNodeWithText("Send it").performClick()
        now(place(ASK, title = QUESTION, state = "closed", why = CLOSED))
        rule.onNodeWithText("Send it").assertIsNotEnabled()
        notShown(CLOSED)
        rule.runOnIdle { delete(ASK) }
        shown(QUESTION)
        notShown("Loading", CLOSED)
        now(place(ASK, title = QUESTION))
        notShown("Loading")
        now(place(ASK, title = QUESTION, state = "closed", why = CLOSED))
        reply.countDown()
        until("without an answer to show it says what the message says") { says(CLOSED) }
    }

    @Test fun an_answer_without_words_or_time_leaves_no_loose_end() {
        show(place(ASK, title = QUESTION))
        fun kept(title: String, answer: String, at: String): List<String> {
            rule.runOnIdle { graph.store.keepAnswered(ASK, Answered(title, answer, at)) }
            return rule.onNodeWithText("Nous has your answer.", substring = true).fetchSemanticsNode().config[SemanticsProperties.Text].map { it.text }
        }
        assertEquals(listOf("Card", "Nous has your answer."), kept("", "", ""))
        assertEquals(listOf(QUESTION, "You answered: Yes, please!", "Nous has your answer."), kept(QUESTION, "Yes, please!\n", "soon"))
    }

    @Test fun another_card_in_a_place_does_not_get_the_error_of_the_one_before() {
        val other = "nous:chat:approval_gate:2"
        answers = { res(409, """{"error":{"message":"The app has changed."}}""") }
        receive(question())
        receive(question(other))
        show(place(ASK))
        rule.onNodeWithText("Send it").performClick()
        until("the refusal is told") { says("The app has changed.") }
        now(place(other))
        shown("Send it")
        notShown("The app has changed.")
    }

    /** Counts how often a Text is drawn up: only that asks for "variant", which is not there. */
    private class Counted(private val props: JsonObject) : Map<String, JsonElement> by props {
        var draws = 0
        override fun get(key: String): JsonElement? { if (key == "variant") draws++; return props[key] }
        override fun equals(other: Any?) = props == other
        override fun hashCode() = props.hashCode()
    }

    /** Puts a counting text into a card, as the object it is, or it could not count. */
    private fun count(card: String, id: String, text: String): Counted {
        val counted = Counted(parsed("""{"id":"$id","component":"Text","text":"$text"}"""))
        graph.store.apply(null, JsonObject(mapOf("updateComponents" to JsonObject(mapOf("surfaceId" to JsonPrimitive(card), "components" to JsonArray(listOf(JsonObject(counted))))))))
        return counted
    }

    @Test fun a_change_in_one_card_draws_no_other() {
        val other = "nous:chat:micro_app:2"
        receive(app("one"))
        receive(app("two", id = other))
        receive(question())
        val counted = listOf(count(other, "two-text", "two"), count(ASK, "title", QUESTION), count(ASK, "yesText", "Send it"))
        show(place(APP, 5), place(other, 6), place(ASK, 7))
        shown("one", "two", QUESTION)
        assertEquals(listOf(1, 1, 1), counted.map { it.draws })
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"$APP","path":"/title","value":"New title"}}""") }
        shown("New title")
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$APP","components":[{"id":"one-text","component":"Text","text":"new one"}]}}""") }
        shown("new one")
        rule.runOnIdle { graph.chat.draft = "a change in the chat" }
        rule.waitForIdle()
        assertEquals("one card changed twice", listOf(1, 1, 1), counted.map { it.draws })
        rule.onNodeWithTag("textfield:note").performTextInput("On Monday")
        shown("On Monday")
        assertEquals("typed into a field of the same card", listOf(1, 1, 1), counted.map { it.draws })
    }

    // ------------------------------------------------------------------ not "Loading" for good

    private val readAgain = "GET /conversation/messages?after=6&limit=1&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1"
    private val fetch = "GET /a2ui/surfaces/" + encodeURIComponent(APP)
    private fun times(request: String) = asked.count { it == request }

    private fun reply(state: String) = res(200, """{"rev":"r","reset":false,"more":false,"messages":[{"id":7,"role":"assistant","origin":"companion","status":"done","reply_to":6,
        "session":"s","at":"2026-12-22T14:02:11+00:00","activity":null,"client_id":null,"parts":[
        {"type":"surface","surface_id":"$APP","title":"$TITLE","kind":"micro_app","state":"$state"${if (state == "closed") ""","message":"$CLOSED"""" else ""}}]}]}""")

    /** The chat holds reply 7 with the app, read while that was open. [again] is its state when it is read once more, [card] the answer to fetching the app alone. */
    private fun showChat(again: () -> String, card: () -> MockResponse = { res(404) }) {
        answers = {
            when {
                "seen=" in it -> MockResponse.Builder().onResponseStart(SocketEffect.Stall).build()   // no news
                it == readAgain -> reply(again())
                it.startsWith("GET /conversation/messages") -> reply("open")
                it == fetch -> card()
                else -> res(404)
            }
        }
        rule.setContent {
            NousThemed(Themes.day) {
                LazyColumn(state = list) {
                    items(graph.chat.messages, key = { it.id }) { m -> for (part in m.parts) if (part is ChatPart.Surface) ChatCard(graph, part, m.id, false, {}, {}) }
                    item { Spacer(Modifier.height(2000.dp)) }
                }
            }
        }
        rule.runOnIdle { graph.chat.onScreen(true) }
        until("the reply is there") { says(TITLE) }
    }

    @Test fun a_card_gone_while_asleep_shows_why_instead_of_loading() {
        showChat(again = { "closed" })
        until("it says why") { says(CLOSED) }
        notShown("Loading")
        later(10_000)
        assertEquals(1, times(readAgain))
        assertEquals("a closed card is not fetched", 0, times(fetch))
    }

    @Test fun a_replace_does_not_show_closed() {
        var state = "open"
        receive(app("one"))
        showChat(again = { state })
        shown("one")
        rule.runOnIdle { delete(APP) }
        until("it is asked at once") { times(readAgain) == 1 }
        shown(TITLE, "Loading")
        rule.runOnIdle { receive(app("one")) }
        shown("one")
        later(10_000)
        notShown("Loading", CLOSED)
        assertEquals("it came back by itself", listOf(1, 0), listOf(times(readAgain), times(fetch)))
        state = "closed"
        rule.runOnIdle { delete(APP) }
        until("it says why") { says(CLOSED) }
        assertEquals(2, times(readAgain))
    }

    @Test fun stream_reset_asks_for_no_old_pages() {
        receive(app("one"))
        showChat(again = { "open" })
        shown("one")
        rule.runOnIdle { graph.store.resync(); graph.store.connection = Connection.CONNECTING }
        shown(TITLE)
        notShown("one", "Loading")
        later(10_000)
        rule.runOnIdle { receive(app("one")); graph.store.connection = Connection.LIVE }
        shown("one")
        later(10_000)
        assertEquals(listOf(0, 0), listOf(times(readAgain), times(fetch)))
    }

    @Test fun a_card_the_stream_left_out_is_fetched_once() {
        showChat(again = { "open" }, card = { res(200, app("one")) })
        until("the app is there") { says("one") }
        assertEquals(listOf(1, 1), listOf(times(readAgain), times(fetch)))
        rule.runOnIdle { delete(APP) }
        until("it was back, so it is asked anew") { times(readAgain) == 2 }
    }

    @Test fun a_card_that_cannot_be_fetched_any_more_is_read_once_more() {
        showChat(again = { if (times(fetch) == 0) "open" else "closed" })
        until("it says why") { says(CLOSED) }
        assertEquals(listOf(2, 1), listOf(times(readAgain), times(fetch)))
    }

    @Test fun a_late_fetch_does_not_bring_back_a_closed_card() {
        val gone = CountDownLatch(1)
        showChat(again = { if (gone.count > 0) "open" else "closed" }, card = { if (gone.count > 0) { gone.await(10, TimeUnit.SECONDS); res(200, app("one")) } else res(404) })
        until("it is fetched") { times(fetch) == 1 }
        // Its end comes over the stream while the older answer is on the way.
        rule.runOnIdle { graph.store.apply(5, parsed("""{"deleteSurface":{"surfaceId":"$APP"}}""")) }
        gone.countDown()
        until("it says why") { says(CLOSED) }
        later(10_000)
        notShown("one", "Open")
        assertFalse(rule.runOnIdle { APP in graph.store.surfaces })
        assertEquals(listOf(2, 2), listOf(times(readAgain), times(fetch)))
    }

    @Test fun a_card_the_server_calls_open_but_will_not_give_stops_asking() {
        showChat(again = { "open" })
        until("it is read once more") { times(readAgain) == 2 }
        later(60_000)
        shown("This card couldn't load")
        assertEquals(listOf(2, 1), listOf(times(readAgain), times(fetch)))
    }

    @Test fun a_card_scrolled_away_and_back_asks_no_second_time() {
        showChat(again = { "open" }, card = { res(500) })
        until("it is fetched") { times(fetch) == 1 }
        later(10_000)
        scrollTo(1, 500)
        notShown(TITLE)
        scrollTo(0)
        later(10_000)
        shown(TITLE, "This card couldn't load")
        assertEquals(listOf(1, 1), listOf(times(readAgain), times(fetch)))
    }

    @Test fun an_answer_does_not_speak_for_a_later_card_under_the_same_id() {
        receive(app("one"))
        showChat(again = { "closed" })
        rule.runOnIdle { delete(APP); graph.store.keepAnswered(APP, Answered(TITLE, "Yes", "")) }
        later(10_000)
        shown("You answered: Yes.")
        assertEquals("nothing is missing yet", 0, times(readAgain))
        rule.runOnIdle { receive(app("one")); delete(APP) }
        until("it says why") { says(CLOSED) }
        assertEquals(1, times(readAgain))
    }

    @Test fun leaving_and_returning_ends_closed() {
        receive(app("one"))
        showChat(again = { "closed" })
        shown("one")
        rule.runOnIdle { graph.store.connection = Connection.RESYNCING; graph.store.pruneAbsent(emptySet()) }
        shown("Not connected")
        assertEquals(0, times(readAgain))
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        until("it says why") { says(CLOSED) }
        assertEquals(1, times(readAgain))
    }

    @Test fun nothing_says_loading_for_good() {
        showChat(again = { "open" }, card = { res(500) })
        shown("Loading")
        until("it is fetched") { times(fetch) == 1 }
        later(10_000)
        shown(TITLE, "This card couldn't load")
        notShown("Loading")
        assertEquals("one try", listOf(1, 1), listOf(times(readAgain), times(fetch)))
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        shown("Not connected")
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        until("a new connection brings a new try") { times(readAgain) == 2 }
    }

    // ------------------------------------------------------------------ in a list that scrolls

    private val scrollsUpAndDown = SemanticsMatcher.keyIsDefined(SemanticsProperties.VerticalScrollAxisRange)

    /** The examples of the format and the cards the app was drawn from, each shown whole. */
    @Test fun no_card_scrolls_up_and_down_by_itself() {
        val root = File(System.getProperty("nous.repoRoot") ?: "../..").canonicalFile
        fun json(folder: String) = File(root, folder).listFiles { f -> f.extension == "json" }!!.sortedBy { it.name }
        val cards = json("tests/fixtures/a2ui/examples").associate { f -> f.name to parsed(f.readText())["messages"]!!.jsonArray.map { it.jsonObject } } +
            json("dashboard-app/src/companion/catalog/__fixtures__").associate { f ->
                val doc = parsed(f.readText())
                f.name to listOf(JsonObject(mapOf("createSurface" to JsonObject(mapOf("surfaceId" to JsonPrimitive(f.name), "components" to doc["components"]!!, "dataModel" to (doc["dataModel"] ?: JsonObject(emptyMap())))))))
            }
        assertTrue(cards.size > 30)
        show()
        for ((name, messages) in cards) {
            val id = rule.runOnIdle {
                graph.store.resync()
                messages.forEach { graph.store.apply(null, it) }
                graph.store.surfaces.keys.first().also { places = listOf(Place(ChatPart.Surface(it, name, "card", "open", null), places.firstOrNull()?.message?.plus(1) ?: 1)) }
            }
            rule.waitForIdle()
            assertTrue("$name: $id is drawn", list.layoutInfo.visibleItemsInfo.first().size > 0)
            rule.onAllNodes(scrollsUpAndDown and !SemanticsMatcher.expectValue(SemanticsProperties.TestTag, "list"), useUnmergedTree = true).assertCountEquals(0)
        }
    }

    @Test fun a_finger_on_any_part_moves_the_list() {
        val parts = mapOf(
            "chart" to """{"id":"chart","component":"LineChart","path":"/points","series":[{"key":"v"}]}""",
            "bars" to """{"id":"bars","component":"BarChart","path":"/points"}""",
            "table" to """{"id":"table","component":"DataTable","rows":{"path":"/rows"},"columns":[${"abcdef".toList().joinToString { """{"key":"$it","label":"A long name for column $it"}""" }}]}""",
            "text" to """{"id":"text","component":"TextField","variant":"longText","label":"Text","value":{"path":"/text"}}""",
            "slider" to """{"id":"slider","component":"Slider","value":{"path":"/size"}}""",
            "graph" to """{"id":"graph","component":"MemoryGraph","nodes":{"path":"/nodes"},"edges":[],"focusNodeId":"n1"}""",
        )
        receive("""{"createSurface":{"surfaceId":"$ASK","catalogId":"c","components":[{"id":"root","component":"Column","children":[]}${parts.values.joinToString("") { ",$it" }}],
            "dataModel":{"points":{"kind":"series","points":[{"t":"a","v":1},{"t":"b","v":2}]},"rows":[${List(4) { """{"a":"1","b":"2","c":"3","d":"4","e":"5","f":"6"}""" }.joinToString()}],"text":"one\ntwo\nthree\nfour\nfive","size":50,
            "nodes":[{"id":"n1","label":"One","type":"fact"},{"id":"n2","label":"Two","type":"fact"}]}}}""")
        show(place(ASK))
        for (name in parts.keys) {
            rule.runOnIdle {
                receive("""{"updateComponents":{"surfaceId":"$ASK","components":[{"id":"root","component":"Column","children":["$name"]}]}}""")
                runBlocking { list.scrollToItem(0) }
            }
            rule.waitForIdle()
            val height = list.layoutInfo.visibleItemsInfo.first().size
            assertTrue("$name is drawn: $height", height > 60)
            rule.onNodeWithTag("list").performTouchInput {
                down(Offset(centerX, height / 2f))
                repeat(10) { moveBy(Offset(0f, -20f)) }
                up()
            }
            rule.waitForIdle()
            assertTrue("$name: the list did not move", list.firstVisibleItemIndex > 0 || list.firstVisibleItemScrollOffset > 0)
        }
    }

    @Test fun typed_text_stays_when_the_card_was_scrolled_away() {
        receive(question())
        show(place(ASK))
        rule.onNodeWithTag("textfield:note").performTextInput("On Monday")
        scrollTo(1, 500)
        scrollTo(0)
        shown("On Monday")
    }

    @Test fun a_pop_up_stays_when_the_list_moves_on() {
        receive("""{"createSurface":{"surfaceId":"$ASK","catalogId":"c","components":[{"id":"root","component":"Modal","trigger":"more","content":"inside"},
            {"id":"more","component":"Text","text":"More"},{"id":"inside","component":"Text","text":"All of it"}]}}""")
        receive(app("one"))
        show(place(ASK), place(APP, 8))
        fun awayAndBack(opened: String) {
            shown(opened)
            rule.runOnIdle { windowFocused = false }
            scrollTo(2, 500)
            shown(opened)
        }
        rule.onNodeWithTag("modal-trigger:root").performClick()
        awayAndBack("All of it")
        rule.onNodeWithText("Close").performClick()
        rule.runOnIdle { windowFocused = true }
        notShown("All of it", "More", "one")
        scrollTo(1)
        rule.onNodeWithText("Close for good").performClick()
        awayAndBack("Close $TITLE for good?")
    }

    @Test fun nothing_is_cut_at_200_percent() {
        receive(app("one", "two", "three", "four", inSection = ""","provenance":"model""""))
        show(place(APP), place(ASK, 8, title = "A question with a long title that needs more than one line", newerBelow = true), fontScale = 2f)
        shown("2 more parts", MOVED)
        val width = rule.onNodeWithTag("list").fetchSemanticsNode().boundsInRoot.width
        for (text in listOf(TITLE, "Updated Dec 22 14:02", FROM_NOUS, "Open", "2 more parts", "Close for good", "A question with a long title that needs more than one line", MOVED)) {
            val node = rule.onNodeWithText(text, useUnmergedTree = true).fetchSemanticsNode()
            val laidOut = mutableListOf<TextLayoutResult>()
            node.config[SemanticsActions.GetTextLayoutResult].action!!(laidOut)
            // Not hasVisualOverflow: that is also true for a short text in a wide place.
            with(laidOut.single()) { assertFalse("\"$text\" is cut", didOverflowHeight || (0 until lineCount).any { getLineRight(it) - getLineLeft(it) > size.width + 1 }) }
            assertTrue("\"$text\" is outside", node.boundsInRoot.left >= 0 && node.boundsInRoot.right <= width)
        }
        val words = listOf("Open", "2 more parts", "Close for good").map { rule.onNodeWithText(it, useUnmergedTree = true).fetchSemanticsNode().boundsInRoot }
        for ((a, b) in listOf(0 to 1, 1 to 2, 0 to 2)) assertFalse("two of them lie on each other", words[a].overlaps(words[b]))
        assertTrue("\"Close for good\" has a line of its own here", words[2].top >= words[0].bottom)
        val left = rule.onNodeWithText(TITLE, useUnmergedTree = true).fetchSemanticsNode().boundsInRoot.left
        assertEquals("it ends where the card's text may end", width - left, words[2].right, 1f)
    }
}
