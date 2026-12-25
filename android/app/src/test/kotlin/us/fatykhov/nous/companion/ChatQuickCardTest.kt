package us.fatykhov.nous.companion

import android.content.Intent
import android.os.SystemClock
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.hasScrollToIndexAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performScrollToIndex
import androidx.compose.ui.test.performTextReplacement
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.awaitCancellation
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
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
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.ChatPlace
import us.fatykhov.nous.companion.ui.ChatScreen
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyWebMedia
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.Viewer
import java.io.File
import java.net.InetAddress
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit

/** Small questions, and pictures and videos from the web, in a reply: what a press sends or asks for, and that nothing goes out without one. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatQuickCardTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val app = ApplicationProvider.getApplicationContext<TestApp>()
    private lateinit var graph: AppGraph
    private lateinit var held: Chat
    private val changes = mutableIntStateOf(0)
    private val chat = { changes.intValue; held }
    private var shown by mutableStateOf(true)
    private val place = ChatPlace()
    private val web = MockWebServer()

    private var page = CompletableDeferred<String>()
    private val sent = mutableListOf<JsonElement>()
    private var taken = CompletableDeferred<Http.Response>()
    private val http = object : Http {
        override suspend fun get(path: String) = Http.Response(200, page.await().also { page = CompletableDeferred() }, emptyMap())
        override suspend fun postJson(path: String, body: String): Http.Response { sent += Json.parseToJsonElement(body); return taken.await() }
        override suspend fun putJson(path: String, body: String): Http.Response = awaitCancellation()
        override suspend fun delete(path: String): Http.Response = awaitCancellation()
        override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = awaitCancellation()
    }
    private val cases = Json.parseToJsonElement(File("../../tests/fixtures/chat/cards.json").readText()).jsonArray.map { it.jsonObject }

    @Before fun start() {
        web.start(InetAddress.getByName("127.0.0.1"), 0)
        graph = AppGraph(app, FakeBox())
        held = Chat(http, File(app.cacheDir, "quick.json"), graph.mainScope, hasDeviceToken = { true })
        held.onChange { changes.intValue++ }
    }
    @After fun end() { held.forget(); web.close() }

    private fun reply(id: Int, vararg parts: JsonElement) = """{"id":$id,"role":"assistant","origin":"companion","status":"done","at":"2026-12-23T10:00:00+00:00","parts":[${parts.joinToString()}]}"""
    private fun open(vararg messages: String) {
        page.complete("""{"rev":"r","reset":false,"more":false,"messages":[${messages.joinToString()}]}""")
        rule.setContent { NousThemed(Themes.day) { if (shown) ChatScreen(graph, chat, place, openCard = {}, openCards = {}, openSettings = {}) } }
        rule.waitUntil(5_000) { rule.waitForIdle(); held.messages.isNotEmpty() }
        still()
    }
    /** So that no press is held back for what has moved just before it. */
    private fun still() { rule.waitForIdle(); SystemClock.sleep(600) }
    private fun count(words: String) = rule.onAllNodesWithText(words, substring = true).fetchSemanticsNodes().size
    private fun press(words: String) { rule.onNodeWithText(words).performScrollTo().performClick(); rule.waitForIdle() }

    @Test fun a_press_sends_the_answer_as_a_message_and_leaves_the_draft() {
        val part = cases[0].getValue("part").jsonObject
        open(reply(3, JsonObject(part + ("title" to JsonPrimitive("**When** [here](https://a.example)")))))
        rule.runOnIdle { held.draft = "half a thought" }
        rule.onNodeWithText("**When** [here](https://a.example)").assertIsDisplayed().assertTextContains("Quick question")   // one stop for a screen reader
        press("Tuesday")
        rule.onNodeWithText("Tuesday").assertIsNotEnabled(); rule.onNodeWithText("Thursday").assertIsNotEnabled()
        press("Thursday")
        assertEquals(listOf(cases[0].getValue("request")), sent)
        taken.complete(Http.Response(202, """{"id":9}""", emptyMap())); wait("Answered: Tuesday")
        rule.onNodeWithText("Answered: Tuesday").assertIsDisplayed()
        rule.onNodeWithText("**When** [here](https://a.example)").assertIsDisplayed()
        assertEquals(0, count("Thursday")); assertEquals(0, count("Quick question")); assertEquals("half a thought", held.draft)
        assertTrue("nothing was approved", graph.sending.isEmpty() && graph.store.answered.isEmpty())
    }

    @Test fun a_form_is_filled_in_kept_and_sent() {
        open(reply(4, cases[1].getValue("part")), *(5..30).map { reply(it, Json.parseToJsonElement("""{"type":"text","text":"line $it"}""")) }.toTypedArray())
        val list = rule.onNode(hasScrollToIndexAction())
        fun up() { place.following = false; list.performScrollToIndex(0); still() }
        up()
        val name = rule.onNode(hasSetTextAction() and hasText("Place"))
        name.performTextReplacement("Lake\npark"); rule.waitForIdle()
        press("$25"); press("Tea")
        still(); press("Make a plan")
        assertEquals("a date is missing", emptyList<JsonElement>(), sent)
        rule.onNodeWithText("Pick a date.").assertExists(); rule.onNodeWithText("Date: Pick a date.").assertIsDisplayed()

        list.performScrollToIndex(20); rule.waitForIdle(); up()
        name.assertTextContains("Lake park"); rule.onNodeWithText("$25").assertIsSelected()
        rule.runOnIdle { shown = false }; rule.waitForIdle(); rule.runOnIdle { shown = true }; up()
        name.assertTextContains("Lake park")

        rule.runOnIdle { held.fill((held.messages[0].parts.single() as ChatPart.Card).card, "f2", JsonPrimitive("2035-06-10")) }
        still(); assertEquals(0, count("Pick a date.")); rule.onNodeWithText("2035-06-10").assertExists()
        press("Make a plan")
        assertEquals(listOf(cases[1].getValue("request")), sent)
        taken.complete(Http.Response(429, """{"error":{"code":"BUSY","message":"Nous is busy."}}""", emptyMap())); wait("Nous is busy.")
        rule.onNodeWithText("Nous is busy.").assertExists(); name.assertTextContains("Lake park")
        assertTrue(place.list.canScrollForward)
        taken = CompletableDeferred(Http.Response(202, """{"id":99}""", emptyMap()))
        still(); press("Make a plan")
        rule.waitUntil("the reply to an answer comes at the end, so the list goes there", 5_000) { rule.waitForIdle(); place.following && !place.list.canScrollForward }
    }

    @Test fun a_press_just_after_the_card_moved_does_not_count() {
        open(reply(3, cases[0].getValue("part")))
        page.complete("""{"rev":"r","reset":false,"more":false,"messages":[${reply(3, Json.parseToJsonElement("""{"type":"text","text":"One more line"}"""), cases[0].getValue("part"))}]}""")
        rule.waitUntil(5_000) { rule.waitForIdle(); count("One more line") == 1 }
        rule.onNodeWithText("Tuesday").performClick(); rule.waitForIdle()
        assertEquals(emptyList<JsonElement>(), sent); assertEquals(1, count("This card just moved or changed."))
        still(); press("Tuesday")
        assertEquals(1, sent.size)
    }

    @Config(qualifiers = "w390dp-h1600dp-mdpi")   // the form and what stands below it
    @Test fun a_question_answered_elsewhere_does_not_move_what_the_reader_sees() {
        val part = cases[1].getValue("part").jsonObject; val id = (part["id"] as JsonPrimitive).content
        val lines = (5..30).map { reply(it, Json.parseToJsonElement("""{"type":"text","text":"line $it"}""")) }.toTypedArray()
        open(reply(4, part), *lines)
        place.following = false; rule.onNode(hasScrollToIndexAction()).performScrollToIndex(0); still()
        fun line() = rule.onNodeWithText("line 5").fetchSemanticsNode().positionInRoot.y
        val before = line()
        page.complete("""{"rev":"r","reset":false,"more":false,"messages":[{"id":40,"role":"user","origin":"companion","status":"done","client_id":"card:$id","at":"2026-12-23T10:01:00+00:00","parts":[{"type":"text","text":"Answer","answer":"Make a plan"}]}]}""")
        rule.waitUntil(5_000) { rule.waitForIdle(); count("Answered: Make a plan") == 1 }
        assertEquals(before, line(), 1f)
    }

    @Test fun a_question_whose_time_is_over_keeps_its_title() {
        val part = cases[0].getValue("part").jsonObject
        open(reply(3, JsonObject(part + ("open_until" to JsonPrimitive("2020-01-01T00:00:00+00:00")))))
        rule.onNodeWithText("When should we meet?").assertIsDisplayed(); rule.onNodeWithText("No longer open").assertIsDisplayed()
        assertEquals(0, count("Tuesday"))
    }

    // ------------------------------------------------------------------ from the web

    /** At the address of Nous itself, for which this device has a token: there it would go along first. */
    private fun show(video: Boolean, url: String) {
        graph.settings.baseUrl = "http://localhost:${web.port}"
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), graph.settings.baseUrl)); assertTrue(graph.tokenSent())
        rule.setContent { NousThemed(Themes.day) { ReplyWebMedia(ChatPart.WebMedia(video, "The estuary", url), "3/0", graph); graph.viewing?.let { Viewer(graph, it) } } }
        rule.waitForIdle(); Thread.sleep(200)
        assertEquals("nothing is asked for before the press", 0, web.requestCount)
    }
    private fun bareRequest() {
        rule.waitUntil(5_000) { rule.waitForIdle(); web.requestCount > 0 }
        val headers = web.takeRequest(5, TimeUnit.SECONDS)!!.headers
        assertEquals(setOf("host", "connection", "accept-encoding", "user-agent"), headers.names().map { it.lowercase() }.toSet())
        assertTrue(headers.none { SAMPLE_TOKEN in it.second })
    }
    private fun wait(words: String) = rule.waitUntil(5_000) { rule.waitForIdle(); count(words) > 0 }
    private fun opened() = shadowOf(app).nextStartedActivity?.takeIf { it.action == Intent.ACTION_VIEW }?.dataString
    private val away get() = MockResponse.Builder().code(302).addHeader("Location", "http://localhost:${web.port}/dashboard/v2/other").build()

    @Test fun a_picture_is_asked_for_after_the_press_without_the_token_and_opens_large() {
        val png = Buffer().also { android.graphics.Bitmap.createBitmap(300, 200, android.graphics.Bitmap.Config.ARGB_8888).compress(android.graphics.Bitmap.CompressFormat.PNG, 100, it.outputStream()) }
        web.enqueue(MockResponse.Builder().body(png).build())
        show(video = false, "http://localhost:${web.port}/dashboard/v2/tide.png")
        rule.onNodeWithText("Show picture from localhost").performClick()
        bareRequest()
        rule.waitUntil(5_000) { rule.waitForIdle(); rule.onAllNodesWithText("Show picture", substring = true).fetchSemanticsNodes().isEmpty() && try { rule.onNodeWithContentDescription("Picture: The estuary").assertIsDisplayed(); true } catch (_: AssertionError) { false } }
        rule.onNodeWithContentDescription("Picture: The estuary").performClick(); rule.waitForIdle()
        assertEquals("The estuary.png", graph.viewing!!.file.name); assertEquals("image/png", graph.viewing!!.file.type)
        rule.runOnIdle { graph.chat.forget() }
        wait("Show picture from localhost")   // the press goes with the messages
        assertEquals(1, web.requestCount)
    }

    /** What Nous itself keeps, asked for with the token like any file of the chat. */
    private fun preview(part: ChatPart.WebMedia, body: Buffer?) {
        graph.settings.baseUrl = "http://localhost:${web.port}"
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), graph.settings.baseUrl)); assertTrue(graph.tokenSent())
        web.enqueue(MockResponse.Builder().apply { if (body == null) code(404) else body(body) }.build())
        rule.setContent { NousThemed(Themes.day) { if (shown) ReplyWebMedia(part, "3/0", graph); graph.viewing?.let { Viewer(graph, it) } } }
        rule.waitUntil(5_000) { rule.waitForIdle(); web.requestCount > 0 }
        web.takeRequest(5, TimeUnit.SECONDS)!!.let { assertEquals("/companion/previews/" + (part.preview?.key ?: "youtube-Abcd1234_ef"), it.target); assertTrue(it.headers.any { h -> SAMPLE_TOKEN in h.second }) }
    }
    private fun jpeg() = Buffer().also { android.graphics.Bitmap.createBitmap(320, 180, android.graphics.Bitmap.Config.ARGB_8888).compress(android.graphics.Bitmap.CompressFormat.JPEG, 90, it.outputStream()) }
    private val film = ChatPart.WebMedia(true, "The estuary", "https://youtu.be/Abcd1234_ef?t=9")
    private val stored = ChatPart.WebMedia(false, "The estuary", "https://images.example.org/tide.jpg", ChatPart.Preview("picture-" + "b".repeat(32), 320, 180))

    @Test fun a_video_shows_the_picture_that_nous_has_and_plays_after_the_press() {
        preview(film, jpeg())
        val key = "youtube-Abcd1234_ef"
        rule.waitUntil(5_000) { rule.waitForIdle(); File(app.cacheDir, "chat-files/$key").exists() }
        val button = rule.onNodeWithContentDescription("Play video from YouTube: The estuary")
        button.assertIsDisplayed(); assertEquals("its picture takes the place of the words", 0, count("Play video from YouTube")); assertNull(graph.watching)
        button.performClick()
        rule.runOnIdle { assertEquals("https://www.youtube-nocookie.com/embed/Abcd1234_ef", graph.watching!!.page.player); assertEquals("The estuary", graph.watching!!.title) }
        assertEquals(1, web.requestCount)
    }

    @Test fun a_video_without_a_picture_keeps_its_button_and_nous_is_not_asked_again() {
        preview(film, null); wait("Play video from YouTube")
        rule.runOnIdle { shown = false }; rule.waitForIdle(); rule.runOnIdle { shown = true }; rule.waitForIdle()
        rule.onNodeWithText("Play video from YouTube").performClick()
        rule.runOnIdle { assertEquals("Abcd1234_ef", graph.watching!!.page.player.substringAfterLast('/')) }
        assertEquals(1, web.requestCount)
    }

    @Test fun a_card_asks_for_the_picture_of_a_video_once_it_is_in_view() {
        graph.settings.baseUrl = "http://localhost:${web.port}"
        val asked = CopyOnWriteArrayList<String>()
        web.dispatcher = object : mockwebserver3.Dispatcher() {
            override fun dispatch(request: mockwebserver3.RecordedRequest) = MockResponse.Builder().body(jpeg()).build().also { asked += request.target.substringAfterLast('/') }
        }
        val films = (10..29).joinToString("") { """,{"id":"f$it","component":"Video","title":"Film $it","url":{"path":"/f$it"}}""" }
        fun receive(envelope: String) = graph.store.apply(null, Json.parseToJsonElement(envelope).jsonObject)
        receive("""{"createSurface":{"surfaceId":"nous:chat:micro_app:1","catalogId":"c","dataModel":{${(10..29).joinToString { """"f$it":"https://youtu.be/Coast${it}abcd"""" }}},
            "components":[{"id":"root","component":"Column","children":[${(10..29).joinToString { "\"f$it\"" }}]}$films]}}""")
        graph.store.connection = us.fatykhov.nous.companion.core.Connection.LIVE
        rule.setContent { NousThemed(Themes.day) { SurfaceScreen(graph, "nous:chat:micro_app:1") { } } }
        rule.waitUntil(5_000) { rule.waitForIdle(); "youtube-Coast10abcd" in asked }
        rule.waitForIdle(); assertTrue("only what is in view: $asked", asked.size < 8)
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"nous:chat:micro_app:1","path":"/f10","value":"https://vimeo.com/1234567"}}""") }
        rule.waitUntil(5_000) { rule.waitForIdle(); "vimeo-1234567" in asked }
        rule.onNodeWithContentDescription("Play video from YouTube: Film 29").performScrollTo()
        rule.waitUntil(5_000) { rule.waitForIdle(); "youtube-Coast29abcd" in asked }
        assertEquals("each once", asked.toSet().size, asked.size)
    }

    @Test fun a_picture_that_did_not_come_is_asked_for_again_when_nous_is_back() {
        preview(film, null); wait("Play video from YouTube")
        web.enqueue(MockResponse.Builder().body(jpeg()).build())
        rule.runOnIdle { graph.withoutPreview.clear() }
        rule.waitUntil(5_000) { rule.waitForIdle(); web.requestCount == 2 && count("Play video from YouTube") == 0 }
        rule.onNodeWithContentDescription("Play video from YouTube: The estuary").assertIsDisplayed()
    }

    @Test fun a_picture_that_nous_keeps_stands_there_without_a_press_and_opens_large() {
        preview(stored, jpeg())
        rule.onNodeWithText("Open images.example.org").assertIsDisplayed().performClick(); assertEquals(stored.url, opened())
        rule.onNodeWithContentDescription("Picture: The estuary").assertIsDisplayed().performClick(); rule.waitForIdle()
        assertEquals("The estuary.jpg", graph.viewing!!.file.name); assertEquals(stored.preview!!.key, graph.viewing!!.file.source.key)
        assertEquals(1, web.requestCount)
    }

    @Test fun a_picture_that_nous_no_longer_has_waits_for_the_press() {
        preview(stored, null); wait("Show picture from images.example.org")
        assertEquals(1, web.requestCount)
    }

    @Test fun a_picture_that_leads_elsewhere_is_not_followed() {
        web.enqueue(away)
        show(video = false, "http://localhost:${web.port}/dashboard/v2/tide.png")
        rule.onNodeWithText("Show picture from localhost").performClick()
        bareRequest(); wait("Open localhost")
        assertEquals(1, web.requestCount)
        rule.onNodeWithText("Open localhost").performClick()
        assertEquals("http://localhost:${web.port}/dashboard/v2/tide.png", opened())
    }

    @Test fun a_video_is_asked_for_after_the_press_without_the_token_and_not_followed_elsewhere() {
        web.enqueue(away)
        show(video = true, "http://localhost:${web.port}/dashboard/v2/tide.mp4")
        rule.onNodeWithText("Play video from localhost").performClick()
        bareRequest(); wait("Open localhost")
        assertEquals(1, web.requestCount)
    }

    @Test fun every_shared_address_names_what_its_button_contacts() {
        val words = Json.parseToJsonElement(File("../../tests/fixtures/chat/web-media.json").readText()).jsonArray.map { it.jsonObject }
        val items = words.map { it.getValue("part").jsonObject }.map { ChatPart.WebMedia(it["kind"] == JsonPrimitive("video"), (it["title"] as JsonPrimitive).content, (it["url"] as JsonPrimitive).content) }
        var one by mutableStateOf(items[0])
        rule.setContent { NousThemed(Themes.day) { ReplyWebMedia(one, "3/0", graph) } }
        for ((media, case) in items zip words) {
            val host = (case.getValue("host") as JsonPrimitive).contentOrNull
            val site = mapOf("www.youtube-nocookie.com" to "YouTube", "player.vimeo.com" to "Vimeo")[host]
            val button = if (host == null) "Open video.example.org" else if (media.video) "Play video from ${site ?: host}" else "Show picture from $host"
            rule.runOnIdle { one = media }; rule.waitForIdle()
            rule.onNodeWithText(media.title).assertIsDisplayed()
            if (site != null) wait(button)   // Nous cannot be reached here, so its picture gives way
            rule.onNodeWithText(button).assertIsDisplayed()
            if (host == null) { rule.onNodeWithText(button).performClick(); assertEquals(media.url, opened()) }
            if (site != null) {
                assertNull(graph.watching); rule.onNodeWithText(button).performClick()
                rule.runOnIdle { assertEquals(case.getValue("src"), JsonPrimitive(graph.watching!!.page.player)); graph.watching = null }
            }
        }
        rule.runOnIdle { one = ChatPart.WebMedia(false, "Odd", "https://me:pw@a.example/b.png") }; rule.waitForIdle()
        rule.onNodeWithText("Cannot be shown here.").assertIsDisplayed(); assertNull(opened())
    }
}
