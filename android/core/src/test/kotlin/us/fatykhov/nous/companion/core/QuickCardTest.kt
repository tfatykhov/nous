@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import org.junit.Rule
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** Small questions in a reply: the shared cases of the server and the web, what goes out with a press, and how a question ends. */
class QuickCardTest {
    @get:Rule val folder = TemporaryFolder()
    private val cases = Json.parseToJsonElement(File(RepoFiles.chatCases, "cards.json").readText()).jsonArray.map { it.jsonObject }
    private val JsonObject.message get() = getValue("request").jsonObject.getValue("card").jsonObject.getValue("message").jsonPrimitive.long
    private val JsonObject.filled get() = getValue("request").jsonObject.getValue("card").jsonObject.getValue("values").jsonObject
    private fun json(s: String) = Json.parseToJsonElement(s) as JsonObject

    /** Each read gets the next page, and then waits; each answer to a card gets the next of [answers], null is a lost one. */
    private inner class Server {
        val pages = ArrayDeque<String>(); val answers = ArrayDeque<Http.Response?>(); var silent = false; var ended = 0; val sent = mutableListOf<JsonElement>(); val elsewhere = mutableListOf<String>()
        val http = object : Http {
            override suspend fun get(path: String) = Http.Response(200, pages.removeFirstOrNull() ?: awaitCancellation(), emptyMap())
            override suspend fun postJson(path: String, body: String): Http.Response {
                if (path != "/conversation/messages") { elsewhere += path; awaitCancellation() }
                sent += Json.parseToJsonElement(body)
                return (answers.removeFirstOrNull() ?: if (silent) try { awaitCancellation() } finally { ended++ } else throw IOException("lost"))
            }
            override suspend fun putJson(path: String, body: String) = awaitCancellation()
            override suspend fun delete(path: String) = awaitCancellation()
            override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = awaitCancellation()
        }
        fun refuse(status: Int, code: String) { answers += Http.Response(status, """{"error":{"code":"$code","message":"Words for $code."}}""", emptyMap()) }
        fun take() { answers += Http.Response(202, """{"id":9}""", emptyMap()) }
    }
    private fun page(vararg messages: String) = """{"rev":"r","reset":false,"more":false,"messages":[${messages.joinToString()}]}"""
    private fun reply(id: Long, part: JsonElement) = """{"id":$id,"role":"assistant","origin":"companion","status":"done","at":"2026-12-23T10:00:00+00:00","parts":[$part]}"""
    private fun yours(id: Long, card: String, button: String) = """{"id":$id,"role":"user","origin":"companion","status":"done","client_id":"card:$card","at":"2026-12-23T10:01:00+00:00","parts":[{"type":"text","text":"Answer","answer":"$button"}]}"""
    private fun JsonObject.with(vararg more: Pair<String, JsonElement>) = JsonObject(this + more)

    private fun TestScope.chat(server: Server, now: () -> Long = { 0 }) =
        Chat(server.http, File(folder.root, "chat.json"), backgroundScope, StandardTestDispatcher(testScheduler), now, { true }).also { it.onScreen(true); runCurrent() }
    private fun Chat.card(at: Int = 0) = (messages[at].parts.single() as ChatPart.Card).card
    private val Chat.ended get() = card().run { state to answer }

    private fun TestScope.read(server: Server, chat: Chat, page: String) { server.pages += page; chat.retry(); runCurrent() }

    @Test fun every_shared_question_is_filled_in_and_sent_as_the_server_takes_it() = runTest {
        for (case in cases) {
            val server = Server().apply { pages += page(reply(case.message, case.getValue("part"))); take() }
            val chat = chat(server); val card = chat.card()
            val part = case.getValue("part").jsonObject
            assertEquals(part["title"]!!.stringOrNull, card.title); assertEquals(part["text"]?.stringOrNull, card.text)
            assertEquals(part["fields"]!!.jsonArray.map { it.jsonObject["label"]!!.stringOrNull }, card.fields.map { it.label })
            chat.draft = "half a thought"
            for ((field, value) in case.filled) chat.fill(card, field, value)
            chat.answer(case.message, card, card.buttons[0]); runCurrent()
            assertEquals(listOf(case.getValue("request")), server.sent)
            assertEquals("answered" to card.buttons[0].label, chat.ended)
            assertEquals(emptyList(), server.elsewhere); assertEquals("half a thought", chat.draft); assertTrue(chat.entries.isEmpty())
        }
    }

    @Test fun a_form_begins_with_what_the_server_gave_and_names_what_is_missing() {
        val card = QuickCard.of(cases[1].getValue("part").jsonObject)!!
        assertEquals(mapOf("f1" to JsonPrimitive("River park"), "f2" to JsonPrimitive(""), "f3" to JsonPrimitive(1), "f4" to JsonArray(listOf(JsonPrimitive(0)))), card.start)
        assertEquals(setOf("f2"), card.missing(card.start))
        fun wrong(field: String, value: JsonElement) = field in card.missing(cases[1].filled + (field to value))
        assertEquals(emptySet(), card.missing(cases[1].filled))
        for (bad in listOf("", "  ", "a\nb", "x".repeat(201))) assertTrue(wrong("f1", JsonPrimitive(bad)), bad)
        for (bad in listOf("", "2035-6-1", "2035-02-30", "tomorrow")) assertTrue(wrong("f2", JsonPrimitive(bad)), bad)
        for (bad in listOf(JsonNull, JsonPrimitive(3), JsonPrimitive("0"))) assertTrue(wrong("f3", bad), "$bad")
        assertTrue(!wrong("f4", JsonArray(emptyList())), "no tick is an answer too")
        val bare = QuickCard.of(json("""{"id":"c","title":"T","fields":[{"id":"a","kind":"choice","label":"A","options":["x","y"],"start":7},{"id":"b","kind":"ticks","label":"B","options":["x"]}],"buttons":[{"id":"b1","label":"Go"}],"open_until":"2035-06-04T12:00:00+00:00","state":"open"}"""))!!
        assertEquals(mapOf("a" to JsonNull, "b" to JsonArray(emptyList())), bare.start)
    }

    @Test fun a_field_takes_one_line_of_200_characters() {
        assertEquals("a b c", QuickCard.line("a\nb\tc"))
        assertEquals("😀".repeat(200), QuickCard.line("😀".repeat(201)))
        val full = "a".repeat(100) + "b".repeat(95)
        assertEquals("a".repeat(100) + "12345" + "b".repeat(95), QuickCard.line("a".repeat(100) + "1234567" + "b".repeat(95), full), "what was there stays whole")
    }

    @Test fun a_question_that_cannot_be_read_needs_a_newer_app() {
        val part = cases[1].getValue("part").jsonObject
        fun of(o: JsonObject) = part(o, null, growing = false)
        assertTrue(of(part) is ChatPart.Card)
        val newer = JsonArray(listOf(json("""{"id":"f1","kind":"slider","label":"How much"}""")))
        for (odd in listOf(part.with("fields" to newer), part.with("buttons" to JsonArray(emptyList())), part.with("open_until" to JsonPrimitive("soon")), JsonObject(part - "id")))
            assertEquals(ChatPart.Unknown("card"), of(odd))
    }

    @Test fun a_press_that_was_not_taken_keeps_the_form_and_can_be_made_again() = runTest {
        val case = cases[1]; val server = Server().apply { pages += page(reply(4, case.getValue("part"))) }
        val chat = chat(server); val card = chat.card(); val button = card.buttons[1]
        chat.answer(4, card, button); runCurrent()
        assertEquals(emptyList(), server.sent, "a date is missing"); assertEquals(setOf("f2"), chat.form(card).missing)
        for ((field, value) in case.filled) chat.fill(card, field, value)
        assertEquals(emptySet(), chat.form(card).missing)
        server.refuse(429, "BUSY"); server.refuse(404, "NO_CARD"); server.answers += Http.Response(503, "", emptyMap()); server.answers += null
        val notes = List(4) { chat.answer(4, card, button); runCurrent(); assertEquals(case.filled.toMap(), chat.form(card).values); assertNull(chat.form(card).sending); chat.form(card).note }
        assertEquals(listOf("Words for BUSY.", "Words for NO_CARD.", "No answer from Nous. Try again.", "No answer from Nous. Try again."), notes)
        assertEquals(ChatState.LIVE, chat.state)
        server.take(); chat.answer(4, card, button); runCurrent()
        assertEquals(1, server.sent.toSet().size); assertEquals("answered" to button.label, chat.ended)
    }

    @Test fun only_one_answer_is_on_its_way() = runTest {
        val server = Server().apply { pages += page(reply(3, cases[0].getValue("part"))); take(); take() }
        val chat = chat(server); val card = chat.card()
        chat.answer(3, card, card.buttons[0]); chat.answer(3, card, card.buttons[1]); chat.fill(card, "f1", JsonNull); runCurrent()
        chat.answer(3, chat.card(), card.buttons[1]); runCurrent()
        assertEquals(1, server.sent.size); assertEquals("answered" to "Tuesday", chat.ended)
    }

    @Test fun the_server_says_how_a_question_has_ended() = runTest {
        for ((code, state) in listOf("CARD_ANSWERED" to "answered", "CARD_CLOSED" to "closed")) {
            val server = Server().apply { pages += page(reply(3, cases[0].getValue("part"))); refuse(409, code) }
            val chat = chat(server); val card = chat.card()
            chat.answer(3, card, card.buttons[0]); runCurrent()
            assertEquals(state to null, chat.ended)
        }
    }

    @Test fun an_answer_from_elsewhere_ends_it_and_nothing_opens_it_again() = runTest {
        val part = cases[0].getValue("part").jsonObject; val id = part["id"]!!.stringOrNull!!
        val server = Server().apply { pages += page(reply(3, part)) }
        val chat = chat(server)
        read(server, chat, page(yours(5, id, "Thursday")))
        assertEquals("answered" to "Thursday", chat.ended, "the read brought only the owner's message")
        val held = chat.messages[0]
        read(server, chat, page(reply(3, part)))
        assertTrue(held === chat.messages[0], "an older read calls it open, and nothing is drawn again")
        read(server, chat, page(reply(3, part.with("state" to JsonPrimitive("closed")))))
        assertEquals("answered" to "Thursday", chat.ended, "an answer is more than the end of its time")
    }

    @Test fun after_its_time_nothing_is_sent() = runTest {
        var now = 0L
        val server = Server().apply { pages += page(reply(3, cases[0].getValue("part"))) }
        val chat = chat(server) { now }; val card = chat.card()
        chat.fill(card, "f1", JsonNull); assertTrue(chat.filling)
        now = card.openUntil
        assertEquals(false, chat.filling)
        assertEquals(listOf(true, false), listOf(card.open(now - 1), card.open(now)))
        chat.answer(3, card, card.buttons[0]); runCurrent()
        assertEquals(emptyList(), server.sent)
    }

    @Test fun with_the_pairing_goes_what_was_filled_in() = runTest {
        val server = Server().apply { pages += page(reply(4, cases[1].getValue("part"))); take() }
        val chat = chat(server); val card = chat.card()
        chat.fill(card, "f1", JsonPrimitive("Lake park")); assertTrue(chat.filling)
        for ((field, value) in cases[1].filled) chat.fill(card, field, value)
        chat.answer(4, card, card.buttons[0]); chat.forget(); runCurrent()
        assertEquals(false, chat.filling); assertEquals(card.start, chat.form(card).values)
    }

    @Test fun the_end_of_the_pairing_ends_an_answer_on_its_way() = runTest {
        val server = Server().apply { pages += page(reply(3, cases[0].getValue("part"))); silent = true }
        val chat = chat(server); val card = chat.card()
        chat.answer(3, card, card.buttons[0]); runCurrent()
        assertTrue(chat.answering)
        chat.forget(); runCurrent()
        assertEquals(1, server.ended); assertEquals(false, chat.answering); assertEquals(0, chat.answeredAt)
    }

    @Test fun an_answer_waits_while_a_new_chat_is_on_its_way() = runTest {
        val server = Server().apply { pages += page(reply(3, cases[0].getValue("part"))); silent = true }
        val chat = chat(server); val card = chat.card()
        chat.newChat(); runCurrent()
        assertEquals(1, server.elsewhere.size); assertEquals(false, chat.takesAnswers)
        chat.answer(3, card, card.buttons[0]); runCurrent()
        assertEquals(emptyList(), server.sent)
    }

    @Test fun every_shared_picture_and_video_is_read() {
        for (case in Json.parseToJsonElement(File(RepoFiles.chatCases, "web-media.json").readText()).jsonArray.map { it.jsonObject }) {
            val o = case.getValue("part").jsonObject
            assertEquals(ChatPart.WebMedia(o["kind"]!!.stringOrNull == "video", o["title"]!!.stringOrNull!!, o["url"]!!.stringOrNull!!), part(o, null, growing = false))
            assertEquals(ChatPart.Unknown("web_media"), part(o.with("kind" to JsonPrimitive("sound")), null, growing = false))
        }
    }

    @Test fun a_preview_counts_with_a_key_of_nous_and_a_size_only() {
        fun read(preview: String, kind: String = "picture") = (part(Json.parseToJsonElement("""{"type":"web_media","kind":"$kind","title":"a","url":"https://a.b/c.jpg","preview":$preview}""").jsonObject, null, growing = false) as ChatPart.WebMedia).preview
        val key = "picture-" + "b".repeat(32); val good = """{"key":"$key","width":640,"height":480}"""
        assertEquals(ChatPart.Preview(key, 640, 480), read(good)); assertEquals(null, read(good, "video"))
        for (odd in listOf("true", "null", "{}", """{"key":"../bad","width":640,"height":480}""", """{"key":"$key/x","width":640,"height":480}""", """{"key":"youtube-Abcd1234_ef","width":640,"height":480}""",
            """{"key":"$key","width":0,"height":480}""", """{"key":"$key","width":640,"height":1569}""", """{"key":"$key","width":640}""", """{"key":"$key","width":64.5,"height":480}""")) assertEquals(null, read(odd), odd)
    }
}
