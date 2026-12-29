@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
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
import kotlin.test.assertFalse
import kotlin.test.assertNotEquals
import kotlin.test.assertNull
import kotlin.test.assertSame
import kotlin.test.assertTrue

/**
 * Answers each request with its next scripted answer; null is a lost one. A request without an
 * answer waits until [answer] brings one, as a read does while there is no news.
 */
private class ChatServer(vararg answers: Pair<String, Http.Response?>) {
    private val left = MutableStateFlow(answers.asList())
    val http = ScriptedHttp { method, path ->
        val request = asked("$method $path")
        val next = left.first { all -> all.any { it.first == request } }.first { it.first == request }
        left.value -= next
        next.second ?: throw IOException("connection lost")
    }
    val log: List<String> get() = http.log.map(::asked)
    /** Every read asks for tables and charts, so that is checked here once and left out. */
    private fun asked(line: String) = if (!line.startsWith(LIST)) line else line.dropLast(75).also { assertTrue(line == "$it?tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1" || line == "$it&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1", line) }
    /** What was sent, each as its text (null for a New chat) and its client_id. */
    val sent get() = http.bodies.map { Json.parseToJsonElement(it).jsonObject }.map { it["text"]?.stringOrNull to it["client_id"]?.stringOrNull }
    fun answer(request: String, with: Http.Response?) { left.value += request to with }
}

private const val LIST = "GET /conversation/messages"
private const val SEND = "POST /conversation/messages"
private const val NEW = "POST /conversation/new"
private fun stopOf(id: Long) = "POST /conversation/messages/$id/stop"

private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())
private fun error(status: Int, code: String) = res(status, """{"error":{"code":"$code","message":"Words for $code."}}""")

/** A file of `src/test/resources/chat`: answers in the format of docs/reference/companion-chat.md. */
private fun sample(name: String): String = ChatTest::class.java.getResource("/chat/$name.json")!!.readText()
private fun messagesOf(name: String): List<JsonElement> = Json.parseToJsonElement(sample(name)).jsonObject["messages"]!!.jsonArray
private fun page(name: String) = res(200, sample(name))
private fun page(messages: List<JsonElement>, rev: String, more: Boolean) =
    res(200, """{"rev":"$rev","reset":false,"more":$more,"messages":${JsonArray(messages)}}""")
private fun reset(name: String) = res(200, sample(name).replace("\"reset\": false", "\"reset\": true"))
private val JsonElement.id get() = jsonObject["id"]!!.jsonPrimitive.long

private val Chat.ids get() = messages.map { it.id }
private fun Chat.send(text: String) { draft = text; send() }
private fun accepted(reply: Long) = res(202, """{"id":$reply}""")
private val newAccepted = res(202, """{"ok":true}""")

class ChatTest {
    @get:Rule val folder = TemporaryFolder()
    private val file get() = File(folder.root, "chat.json")

    private fun TestScope.chat(server: ChatServer, token: Boolean = true, file: File = this@ChatTest.file) =
        Chat(server.http, file, backgroundScope, StandardTestDispatcher(testScheduler), { currentTime }, { token })

    /** One conversation: each request with the sample that answers it. */
    private val story = listOf(
        LIST to "first-page",
        "$LIST?after=102&seen=k7-31" to "growing-1",
        "$LIST?after=103&seen=k7-32" to "growing-2",
        "$LIST?after=103&seen=k7-33" to "growing-3",
        "$LIST?after=104&seen=k7-34" to "app-1-building",
        "$LIST?after=105&seen=k7-36" to "nothing-new-while-running",
        "$LIST?after=105&seen=k7-36" to "app-2-finished",
        "$LIST?after=106&seen=k7-37" to "sent-2-comes-back",
        "$LIST?after=107&seen=k7-39" to "missed-1",
        "$LIST?after=157" to "missed-2",
        "$LIST?after=207" to "missed-3",
        "$LIST?after=218&seen=k7-152" to "nothing-new",
        "$LIST?after=218&seen=k7-152" to "new-chat-1-tapped",
        "$LIST?after=219&seen=k7-155" to "new-chat-2-both-running",
        "$LIST?after=219&seen=k7-158" to "new-chat-3-newer-done",
        "$LIST?after=219&seen=k7-159" to "new-chat-4-older-done",
        "$LIST?after=223&seen=k7-160" to "waiting",
        "$LIST?after=224&seen=k7-165" to "crashed",
        "$LIST?after=227&seen=m2-1" to "failed",
    )

    @Test fun the_story_pages_end_with_the_servers_list() = runTest {
        val (first, then) = story.take(7) to story.drop(7)
        val server = ChatServer(*first.map { (request, name) -> request to page(name) }.toTypedArray())
        val chat = chat(server)
        chat.onScreen(true); advanceTimeBy(300); runCurrent()   // an answer without news has a short pause after it
        chat.send("Yes, please."); runCurrent()
        server.answer(SEND, res(202, sample("sent-1-accepted"))); runCurrent()
        assertEquals(108L, chat.entries.single().replyId)
        for ((request, name) in then) server.answer(request, page(name))
        advanceTimeBy(300); runCurrent()

        assertEquals(first.map { it.first } + then.first().first + SEND + then.drop(1).map { it.first } + "$LIST?after=229&seen=m2-4", server.log)
        assertEquals(emptyList(), chat.entries)
        assertEquals((101L..229L).toList(), chat.ids)
        // The server's list is the last state it sent of each message; read in one page it must be the same list.
        val last = story.flatMap { (_, name) -> messagesOf(name) }.associateBy { it.id }
        val whole = chat(ChatServer(LIST to page(last.toSortedMap().values.toList(), "r", more = false)))
        whole.onScreen(true); runCurrent()
        assertEquals(whole.messages, chat.messages)
        assertEquals(ChatState.LIVE, chat.state)

        // Opened anew in the middle of it, with the older pages loaded, it ends with the same list.
        val rest = story.dropWhile { it.second != "new-chat-1-tapped" }
        val reopened = ChatServer(LIST to page("reopened"), "$LIST?before=169" to page("older-1"), "$LIST?before=119" to page("older-2"))
        val again = chat(reopened)
        again.onScreen(true); runCurrent()
        repeat(3) { again.loadOlder(); runCurrent() }
        assertFalse(again.hasOlder)
        for ((request, name) in rest) reopened.answer(request, page(name))
        runCurrent()
        assertEquals(
            listOf(LIST, rest.first().first, "$LIST?before=169", "$LIST?before=119") + rest.drop(1).map { it.first } + "$LIST?after=229&seen=m2-4",
            reopened.log,
        )
        assertEquals(chat.ids, again.ids)
        // But for the card in 106: its state is as it was when the message was read, and it was closed since.
        assertEquals(listOf(106L), chat.messages.zip(again.messages).filter { (first, second) -> first != second }.map { it.first.id })
    }

    @Test fun an_empty_chat_is_read_on_from_zero() = runTest {
        val server = ChatServer(LIST to page("empty-chat-1-opened"))
        chat(server).onScreen(true); runCurrent()
        assertEquals(listOf(LIST, "$LIST?after=0&seen=k7-0"), server.log)
    }

    @Test fun a_lost_first_read_is_tried_again() = runTest {
        val pauses = listOf(1, 2, 4, 8, 16, 30, 30)
        val server = ChatServer(*Array(pauses.size) { LIST to null }, LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        for ((n, seconds) in pauses.withIndex()) {
            assertEquals(ChatState.NOT_CONNECTED, chat.state)
            assertEquals(currentTime, chat.checkedAt)
            advanceTimeBy(seconds * 1000L)
            assertEquals(n + 1, server.log.size, "nothing before $seconds s are over")
            runCurrent()
        }
        assertEquals(List(pauses.size + 1) { LIST }, server.log.take(pauses.size + 1))
        assertEquals(ChatState.LIVE, chat.state)
        assertEquals(listOf(101L, 102L), chat.ids)

        // The good page starts the pauses from the beginning.
        server.answer("$LIST?after=102&seen=k7-31", null); runCurrent()
        assertEquals(ChatState.NOT_CONNECTED, chat.state)
        val before = server.log.size
        advanceTimeBy(1000); runCurrent()
        assertEquals(before + 1, server.log.size)
    }

    @Test fun a_page_that_cannot_be_read_as_a_whole_is_not_taken() = runTest {
        val oneBroken = res(200, sample("growing-1").replace("\"id\": 104", "\"id\": null"))
        for (broken in listOf(oneBroken, page(emptyList(), "k7-32", more = true))) {
            val chat = chat(ChatServer(LIST to page("first-page"), "$LIST?after=102&seen=k7-31" to broken))
            chat.onScreen(true); runCurrent()
            assertEquals(ChatState.NOT_CONNECTED, chat.state)
            assertEquals(listOf(101L, 102L), chat.ids)
        }
    }

    @Test fun unknown_role_status_and_part_survive() = runTest {
        val server = ChatServer(LIST to res(200, """{"rev":"r 1&x","reset":false,"more":false,"later":1,"messages":[
            {"id":9,"role":"result","origin":"watch","status":"paused","reply_to":null,"client_id":null,"session":null,"later":{},
             "at":"2026-01-05T09:00:00+00:00","activity":{"state":"dreaming"},
             "parts":[{"type":"clip","url":"u"},{"type":"text","text":"Found."},{"type":"surface","surface_id":"s","title":"","kind":"poll"},
                {"type":"chart","chart":{"kind":"figures","title":"Week","items":[{"label":"Fired","value":"42"}]}},{"type":"chart","chart":{"kind":"pie","title":"Week"}}]}]}"""))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val parts = listOf(ChatPart.Unknown("clip"), ChatPart.Text("Found.", Markdown.parse("Found.")), ChatPart.Surface("s", "", "poll", "open", null),
            ChatPart.Chart(ChatChart.Figures("Week", listOf(ChatChart.Item("Fired", "42", "", "")))), ChatPart.Unknown("chart"))
        assertEquals(listOf(ChatMessage(9, "result", "watch", "paused", null, null, null, "2026-01-05T09:00:00+00:00", "dreaming", parts)), chat.messages)
        // An unknown status counts as finished, and `rev` is given back as it came.
        assertEquals("$LIST?after=9&seen=r%201%26x", server.log.last())
    }

    @Test fun reset_drops_what_is_held_and_takes_the_page() = runTest {
        val server = ChatServer(LIST to page("first-page"), "$LIST?after=102&seen=k7-31" to reset("reopened"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals((169L..218L).toList(), chat.ids)
        // `more` means older messages here, so nothing is read on.
        assertEquals(listOf(LIST, "$LIST?after=102&seen=k7-31", "$LIST?after=218&seen=k7-152"), server.log)
    }

    @Test fun an_approved_page_takes_the_place_of_its_approval_in_a_reply_that_was_finished() = runTest {
        fun reply(rev: String, reset: Boolean, id: String, title: String, kind: String) = res(200, """{"rev":"$rev","reset":$reset,"more":false,"messages":[
            {"id":11,"role":"user","origin":"companion","status":"done","at":"2030-01-02T10:00:00Z","parts":[{"type":"text","text":"Show me the garden."}]},
            {"id":12,"role":"assistant","origin":"companion","status":"done","at":"2030-01-02T10:00:01Z","parts":[{"type":"text","text":"Here it is."},{"type":"surface","surface_id":"$id","title":"$title","kind":"$kind"}]}]}""")
        val server = ChatServer(LIST to reply("k1-4", false, "a:nous:approval:1", "Open page", "approval"), "$LIST?after=12&seen=k1-4" to reply("k1-5:1", true, "a:nous:page:2", "Garden", "page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals(listOf(11L, 12L), chat.ids)
        assertEquals(listOf("a:nous:page:2" to "page"), chat.messages.last().parts.filterIsInstance<ChatPart.Surface>().map { it.surfaceId to it.kind })
        assertEquals("$LIST?after=12&seen=k1-5%3A1", server.log.last())
    }

    @Test fun reading_on_cut_off_is_taken_up_where_it_stopped() = runTest {
        val requests = listOf(
            LIST to page("sent-2-comes-back"),
            "$LIST?after=107&seen=k7-39" to page("missed-1"),
            "$LIST?after=157" to null,
            "$LIST?after=157" to page("missed-2"),
            // Changes that came in between the pages: they are read next, with the `rev` of the first page.
            "$LIST?after=207" to res(200, sample("missed-3").replace("k7-152", "k7-155")),
        )
        val server = ChatServer(*requests.toTypedArray())
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals((107L..157L).toList(), chat.ids)
        advanceTimeBy(1000); runCurrent()
        assertEquals(requests.map { it.first } + "$LIST?after=218&seen=k7-152", server.log)
        assertEquals((107L..218L).toList(), chat.ids)
    }

    @Test fun each_answer_has_its_state() = runTest {
        val read = "$LIST?after=102&seen=k7-31"
        fun answered(answer: Http.Response, token: Boolean): Pair<ChatServer, Chat> {
            val server = ChatServer(LIST to page("first-page"), read to answer)
            val chat = chat(server, token)
            chat.onScreen(true); runCurrent()
            return server to chat
        }
        val login = "<html><body>Sign in</body></html>"

        val proof = error(403, "OWNER_PROOF_REQUIRED")
        for (answer in listOf(error(503, "NOT_READ"), res(503, login), res(500, ""), res(400, ""), res(200, "{}"), proof, res(404, "Not Found"), res(405, ""))) {
            val (server, chat) = answered(answer, token = true)
            assertEquals(ChatState.NOT_CONNECTED to listOf(101L, 102L), chat.state to chat.ids, "${answer.status} ${answer.body}")
            assertEquals(answer === proof, chat.unchecked, "${answer.status} ${answer.body}")
            advanceTimeBy(1000); runCurrent()
            assertEquals(listOf(LIST, read, "$LIST?after=102"), server.log, "is asked again, and this time without waiting for news")
        }

        val ends = listOf(
            Triple(error(404, "CHAT_OFF"), true, ChatState.OFF),
            Triple(res(401, ""), true, ChatState.SIGN_IN),
            Triple(res(302, ""), true, ChatState.SIGN_IN),
            Triple(res(200, login), true, ChatState.SIGN_IN),
            Triple(res(403, """{"error":"forbidden"}"""), false, ChatState.SIGN_IN),
            Triple(res(403, """{"error":"forbidden"}"""), true, ChatState.NOT_ALLOWED),
            Triple(error(403, "DEVICE_CHAT_NOT_ALLOWED"), true, ChatState.NOT_ALLOWED),
            Triple(error(403, "OWNER_PROOF_REQUIRED"), false, ChatState.NOT_PAIRED),
            Triple(error(403, "DEVICE_TOKEN_REJECTED"), true, ChatState.NOT_PAIRED),
        )
        for ((answer, token, state) in ends) {
            val case = "${answer.status} ${answer.body}, token $token"
            val (server, chat) = answered(answer, token)
            assertEquals(state, chat.state, case)
            assertEquals(if (state == ChatState.NOT_ALLOWED) emptyList() else listOf(101L, 102L), chat.ids, case)
            assertEquals(Regex("Words for [A-Z_]+\\.").find(answer.body)?.value, chat.reason, case)
            advanceTimeBy(3_600_000); runCurrent()
            assertEquals(listOf(LIST, read), server.log, "$case ends the reading")
            chat.onScreen(false); chat.onScreen(true); runCurrent()
            assertEquals(3, server.log.size, "$case, on screen again")
            assertFalse("seen" in server.log.last(), "$case, on screen again without seen")
            chat.retry(); runCurrent()
            assertEquals(4, server.log.size, "$case, tried again")
        }
    }

    @Test fun a_refusal_of_another_request_counts_at_once_also_off_the_screen() = runTest {
        for ((answer, state) in listOf(
            error(403, "DEVICE_CHAT_NOT_ALLOWED") to ChatState.NOT_ALLOWED, error(404, "CHAT_OFF") to ChatState.OFF, res(401, "") to ChatState.SIGN_IN,
            error(403, "DEVICE_TOKEN_REJECTED") to ChatState.NOT_PAIRED, res(403, """{"detail":"CHAT_OFF"}""") to ChatState.LIVE, error(403, "CHAT_OFF") to ChatState.LIVE, res(200, "<html></html>") to ChatState.LIVE,
            res(404, "Not Found") to ChatState.LIVE, res(400, "") to ChatState.LIVE, res(503, "") to ChatState.LIVE,
        )) {
            val chat = chat(ChatServer(LIST to page("first-page")), token = true)
            chat.onScreen(true); runCurrent(); chat.onScreen(false)
            val asked = launch { coroutineContext[Job]!!.cancel(); chat.heard(answer) }   // what asked is left just then
            asked.join()
            assertEquals(state, chat.state, "${answer.status} ${answer.body}")
        }
        val both = chat(ChatServer(LIST to page("first-page")), token = true)
        both.onScreen(true); runCurrent(); both.onScreen(false)
        val states = mutableSetOf<ChatState>(); both.onChange { states += both.state }
        launch { both.heard(error(403, "OWNER_PROOF_REQUIRED")) }; launch { both.heard(res(401, "")) }; runCurrent()
        assertEquals(setOf(ChatState.SIGN_IN), states, "of two answers at once, the one without a check of the proof closes nothing")
        val chat = chat(ChatServer())
        chat.heard(res(404, "Not Found"))
        assertEquals(ChatState.LOADING, chat.state, "before a page it may only not know the request")
        chat.heard(error(404, "CHAT_OFF"))
        assertEquals(ChatState.OFF, chat.state)
    }

    @Test fun leaving_the_screen_starts_no_read() = runTest {
        val waiting = "$LIST?after=102&seen=k7-31"
        val server = ChatServer(LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        // The answer comes in at the moment of leaving: it is dropped, and no read follows it.
        server.answer(waiting, page("growing-1")); chat.onScreen(false)
        advanceTimeBy(60_000); runCurrent()
        assertEquals(listOf(LIST, waiting), server.log)
        assertEquals(listOf(101L, 102L), chat.ids)
        assertEquals(ChatState.LIVE, chat.state, "a read the app ends is no lost connection")

        // Back on screen it goes on from what is held.
        chat.onScreen(true); runCurrent()
        assertEquals(listOf(waiting, "$LIST?after=103&seen=k7-32"), server.log.drop(2))

        // Leaving during a pause: the pause ends without a read.
        server.answer("$LIST?after=103&seen=k7-32", null); runCurrent()
        chat.onScreen(false); advanceTimeBy(60_000); runCurrent()
        assertEquals(4, server.log.size)

        // Leaving from inside a change, between one read and the next.
        chat.onChange { if (chat.ids.last() == 218L) chat.onScreen(false) }
        chat.onScreen(true); runCurrent()
        server.answer("$LIST?after=103&seen=k7-32", page("missed-3")); runCurrent()
        assertEquals(5, server.log.size)
    }

    @Test fun restart_reads_at_once() = runTest {
        val waiting = "$LIST?after=102&seen=k7-31"
        val server = ChatServer(LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.restart(); runCurrent()
        assertEquals(listOf(LIST, waiting, waiting), server.log)
        assertEquals(ChatState.LIVE, chat.state)

        // During a pause it does not wait for its end, and the pauses start again from the first.
        server.answer(waiting, null); repeat(2) { server.answer("$LIST?after=102", null) }
        runCurrent(); advanceTimeBy(1000); runCurrent()
        assertEquals(4, server.log.size)
        chat.restart(); runCurrent()
        assertEquals(5, server.log.size)
        advanceTimeBy(1000); runCurrent()
        assertEquals(6, server.log.size)

        // "Try again" does the same and leaves `seen` out, so the answer comes at once.
        chat.retry(); runCurrent()
        assertEquals("$LIST?after=102", server.log.last())

        chat.onScreen(false); chat.restart(); chat.retry(); runCurrent()
        assertEquals(7, server.log.size, "nothing is read off screen")
    }

    /** A page with some of the messages 119 to 218. */
    private fun part(ids: LongRange, rev: String, more: Boolean) =
        page((messagesOf("older-1") + messagesOf("reopened")).filter { it.id in ids }, rev, more)
    /** The same page with 130 still running, which has failed otherwise. */
    private fun Http.Response.with130Running() = res(200, body.replace(Regex("\"status\": ?\"failed\""), "\"status\":\"running\""))

    @Test fun an_older_page_with_a_running_reply_drops_seen() = runTest {
        val requests = listOf(
            "$LIST?before=169" to page("older-1").with130Running(),
            "$LIST?after=129" to null,
            "$LIST?after=129" to part(130L..179L, "k8-1", more = true),
            "$LIST?after=179" to part(180L..218L, "k8-2", more = false),
        )
        val server = ChatServer(LIST to page("reopened"), *requests.toTypedArray())
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); runCurrent()
        assertTrue(chat.messages.single { it.id == 130L }.running)
        advanceTimeBy(1000); runCurrent()
        assertEquals(listOf(LIST, "$LIST?after=218&seen=k7-152") + requests.map { it.first } + "$LIST?after=218&seen=k8-1", server.log)
        assertEquals((119L..218L).toList(), chat.ids)
        assertEquals("failed", chat.messages.single { it.id == 130L }.status)
    }

    @Test fun a_reply_from_an_older_page_that_goes_on_running_is_waited_for() = runTest {
        val server = ChatServer(
            LIST to page("reopened"),
            "$LIST?before=169" to page("older-1").with130Running(),
            "$LIST?after=129" to part(130L..218L, "k8-1", more = false).with130Running(),
        )
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); runCurrent()
        assertEquals("$LIST?after=129&seen=k8-1", server.log.last())
    }

    @Test fun older_pages_are_asked_for_one_at_a_time() = runTest {
        val older = "$LIST?before=169"
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        chat.loadOlder(); chat.onScreen(true); runCurrent()
        assertTrue(chat.hasOlder)
        chat.loadOlder(); chat.loadOlder(); runCurrent()
        assertEquals(listOf(older), server.log.drop(2))
        assertTrue(chat.loadingOlder)

        // A lost page is asked for again only when it is wanted again.
        server.answer(older, null); advanceTimeBy(60_000); runCurrent()
        assertEquals(listOf(older), server.log.drop(2))
        assertFalse(chat.loadingOlder)
        assertEquals(ChatState.LIVE, chat.state)
        chat.loadOlder(); runCurrent()
        assertEquals(listOf(older, older), server.log.drop(2))
    }

    @Test fun an_older_page_asked_before_a_reset_is_thrown_away() = runTest {
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); runCurrent()
        server.answer("$LIST?after=218&seen=k7-152", reset("first-page")); server.answer("$LIST?before=169", page("older-1")); runCurrent()
        assertEquals(listOf(101L, 102L), chat.ids)
        assertFalse(chat.loadingOlder)
        assertFalse(chat.hasOlder)
    }

    @Test fun a_read_that_changes_one_reply_keeps_every_other_message_object() = runTest {
        val server = ChatServer(LIST to page("new-chat-2-both-running"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val before = chat.messages
        server.answer("$LIST?after=219&seen=k7-158", page("new-chat-3-newer-done")); runCurrent()
        assertEquals(before.map { it.id }, chat.ids)
        assertEquals(listOf(223L), before.zip(chat.messages).filter { (old, new) -> old !== new }.map { it.first.id })
    }

    @Test fun a_growing_reply_keeps_the_objects_of_the_parts_and_blocks_that_stay() = runTest {
        fun reply(text: String, rev: String) = res(200, """{"rev":"$rev","reset":false,"more":false,"messages":[
            {"id":4,"role":"assistant","origin":"companion","status":"running","at":"2026-01-05T09:00:00+00:00","parts":[
             {"type":"surface","surface_id":"s","title":"Week 2","kind":"micro_app","state":"open"},{"type":"text","text":"$text"}]}]}""")
        val server = ChatServer(LIST to reply("""# Plan\n\nFirst.\n\nSec""", "r1"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val old = chat.messages.single().parts
        server.answer("$LIST?after=3&seen=r1", reply("""# Plan\n\nFirst.\n\nSecond.""", "r2")); runCurrent()
        val new = chat.messages.single().parts
        assertSame(old[0], new[0])
        val (oldBlocks, newBlocks) = listOf(old, new).map { (it[1] as ChatPart.Text).blocks }
        assertEquals(Markdown.parse("# Plan\n\nFirst.\n\nSecond."), newBlocks)
        assertEquals(listOf(true, true, false), oldBlocks.zip(newBlocks) { a, b -> a === b })
    }

    private val shared = Json.parseToJsonElement(File(RepoFiles.chatCases, "next-steps.json").readText()).jsonObject
    private val steps = shared["message"]!!.jsonObject["next"]!!
    private val step = steps.jsonArray[0].jsonPrimitive.content

    /** The reply 12 of the shared example, and what is [newer]. */
    private fun offer(rev: String, parts: String = """{"type":"text","text":"Two updates."}""", status: String = "done", newer: String = "") = res(200, """{"rev":"$rev","reset":false,"more":false,"messages":[
        {"id":12,"role":"assistant","origin":"companion","status":"$status","at":"2030-01-02T10:00:00+00:00","parts":[$parts],"next":$steps}$newer]}""")

    @Test fun a_next_step_whose_answer_is_lost_is_sent_again_as_the_same_press() = runTest {
        val server = ChatServer(LIST to offer("r1"))
        val chat = chat(server)
        chat.draft = "half a thought"
        chat.onScreen(true); runCurrent()
        assertEquals(steps.jsonArray.map { it.jsonPrimitive.content }, chat.messages.single().next)
        assertTrue(chat.offers(12) { false })

        fun press() { chat.takeStep(12, step) { error("not into the field") }; runCurrent() }
        press(); press()
        assertEquals(1, server.http.bodies.size, "a second press while the first is on its way")
        assertEquals(StepPress(12, sending = true), chat.step)
        server.answer(SEND, null); runCurrent()
        assertEquals(StepPress(12, sending = false, "No answer from Nous. Try again."), chat.step)
        assertTrue(chat.offers(12) { false })
        press(); server.answer(SEND, accepted(14)); runCurrent()
        assertEquals(List(2) { shared["press"] }, server.http.bodies.map(Json::parseToJsonElement), "the server knows it by the reply")
        assertTrue(chat.step!!.sending, "until the list shows it")

        server.answer("$LIST?after=12&seen=r1", res(200, """{"rev":"r2","reset":false,"more":false,"messages":[{"id":13,"role":"user","origin":"companion","status":"done","client_id":"next:12","at":"2030-01-02T10:01:00+00:00","parts":[{"type":"text","text":"$step"}]}]}""")); runCurrent()
        assertEquals(listOf(12L, 13L), chat.ids)
        assertFalse(chat.offers(12) { false })
        assertEquals("half a thought", chat.draft)
    }

    @Test fun a_message_that_a_page_wrote() = runTest {
        fun of(clientId: String, page: String) = """{"id":13,"role":"user","origin":"companion","status":"done","client_id":"$clientId","at":"2030-01-02T10:01:00+00:00","parts":[{"type":"text","text":"What is late?"$page}]}"""
        val chat = chat(ChatServer(LIST to res(200, """{"rev":"r1","reset":true,"more":false,"messages":[${of("next:page:c-1", ""","page":{"surface":"garden","title":"Garden this week"}""")}]}""")))
        chat.onScreen(true); runCurrent()
        assertEquals(ChatPart.Page("garden", "Garden this week"), chat.messages.single().page); assertTrue(chat.messages.single().pressed)
        for (odd in listOf("7", "null", "[]", "{}", """{"surface":"garden"}""", """{"surface":7,"title":"a"}""")) {
            val message = Page(Json.parseToJsonElement("""{"rev":"r1","reset":true,"more":false,"messages":[${of("next:page:c-1", ""","page":$odd""")}]}""") as JsonObject, emptyMap(), 0).messages.single()
            assertNull(message.page, odd); assertTrue(message.pressed, "it is still not the owner's own")
        }
    }

    @Test fun a_late_answer_to_one_press_does_not_meet_another() = runTest {
        val server = ChatServer(LIST to offer("r1"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.takeStep(12, step) {}; runCurrent()
        val newer = """,{"id":14,"role":"assistant","origin":"companion","status":"done","at":"2030-01-02T10:02:00+00:00","parts":[{"type":"text","text":"More."}],"next":$steps}"""
        server.answer("$LIST?after=12&seen=r1", offer("r2", newer = newer)); runCurrent()
        assertTrue(chat.offers(14) { false })
        chat.takeStep(14, step) {}; runCurrent()
        assertEquals(1, server.http.bodies.size, "one at a time")
        server.answer(SEND, null); runCurrent()
        chat.takeStep(14, step) {}; runCurrent()
        assertEquals(2, server.http.bodies.size)
        assertEquals(StepPress(14, sending = true), chat.step)
    }

    @Test fun a_next_step_that_is_gone_moves_into_the_field_and_a_taken_one_does_not() = runTest {
        for ((code, draft) in listOf("STEP_GONE" to "half a thought\n$step", "STEP_TAKEN" to "half a thought")) {
            val server = ChatServer(LIST to offer("r1"), SEND to error(409, code))
            val chat = chat(server, file = folder.newFile())
            chat.draft = "half a thought"
            chat.onScreen(true); runCurrent()
            var toField = 0
            repeat(2) { chat.takeStep(12, step) { toField++ }; runCurrent() }
            assertEquals(StepPress(12, sending = false, "Words for $code.", over = true), chat.step)
            assertEquals(1, server.http.bodies.size, "it is final")
            assertEquals(draft, chat.draft)
            assertEquals(if (code == "STEP_GONE") 1 else 0, toField)
        }
    }

    @Test fun next_steps_are_offered_under_a_finished_newest_reply_that_asks_nothing() = runTest {
        fun card(kind: String, state: String) = """{"type":"surface","surface_id":"s","title":"T","kind":"$kind","state":"$state"}"""
        val newer = """,{"id":13,"role":"result","origin":"companion","status":"done","at":"2030-01-02T10:01:00+00:00","parts":[{"type":"text","text":"Finished"}]}"""
        for ((page, offered) in listOf(
            offer("r") to true, offer("r", status = "stopped") to false, offer("r", newer = newer) to false,
            offer("r", card("question", "open")) to false, offer("r", card("question", "closed")) to true, offer("r", card("micro_app", "open")) to true,
        )) {
            val kept = folder.newFile()
            val chat = chat(ChatServer(LIST to page), file = kept)
            chat.onScreen(true); runCurrent()
            assertEquals(offered, chat.offers(12) { false }, page.body)
            if ("question" in page.body) assertTrue(chat.offers(12) { it == "s" }, "answered here")
            chat.send("something else")
            assertFalse(chat.offers(12) { true }, "a message is on its way")
            val later = chat(ChatServer(LIST to page), file = kept)
            later.onScreen(true); runCurrent()
            assertTrue(later.entries.single().setAside)
            assertEquals(offered, later.offers(12) { false }, "one that was left behind does not count")
        }
    }

    @Test fun steps_keep_the_moment_they_came_in_with() = runTest {
        fun reply(seconds: Double, text: String, rev: String) = res(200, """{"rev":"$rev","reset":false,"more":false,"messages":[
            {"id":4,"role":"assistant","origin":"companion","status":"running","at":"2026-01-05T09:00:00+00:00","parts":[{"type":"text","text":"$text"}],
             "steps":{"seconds":$seconds,"items":[{"kind":"search","label":"Searching the web","detail":null,"state":"running","seconds":$seconds,"count":1}]}}]}""")
        val server = ChatServer(LIST to reply(2.0, "a", "r1"))
        var clock = 1_000L
        val chat = Chat(server.http, file, backgroundScope, StandardTestDispatcher(testScheduler), { currentTime }, { true }, { clock })
        chat.onScreen(true); runCurrent()
        val first = chat.messages.single().steps!!
        assertEquals(2.0 to 1_000L, first.seconds to first.at)

        clock = 5_000   // the same values again, in a message that has changed
        server.answer("$LIST?after=3&seen=r1", reply(2.0, "a b", "r2")); runCurrent()
        assertEquals("a b", (chat.messages.single().parts.single() as ChatPart.Text).text)
        assertSame(first, chat.messages.single().steps)

        clock = 9_000   // the read waited until now
        server.answer("$LIST?after=3&seen=r2", reply(10.0, "a b", "r3")); runCurrent()
        assertEquals(10.0 to 9_000L, chat.messages.single().steps!!.let { it.seconds to it.at })
    }

    @Test fun steps_that_cannot_be_read_do_not_lose_the_page() = runTest {
        for (steps in listOf("null", "7", "{}", """{"seconds":"x","items":[]}""", """{"seconds":1,"items":[]}""", """{"seconds":1,"items":[{"kind":"think"}]}""")) {
            val chat = chat(ChatServer(LIST to res(200, sample("growing-1").replaceFirst("\"parts\"", "\"steps\": $steps, \"parts\""))))
            chat.onScreen(true); runCurrent()
            assertEquals(ChatState.LIVE, chat.state, steps)
            assertTrue(chat.messages.all { it.steps == null }, steps)
        }
    }

    @Test fun a_reply_can_quote() = runTest {
        val chat = chat(ChatServer(LIST to res(200, """{"rev":"r1","reset":false,"more":false,"messages":[
            {"id":4,"role":"assistant","origin":"companion","status":"done","at":"2026-01-05T09:00:00+00:00","parts":[{"type":"text","text":"> one"}]}]}""")))
        chat.onScreen(true); runCurrent()
        assertTrue((chat.messages.single().parts.single() as ChatPart.Text).blocks.single() is Block.Quote)
    }

    @Test fun a_table_waits_while_a_reply_grows_and_is_whole_at_its_end() = runTest {
        fun reply(status: String, rev: String) = res(200, """{"rev":"$rev","reset":false,"more":false,"messages":[
            {"id":4,"role":"assistant","origin":"companion","status":"$status","at":"2026-01-05T09:00:00+00:00","parts":[{"type":"text","text":"Prices\n| a | b |"}]}]}""")
        val server = ChatServer(LIST to reply("running", "r1"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        fun blocks() = (chat.messages.single().parts.single() as ChatPart.Text).blocks
        assertEquals(Markdown.parse("Prices"), blocks())
        server.answer("$LIST?after=3&seen=r1", reply("done", "r2")); runCurrent()
        assertEquals(Markdown.parse("Prices\n| a | b |"), blocks())
    }

    @Test fun draft_and_entries_survive_a_new_Chat_object() = runTest {
        val chat = chat(ChatServer())
        chat.draft = " Yes,\n“do it” "; chat.send()
        advanceTimeBy(5000); chat.draft = "No"; chat.send()
        chat.draft = " and th"
        assertEquals(listOf(" Yes,\n“do it” " to 0L, "No" to 5000L), chat.entries.map { it.text to it.at })
        assertEquals(2, chat.entries.map { it.clientId }.toSet().size)

        val next = chat(ChatServer())
        assertEquals(chat.entries.map { it.copy(setAside = true) }, next.entries)
        assertEquals(" and th", next.draft)
    }

    @Test fun a_blank_draft_makes_no_entry() = runTest {
        val chat = chat(ChatServer())
        chat.draft = " \n"; chat.send()
        assertEquals(emptyList(), chat.entries)
        assertEquals(" \n", chat.draft)
    }

    @Test fun a_file_that_cannot_be_read_or_written_stops_nothing() = runTest {
        file.writeText("""{"draft":"Ye""")
        val chat = chat(ChatServer())
        assertEquals("" to emptyList(), chat.draft to chat.entries)

        val nowhere = chat(ChatServer(), file = File(folder.root, "missing/chat.json"))
        nowhere.draft = "Yes"; nowhere.send()
        assertEquals("Yes", nowhere.entries.single().text)
    }

    @Test fun the_entry_and_the_emptied_draft_are_one_write() = runTest {
        // Every write moves a finished file onto this one.
        val writes = mutableListOf<String>()
        val watched = object : File(file.path) {
            override fun toPath() = super.toPath().also { writes += File("$path.tmp").readText() }
        }
        val chat = chat(ChatServer(), file = watched)
        chat.draft = "Yes"
        writes.clear(); chat.send()
        assertEquals(listOf("""{"draft":"","entries":[{"client_id":"${chat.entries.single().clientId}","text":"Yes","at":0,"reply_id":null,"refusal":null,"set_aside":false}]}"""), writes)
        assertEquals("", chat.draft)
    }

    @Test fun forget_leaves_nothing_on_disk() = runTest {
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        chat.draft = "Yes"; chat.send(); chat.draft = "And"
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); runCurrent()
        assertEquals(1, server.log.count { it == SEND })
        val asked = server.log.toList()
        File("$file.tmp").writeText("left by a write that was cut off")
        chat.forget()
        server.answer("$LIST?after=218&seen=k7-152", page("new-chat-1-tapped")); server.answer("$LIST?before=169", page("older-1")); server.answer(SEND, accepted(220))
        runCurrent(); advanceTimeBy(3_600_000); runCurrent()
        assertEquals(emptyList(), folder.root.list()!!.toList())
        assertEquals("" to emptyList(), chat.draft to chat.entries)
        assertEquals(emptyList(), chat.messages)
        assertEquals(asked, server.log)
        assertEquals(ChatState.NOT_PAIRED, chat.state)
        assertFalse(chat.hasOlder || chat.loadingOlder)
    }

    @Test fun not_allowed_clears_the_conversation_and_keeps_draft_and_unsent() = runTest {
        val unsent = """{"client_id":"b","text":"And this","at":2,"reply_id":null,"refusal":null,"about":{"update":18,"title":"Garden plan"}}"""
        file.writeText("""{"draft":"More","about":{"update":19,"title":"Kiln log"},"entries":[{"client_id":"a","text":"Yes","at":1,"reply_id":104,"refusal":null},$unsent]}""")
        val server = ChatServer(LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals(listOf("a", "b"), chat.entries.map { it.clientId })
        server.answer("$LIST?after=102&seen=k7-31", error(403, "DEVICE_CHAT_NOT_ALLOWED")); runCurrent()
        assertEquals(ChatState.NOT_ALLOWED, chat.state)
        assertEquals(emptyList(), chat.messages)
        assertFalse(chat.hasOlder)
        for (one in listOf(chat, chat(ChatServer()))) {
            assertEquals("More", one.draft)
            assertEquals(listOf("b"), one.entries.map { it.clientId })
            assertEquals(listOf(About(19, ""), About(18, "")), listOf(one.about, one.entries.single().about), "the name of an update is not the owner's own word")
        }
        chat.onScreen(false); chat.onScreen(true); runCurrent()
        assertEquals(LIST, server.log.last(), "back on screen, a first read")
    }

    @Test fun lost_202_resends_same_client_id() = runTest {
        // Only a 202 says that the message was accepted.
        val server = ChatServer(SEND to null, SEND to error(503, "NOT_SAVED"), SEND to res(200, """{"id":104}"""), SEND to accepted(104), SEND to null)
        val chat = chat(server)
        chat.send(" Yes "); chat.send("And")
        for ((n, pause) in listOf(1, 2, 4).withIndex()) {
            runCurrent(); assertTrue(chat.sending)
            advanceTimeBy(pause * 1000L); assertEquals(n + 1, server.log.size, "nothing before $pause s are over")
        }
        runCurrent()
        val (yes, and) = chat.entries
        assertEquals(List(4) { " Yes " to yes.clientId } + ("And" to and.clientId), server.sent)
        assertEquals(104L, yes.replyId)
        // The pauses of the next one start from the first again.
        advanceTimeBy(1000); runCurrent()
        assertEquals("And" to and.clientId, server.sent.last())
        assertEquals(6, server.sent.size)
    }

    @Test fun an_unsent_entry_is_sent_by_itself_only_for_a_minute() = runTest {
        val server = ChatServer(*Array(6) { SEND to null }, *Array(3) { LIST to page("first-page") })
        val chat = chat(server)
        chat.send("Yes, do it"); runCurrent()
        advanceTimeBy(60_000); assertTrue(chat.sending)
        runCurrent(); assertFalse(chat.sending)
        assertEquals(6, server.sent.size, "after 0, 1, 3, 7, 15 and 31 s")

        // From here on only a tap on it sends it: not the way back to the screen, and not a new start of the app.
        chat.onScreen(true); runCurrent(); chat.onScreen(false); chat.onScreen(true); runCurrent()
        val next = chat(server)
        next.onScreen(true); runCurrent(); advanceTimeBy(3_600_000); runCurrent()
        assertEquals(6, server.sent.size)
        assertEquals(ChatState.LIVE, next.state)
        assertFalse(next.sending)
        next.retry(); runCurrent()
        assertEquals(6, server.sent.size)
        next.retry(next.entries.single().clientId); runCurrent()
        assertEquals(List(7) { "Yes, do it" to next.entries.single().clientId }, server.sent)
    }

    @Test fun a_later_tap_gives_what_waits_no_new_minute() = runTest {
        val server = ChatServer(*Array(20) { SEND to null })
        val chat = chat(server)
        chat.send("a"); runCurrent(); advanceTimeBy(50_000); runCurrent()
        chat.send("b"); advanceTimeBy(10_000)
        assertTrue(chat.sending)
        runCurrent()
        assertFalse(chat.sending)
        assertEquals(setOf("a"), server.sent.map { it.first }.toSet())
        assertEquals(listOf(true, true), chat.entries.map { it.setAside })
    }

    @Test fun message_after_new_chat_waits_for_it() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.newChat(); chat.send("Hello"); runCurrent(); advanceTimeBy(30_000); runCurrent()
        assertEquals(listOf(NEW), server.log)
        server.answer(NEW, newAccepted); runCurrent()
        assertEquals(listOf(NEW, SEND), server.log)
    }

    @Test fun new_chat_waits_for_the_message_before_it() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.send("a"); chat.newChat(); runCurrent(); advanceTimeBy(30_000); runCurrent()
        assertEquals(listOf(SEND), server.log)
        server.answer(SEND, accepted(104)); runCurrent()
        assertEquals(listOf(SEND, NEW), server.log)
    }

    @Test fun a_new_send_ends_the_pause_and_keeps_the_order() = runTest {
        val server = ChatServer(*Array(3) { SEND to null })
        val chat = chat(server)
        chat.send("a"); runCurrent(); advanceTimeBy(1000); runCurrent(); advanceTimeBy(1000)
        assertEquals(2, server.sent.size)
        // A tap also ends a pause, and the pauses start again from the first.
        chat.send("b"); runCurrent()
        assertEquals(3, server.sent.size)
        server.answer(SEND, accepted(104)); server.answer(SEND, accepted(106))
        advanceTimeBy(1000); runCurrent()
        assertEquals(List(4) { "a" } + "b", server.sent.map { it.first })
        assertEquals(listOf(104L, 106L), chat.entries.map { it.replyId })
    }

    @Test fun typed_slash_new_leaves_no_bubble() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.send(" /New\n"); runCurrent()
        assertEquals(listOf(NEW), server.log)
        assertNull(chat.entries.single().text)
        assertEquals("", chat.draft)
        // A message that the server answers as a new chat never comes back in the list.
        server.answer(NEW, newAccepted); server.answer(SEND, res(202, sample("sent-slash-new-accepted")))
        chat.send("/new and more"); runCurrent()
        assertEquals(listOf(NEW, SEND), server.log)
        assertEquals(emptyList(), chat.entries.filter { it.text != null })
    }

    @Test fun a_refusal_that_is_not_final_keeps_the_entry_until_a_tap() = runTest {
        for (answer in listOf(res(401, ""), res(302, ""), res(200, "<html></html>"), error(404, "CHAT_OFF"))) {
            file.delete()
            val server = ChatServer(LIST to page("first-page"), SEND to answer)
            val chat = chat(server)
            chat.onScreen(true); runCurrent()
            chat.send("Yes"); runCurrent()
            assertNotEquals(ChatState.LIVE, chat.state, "${answer.status}")
            assertFalse(chat.sending)

            // A read works again, and the entry still waits for a tap.
            server.answer("$LIST?after=102", page("growing-1")); chat.onScreen(true); runCurrent()
            advanceTimeBy(60_000); runCurrent()
            assertEquals(ChatState.LIVE, chat.state)
            assertEquals(1, server.sent.size)
            val entry = chat.entries.single()
            assertTrue(entry.setAside)
            chat.retry(); runCurrent()
            assertEquals(1, server.sent.size)
            chat.retry(entry.clientId); runCurrent()
            assertEquals(List(2) { "Yes" to entry.clientId }, server.sent)
        }
    }

    @Test fun after_chat_off_an_old_entry_goes_only_by_its_own_tap() = runTest {
        for (off in listOf(error(404, "CHAT_OFF"), error(403, "DEVICE_CHAT_NOT_ALLOWED"))) for (byRead in listOf(false, true)) {
            file.delete()
            val server = ChatServer(LIST to page("first-page"), SEND to if (byRead) null else off)
            val before = chat(server)
            before.onScreen(true); runCurrent()
            before.send("Yes, do it"); before.newChat(); runCurrent()
            if (byRead) { server.answer("$LIST?after=102&seen=k7-31", off); runCurrent() }
            assertNotEquals(ChatState.LIVE, before.state)
            assertTrue(before.newChatLost, "the New chat behind it is dropped")
            before.onScreen(false)

            // Also after a new start: what is tapped now takes neither of the two along and does not wait for them.
            val chat = chat(server)
            val yes = chat.entries.single()
            assertTrue(yes.setAside)
            server.answer(SEND, accepted(104)); server.answer(NEW, newAccepted)
            chat.send("Hello"); chat.newChat(); chat.retry(); runCurrent()
            val (hello, newer) = chat.entries.drop(1)
            assertEquals(listOf("Hello" to hello.clientId, null to newer.clientId), server.sent.drop(1))
            assertEquals(listOf(yes), chat.entries.filter { it.setAside })

            chat.retry(yes.clientId); runCurrent()
            assertEquals("Yes, do it" to yes.clientId, server.sent.last())
            assertEquals(4, server.sent.size)
        }
    }

    private fun attachment(n: Int, type: String = "image/jpeg", size: Long = 5) =
        ChatFile(if (type.startsWith("image/")) ChatFile.Kind.IMAGE else ChatFile.Kind.FILE, "00000000-0000-4000-8000-00000000000$n", "f$n", type, size, 4.takeIf { type.startsWith("image/") }, 3.takeIf { type.startsWith("image/") }, null)
    private fun Chat.attach(vararg files: ChatFile) = files.forEach { attach(Attached(it.id, it.name, it)) }
    private fun filesIn(body: String) = Json.parseToJsonElement(body).jsonObject["files"]?.jsonArray?.map { it.jsonPrimitive.content }

    @Test fun a_message_waits_for_its_files_and_takes_them_along_in_the_order_picked() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to null, SEND to accepted(104))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val (first, second) = attachment(1) to attachment(2, "application/pdf")
        assertTrue(chat.attach(Attached("a", "f1")) && chat.attach(Attached("b", "f2")))
        chat.uploaded("b", second)
        chat.draft = "What is this?"
        assertEquals(ChatButton.SEND_OFF, chat.button)
        chat.send(); runCurrent()
        assertEquals("What is this?" to 2, chat.draft to chat.attached.size, "nothing is sent before all of it is there")
        chat.uploaded("a", first)
        assertEquals(ChatButton.SEND, chat.button)
        chat.send(); runCurrent()
        assertEquals("" to emptyList(), chat.draft to chat.attached)
        assertEquals(listOf(first, second), chat.entries.single().files)
        advanceTimeBy(1_000); runCurrent()
        assertEquals(2, server.sent.size, "the first try was lost")
        assertEquals(1, server.sent.toSet().size, "the same message again")
        assertEquals(List(2) { listOf(first.id, second.id) }, server.http.bodies.map(::filesIn))
    }

    @Test fun files_alone_are_a_message() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to accepted(104))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.attach(attachment(1))
        assertEquals(ChatButton.SEND, chat.button)
        chat.send(); runCurrent()
        assertEquals(listOf(attachment(1).id), filesIn(server.http.bodies.single()))
        assertEquals("", chat.entries.single().text)
        assertTrue(chat.entries.single().accepted)
    }

    @Test fun a_refused_message_loses_neither_words_nor_files() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to error(400, "BAD_REQUEST"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val files = listOf(attachment(1), attachment(2, "text/plain"))
        chat.attach(*files.toTypedArray())
        chat.send("Look"); runCurrent()
        val refused = chat.entries.single()
        assertEquals("Words for BAD_REQUEST.", refused.refusal)
        assertEquals(files, refused.files)
        // Also when the app is ended now.
        val next = chat(ChatServer())
        assertEquals(listOf(refused), next.entries)
        next.attach(attachment(3))
        next.takeBack(refused.clientId)
        assertEquals(listOf(refused), next.entries, "something is attached already: nothing is mixed or lost")
        next.detach(attachment(3).id)
        next.takeBack(refused.clientId)
        assertEquals("Look" to files, next.draft to next.attached.map { it.file })
        assertEquals(emptyList(), next.entries)
        assertEquals("Look" to files, chat(ChatServer()).run { draft to attached.map { it.file } })
    }

    @Test fun a_message_with_files_is_refused_at_once_while_attachments_are_off() = runTest {
        val chat = chat(ChatServer(LIST to page("first-page"), SEND to error(404, "ATTACHMENTS_OFF")))
        chat.onScreen(true); runCurrent()
        chat.attach(attachment(1)); chat.send("Look"); runCurrent()
        assertEquals("Words for ATTACHMENTS_OFF." to listOf(attachment(1)), chat.entries.single().run { refusal to files })
        assertEquals(ChatState.LIVE, chat.state)
    }

    @Test fun a_message_set_aside_keeps_its_files_and_goes_out_with_them() = runTest {
        val chat = chat(ChatServer(LIST to page("first-page")))
        chat.onScreen(true); runCurrent()
        chat.attach(attachment(1)); chat.send("Look"); runCurrent()
        val server = ChatServer(SEND to accepted(104))
        val next = chat(server)
        assertTrue(next.entries.single().setAside)
        next.retry(next.entries.single().clientId); runCurrent()
        assertEquals(listOf(attachment(1).id), filesIn(server.http.bodies.single()))
    }

    @Test fun files_wait_with_the_draft_and_only_those_that_nous_has_outlast_the_app() = runTest {
        val chat = chat(ChatServer(LIST to page("first-page"), NEW to newAccepted))
        chat.onScreen(true); runCurrent()
        for (n in 1..4) chat.attach(attachment(n))
        assertTrue(chat.attach(Attached("on its way", "f5")))
        assertFalse(chat.attach(Attached("sixth", "f6")))
        assertEquals(5, chat.attached.size)
        assertEquals((1..4).map { attachment(it) }, chat(ChatServer()).attached.map { it.file })
        chat.detach("on its way")
        chat.uploaded("on its way", attachment(5))
        assertEquals(4, chat.attached.size, "removed is removed")
        chat.send("/new"); runCurrent()
        assertEquals("" to 4, chat.draft to chat.attached.size, "they are for the message after it")
        assertNull(chat.entries.single().text)
        chat.forget()
        assertEquals(emptyList(), chat.attached)
        assertFalse(file.exists())
    }

    @Test fun text_files_have_a_limit_together() = runTest {
        val chat = chat(ChatServer(LIST to page("first-page")))
        chat.onScreen(true); runCurrent()
        chat.attach(attachment(1, "text/plain", 1024 * 1024), attachment(2, "text/plain", 1024 * 1024), attachment(3, "application/pdf", 9_000_000))
        assertEquals(false to ChatButton.SEND, chat.textFilesTooLong to chat.button)
        chat.attach(attachment(4, "text/plain", 1))
        assertEquals(true to ChatButton.SEND_OFF, chat.textFilesTooLong to chat.button)
    }

    @Test fun a_question_about_an_update_names_it_with_every_try_and_loses_nothing() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to null, SEND to error(400, "BAD_REQUEST"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val garden = About(18, "Garden plan")
        chat.about = garden
        assertEquals(ChatButton.SEND_OFF, chat.button, "a label alone is no question")
        assertEquals(garden, chat(ChatServer()).about, "kept with the draft")
        chat.send("Which pot?"); runCurrent()
        assertNull(chat.about)
        advanceTimeBy(1_000); runCurrent()
        assertEquals(listOf(18L, 18L), server.http.bodies.map { Json.parseToJsonElement(it).jsonObject["update"]!!.jsonPrimitive.long })
        assertEquals(1, server.sent.toSet().size)
        val refused = chat(ChatServer()).entries.single()
        assertEquals("Words for BAD_REQUEST." to garden, refused.refusal to refused.about)
        chat.about = About(19, "Another")
        chat.takeBack(refused.clientId)
        assertEquals(listOf(refused), chat.entries, "another one is chosen already")
        chat.about = null
        chat.takeBack(refused.clientId)
        assertEquals("Which pot?" to garden, chat.draft to chat.about)
        chat.newChat()
        assertEquals(garden, chat.about, "it waits for the message after it")
        chat.sendAgain("And when?", garden)
        assertEquals(garden to garden, chat.about to chat.entries.last().about, "Send again leaves the draft alone")
    }

    @Test fun the_shared_example_of_a_result_and_a_label_is_read() = runTest {
        val shared = Json.parseToJsonElement(File("../../tests/fixtures/chat/updates.json").readText()).jsonObject
        val heard = mutableListOf<Pair<Int, String>>()
        val asked = """{"id":73,"role":"user","origin":"companion","status":"done","at":"2026-12-23T12:01:00+00:00","parts":${shared["asked_parts"]}}"""
        val body = shared["chat"]!!.jsonObject.toMutableMap().also { it["messages"] = JsonArray(it["messages"]!!.jsonArray + Json.parseToJsonElement(asked)) }
        val chat = Chat(ChatServer(LIST to res(200, JsonObject(body).toString())).http, file, backgroundScope, StandardTestDispatcher(testScheduler), { currentTime }, { true }, onUpdates = { n, rev -> heard += n to rev })
        chat.onScreen(true); runCurrent()
        assertEquals(listOf(1 to "example-1"), heard)
        assertEquals(ChatPart.Result("Finished: Garden plan", 18), chat.messages.first().parts.single())
        assertEquals(ChatPart.About("About: Garden plan", 18), chat.messages.last().parts.first())
        assertNull(chat.beingWritten())
    }

    @Test fun what_nous_says_to_an_upload() {
        val there = """{"id":"00000000-0000-4000-8000-000000000001","type":"image","name":"f1","media_type":"image/jpeg","size":5,"width":4,"height":3}"""
        assertEquals(attachment(1), uploadAnswer(res(201, there)).first)
        for ((answer, words) in listOf(
            error(415, "UNSUPPORTED") to "Words for UNSUPPORTED.", res(413, "<html>") to "This file is too large.", res(502, "") to "The upload did not finish.",
            res(200, there) to "The upload did not finish.", res(201, "{}") to "The upload did not finish.",
        )) assertEquals(null to words, uploadAnswer(answer))
    }

    @Test fun a_final_refusal_keeps_the_bubble_and_new_typing() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.send("Too long"); runCurrent()
        chat.draft = "Next"
        server.answer(SEND, res(413, sample("error-413-too-long"))); runCurrent()
        val refused = chat.entries.single()
        assertEquals("This message is too long. The limit is 32,000 characters.", refused.refusal)
        chat.takeBack(refused.clientId)
        assertEquals("Next" to listOf(refused), chat.draft to chat.entries, "the field is not empty")

        // It does not hold up what comes after it, and a tap brings its text back into the empty field.
        chat.send(); chat.takeBack(chat.entries.last().clientId)
        assertEquals("" to 2, chat.draft to chat.entries.size, "that one is on its way")
        server.answer(SEND, res(422, "")); runCurrent()
        assertEquals(listOf("Too long", "Next"), server.sent.map { it.first })
        assertEquals("HTTP 422", chat.entries.last().refusal)
        val next = chat(ChatServer())
        next.takeBack(refused.clientId); next.takeBack(refused.clientId)
        assertEquals("Too long" to listOf("Next"), next.draft to next.entries.map { it.text })
    }

    @Test fun after_429_it_is_asked_again_every_5_s_for_a_minute() = runTest {
        val server = ChatServer(*Array(12) { SEND to res(429, sample("error-429-too-many")) })
        val chat = chat(server)
        chat.send("a"); chat.send("b")
        repeat(12) { n ->
            runCurrent()
            assertEquals(n + 1, server.sent.size)
            assertTrue(chat.sending && chat.busy)
            advanceTimeBy(5000)
        }
        runCurrent()
        assertEquals(List(12) { "a" to chat.entries.first().clientId }, server.sent)
        assertTrue(!chat.sending && chat.busy)
        chat.retry(chat.entries.first().clientId)
        assertTrue(chat.sending && !chat.busy, "until this try is answered, too")
    }

    @Test fun a_message_that_comes_into_the_list_ends_no_pause_of_the_next() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to accepted(103), SEND to error(429, "BUSY"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.send("a"); chat.send("b"); runCurrent()
        server.answer("$LIST?after=102&seen=k7-31", page("growing-1")); runCurrent()
        assertEquals(listOf("b"), chat.entries.map { it.text })
        advanceTimeBy(5000); assertEquals(2, server.sent.size)
        runCurrent(); assertEquals(3, server.sent.size)
    }

    @Test fun entry_goes_when_the_list_has_reached_the_reply_id() = runTest {
        file.writeText("""{"draft":"","entries":[{"client_id":"a","text":"Yes","at":1,"reply_id":108,"refusal":null}]}""")
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        assertEquals(1, chat.entries.size)
        chat.onScreen(true); runCurrent()
        assertEquals(emptyList(), chat.entries)
        chat.retry(); runCurrent()
        assertEquals(emptyList(), server.sent)
    }

    @Test fun an_entry_that_the_list_shows_is_done() = runTest {
        val server = ChatServer(LIST to page("first-page"), SEND to null, SEND to null, SEND to null)
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.send("a"); chat.send("b"); runCurrent(); advanceTimeBy(3000); runCurrent()
        assertEquals(listOf("a", "a", "a"), server.sent.map { it.first })
        // The list has the message although its 202 was lost: the next one goes out at once.
        val shown = """{"id":103,"role":"user","origin":"phone","status":"done","client_id":"${chat.entries.first().clientId}","at":"2026-01-05T09:00:00+00:00","parts":[]}"""
        server.answer("$LIST?after=102&seen=k7-31", page(listOf(Json.parseToJsonElement(shown)), "k7-32", more = false)); runCurrent()
        assertEquals(listOf("a", "a", "a", "b"), server.sent.map { it.first })
        assertEquals(listOf("b"), chat.entries.map { it.text })
        // And its pauses are its own: 1 s after the first try.
        server.answer(SEND, null); runCurrent(); advanceTimeBy(1000); runCurrent()
        assertEquals(5, server.sent.size)
    }

    @Test fun the_id_from_sending_is_not_held() = runTest {
        val waiting = "$LIST?after=102&seen=k7-31"
        val server = ChatServer(LIST to page("first-page"), SEND to accepted(104))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.send("Yes"); runCurrent()
        chat.restart(); runCurrent()
        assertEquals(listOf(LIST, waiting, SEND, waiting), server.log)
        assertEquals(listOf(101L, 102L), chat.ids)
    }

    @Test fun new_chat_is_resent_with_the_same_client_id() = runTest {
        val server = ChatServer(NEW to null, NEW to newAccepted)
        val chat = chat(server)
        chat.newChat(); runCurrent(); advanceTimeBy(1000); runCurrent()
        assertTrue(chat.entries.single().accepted)
        assertEquals(List(2) { null to chat.entries.single().clientId }, server.sent)
    }

    @Test fun a_marker_with_its_client_id_ends_the_new_chat_entry() = runTest {
        val server = ChatServer(LIST to page("reopened"), NEW to null)
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.newChat(); runCurrent()
        val marker = sample("new-chat-1-tapped").replace("0d9b6c38-41e7-4f2a-9c85-b7e3a1f4d620", chat.entries.single().clientId)
        server.answer("$LIST?after=218&seen=k7-152", res(200, marker)); runCurrent()
        assertEquals("new", chat.messages.last().role)
        assertEquals(emptyList(), chat.entries)
        advanceTimeBy(60_000); runCurrent()
        assertEquals(1, server.sent.size)
    }

    @Test fun a_second_new_chat_does_nothing() = runTest {
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.newChat(); chat.newChat(); runCurrent()
        assertEquals(1, chat.entries.size)
        server.answer(NEW, newAccepted); runCurrent()
        chat.newChat(); chat.send("/new"); runCurrent()
        assertEquals(1, chat.entries.size)
        assertEquals("", chat.draft)
        // The list ends with the marker now.
        server.answer("$LIST?after=218", page(messagesOf("new-chat-1-tapped").filter { it.id == 221L }, "k7-155", more = false)); runCurrent()
        chat.newChat(); runCurrent()
        assertEquals(emptyList(), chat.entries)
        assertEquals(1, server.sent.size)
        // A refused message leaves the chat as new as it was; one on its way does not.
        server.answer(SEND, error(413, "TOO_LONG"))
        chat.send("Too long"); runCurrent(); chat.newChat()
        assertEquals(listOf("Too long"), chat.entries.map { it.text })
        chat.send("Hello"); chat.newChat()
        assertEquals(listOf("Too long", "Hello", null), chat.entries.map { it.text })
    }

    @Test fun the_new_chat_line_stays_until_a_read_after_the_202() = runTest {
        val waiting = "$LIST?after=102&seen=k7-31"
        val nothingNew = page(emptyList(), "k7-31", more = false)
        val server = ChatServer(LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.newChat(); runCurrent()
        server.answer(waiting, nothingNew); advanceTimeBy(300); runCurrent()
        server.answer(NEW, newAccepted); runCurrent()
        assertEquals(listOf(LIST, waiting, NEW, waiting, "$LIST?after=102"), server.log, "the 202 ends the waiting read, and the next one does not wait")
        assertTrue(chat.entries.single().accepted)
        assertEquals(emptyList(), chat(ChatServer()).entries, "it is no longer in the file")
        // Of an answer in several pages only the last one settles it.
        server.answer("$LIST?after=102", page(messagesOf("growing-1"), "k7-32", more = true)); runCurrent()
        assertTrue(chat.entries.single().accepted)
        server.answer("$LIST?after=104", page(emptyList(), "k7-32", more = false)); runCurrent()
        assertEquals(emptyList(), chat.entries)
    }

    @Test fun send_again_uses_a_new_client_id() = runTest {
        val server = ChatServer(LIST to page("failed"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val yours = chat.messages.first { it.role == "user" }
        val text = (yours.parts.single() as ChatPart.Text).text
        chat.draft = "typing"
        chat.sendAgain(text); chat.sendAgain(text); runCurrent()
        assertEquals(listOf(text to chat.entries.single().clientId), server.sent)
        assertNotEquals(yours.clientId, chat.entries.single().clientId)
        assertEquals("typing", chat.draft)
    }

    /** A chat that has read this first page, and its server. */
    private fun TestScope.opened(first: Http.Response): Pair<ChatServer, Chat> {
        val server = ChatServer(LIST to first)
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        return server to chat
    }
    private val ChatServer.stops get() = log.filter { "stop" in it }

    @Test fun stop_keeps_the_id_from_its_tap() = runTest {
        // The newest reply being written. One that reads "waiting" is not, if an older one of its session runs.
        fun Http.Response.with(old: String, new: String) = res(200, body.replace(""""state": "$old"""", """"state": "$new"""").also { assertNotEquals(body, it) })
        val (sessions, behind) = page("new-chat-2-both-running") to page("waiting")
        val cases = listOf(
            page("sent-2-comes-back") to 108L,
            sessions to 223L, sessions.with("thinking", "waiting") to 223L,
            behind to 225L, behind.with("writing", "waiting") to 225L, behind.with("waiting", "thinking") to 227L,
        )
        for ((n, case) in cases.withIndex()) {
            val (server, chat) = opened(case.first)
            chat.stop(); runCurrent()
            assertEquals(listOf(stopOf(case.second)), server.stops, "case $n")
        }
        val (telegram, untouched) = opened(page("telegram-running"))
        untouched.stop(); runCurrent()
        assertEquals(emptyList(), telegram.stops)

        // Without an answer it goes to the same reply again, although a newer one is being written by then, until the list shows the end.
        val (server, chat) = opened(page("sent-2-comes-back"))
        chat.stop(); runCurrent()
        val newer = messagesOf("new-chat-2-both-running").filter { it.id == 223L }
        server.answer("$LIST?after=107&seen=k7-39", page(newer, "r2", more = false))
        server.answer(stopOf(108), null); server.answer(stopOf(108), error(503, "NOT_READ")); runCurrent()
        assertEquals(listOf(108L, 223L), chat.messages.filter { it.running }.map { it.id })
        advanceTimeBy(1000); runCurrent(); advanceTimeBy(1999)
        assertEquals(2, server.stops.size)
        advanceTimeBy(1); server.answer(stopOf(108), null); runCurrent()
        server.answer("$LIST?after=107&seen=r2", page(messagesOf("missed-1").filter { it.id == 108L }, "r3", more = false)); runCurrent()
        advanceTimeBy(60_000); runCurrent()
        assertEquals(List(3) { stopOf(108) }, server.stops)
    }

    @Test fun a_stop_without_an_answer_ends_with_the_screen() = runTest {
        for (leave in listOf<Chat.() -> Unit>({ onScreen(false) }, { forget() })) {
            val (server, chat) = opened(page("sent-2-comes-back"))
            server.answer(stopOf(108), null)
            chat.stop(); runCurrent()
            chat.leave(); advanceTimeBy(60_000); runCurrent()
            assertEquals(1, server.stops.size)
            // It can be tapped again.
            if (chat.messages.isEmpty()) server.answer(LIST, page("sent-2-comes-back"))
            chat.onScreen(true); runCurrent()
            assertEquals(ChatState.LIVE to ChatButton.STOP, chat.state to chat.button)
        }
    }

    @Test fun a_refused_stop_shows_the_servers_sentence() = runTest {
        val (server, chat) = opened(page("sent-2-comes-back"))
        server.answer(stopOf(108), res(409, sample("error-409-telegram-reply")))
        chat.stop(); runCurrent(); advanceTimeBy(60_000); runCurrent()
        assertEquals("This reply is being written in Telegram, so it cannot be stopped here.", chat.notice)
        assertEquals(ChatButton.STOP_OFF, chat.button)
        assertEquals(1, server.stops.size)
        // The sentence goes with the reply.
        server.answer("$LIST?after=107&seen=k7-39", page(messagesOf("missed-1").filter { it.id == 108L }, "r", more = false)); runCurrent()
        assertNull(chat.notice)
    }

    @Test fun button_is_stop_send_or_off() = runTest {
        // Nothing to stop: no reply, one for Telegram, and one that waits its turn behind that one.
        assertEquals(ChatButton.SEND_OFF, opened(page("first-page")).second.button)
        assertEquals(ChatButton.SEND_OFF, opened(page("telegram-running")).second.button)
        val behind = messagesOf("sent-2-comes-back").filter { it.id == 108L }
        val waits = chat(ChatServer(LIST to page(messagesOf("telegram-running") + behind, "r", more = false)))
        waits.onScreen(true); runCurrent()
        assertEquals(listOf(104L to false, 108L to true), waits.messages.filter { it.running }.map { it.id to waits.waitsItsTurn(it) })
        assertEquals(ChatButton.SEND_OFF, waits.button)

        val (server, chat) = opened(page("new-chat-2-both-running"))
        assertEquals(ChatButton.STOP, chat.button)
        chat.draft = " "; assertEquals(ChatButton.SEND_OFF, chat.button)
        chat.draft = "Yes"; assertEquals(ChatButton.SEND, chat.button)

        // The second of two quick taps on Send meets Stop: for half a second that does nothing.
        chat.send(); runCurrent()
        assertEquals(ChatButton.STOP, chat.button)
        advanceTimeBy(499); chat.stop(); runCurrent()
        assertEquals(0, server.stops.size)
        advanceTimeBy(1); chat.stop(); runCurrent()
        assertEquals(1, server.stops.size)

        chat.draft = "And"; assertEquals(ChatButton.SEND, chat.button)
        server.answer("$LIST?after=219&seen=k7-158", null); runCurrent()
        assertEquals(ChatState.NOT_CONNECTED to ChatButton.SEND_OFF, chat.state to chat.button)
    }

    @Test fun stop_stays_off_until_the_list_shows_the_end() = runTest {
        val (server, chat) = opened(page("new-chat-2-both-running"))
        chat.stop(); runCurrent()
        assertEquals(ChatButton.STOP_OFF, chat.button)
        server.answer(stopOf(223), res(200, """{"ok":true}""")); runCurrent()
        chat.onScreen(false); chat.onScreen(true); chat.stop(); runCurrent()
        assertEquals(ChatButton.STOP_OFF to null, chat.button to chat.notice)
        assertEquals(listOf(stopOf(223)), server.stops)
        server.answer("$LIST?after=219&seen=k7-158", page("new-chat-3-newer-done")); runCurrent()
        assertEquals(ChatButton.STOP, chat.button)
        advanceTimeBy(500); chat.stop(); runCurrent()   // not at once: that tap could have been meant for the reply that ended
        assertEquals(listOf(stopOf(223), stopOf(220)), server.stops)
        // Or until it no longer holds the reply.
        server.answer("$LIST?after=219&seen=k7-159", reset("sent-2-comes-back")); runCurrent()
        assertEquals(ChatButton.STOP, chat.button)
    }

    @Test fun a_listener_hears_of_every_change() = runTest {
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        fun shown() = chat.run { listOf(state, reason, checkedAt, messages, hasOlder, loadingOlder, draft, entries, sending, busy, button, notice) }
        var heard = shown()
        chat.onChange { heard = shown() }
        fun after(step: String, what: () -> Unit) {
            val before = shown()
            advanceTimeBy(1); what(); runCurrent()
            assertNotEquals(before, shown(), step)
            assertEquals(shown(), heard, step)
        }
        after("the first page") { chat.onScreen(true) }
        after("older messages wanted") { chat.loadOlder() }
        after("older messages lost") { server.answer("$LIST?before=169", null) }
        after("typed") { chat.draft = "Yes" }
        after("sent") { chat.send() }
        after("busy") { server.answer(SEND, error(429, "BUSY")) }
        after("given up") { advanceTimeBy(5000); runCurrent(); server.answer(SEND, null); runCurrent(); advanceTimeBy(60_000) }
        after("tapped again") { chat.sendAgain("Yes, do it") }
        after("accepted, then refused") { server.answer(SEND, accepted(220)); server.answer(SEND, error(413, "TOO_LONG")) }
        after("a new chat") { chat.newChat() }
        after("accepted") { server.answer(NEW, newAccepted) }
        after("in the list") { server.answer("$LIST?after=218", page("new-chat-1-tapped")) }
        after("stopped") { chat.stop() }
        after("left the screen") { chat.onScreen(false) }
        after("stopped again") { chat.onScreen(true); chat.stop() }
        after("not stopped") { server.answer(stopOf(220), error(409, "TELEGRAM_REPLY")) }
        after("not connected") { server.answer("$LIST?after=219&seen=k7-155", null) }
        after("switched off") { chat.restart(); server.answer("$LIST?after=219", error(404, "CHAT_OFF")) }
        after("taken back") { chat.takeBack(chat.entries.single().clientId) }
        after("forgotten") { chat.forget() }
    }

    @Test fun a_tap_while_a_send_is_under_way_sends_nothing_twice() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.send("a"); runCurrent()
        chat.send("b"); chat.retry(); runCurrent()
        assertEquals(1, server.sent.size, "one try under way")
        // Lost: a tap in the pause ends the pause, and starts no second sender beside it.
        server.answer(SEND, null); runCurrent()
        chat.retry(); runCurrent(); advanceTimeBy(1000); runCurrent()
        assertEquals(List(2) { "a" to chat.entries.first().clientId }, server.sent)
    }

    @Test fun a_new_chat_in_an_empty_chat_does_nothing() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        // Before the first read nobody knows that it is empty.
        chat.newChat(); runCurrent()
        assertEquals(listOf(NEW), server.log)
        server.answer(NEW, newAccepted); runCurrent()
        server.answer(LIST, page("empty-chat-1-opened")); chat.onScreen(true); runCurrent()
        assertEquals(emptyList(), chat.entries)

        chat.newChat(); chat.send("/new"); runCurrent()
        assertEquals(emptyList(), chat.entries)
        assertEquals(1, server.sent.size)
        assertEquals("", chat.draft)
    }

    @Test fun an_older_page_with_a_running_reply_read_off_screen_drops_seen_on_return() = runTest {
        val server = ChatServer(LIST to page("reopened"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); runCurrent()
        chat.onScreen(false)
        server.answer("$LIST?before=169", page("older-1").with130Running()); runCurrent()
        assertTrue(chat.messages.single { it.id == 130L }.running)
        chat.onScreen(true); runCurrent()
        assertEquals("$LIST?after=129", server.log.last())
    }

    @Test fun a_message_that_did_not_change_stays_the_same_object() = runTest {
        // 106 is a running reply with a card: every read starts below it and brings it again.
        val waiting = "$LIST?after=105&seen="
        val server = ChatServer(LIST to page(messagesOf("app-1-building"), "k7-36", more = true))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val (question, reply) = chat.messages
        assertTrue(reply.parts.any { it is ChatPart.Surface })

        server.answer(waiting + "k7-36", page(messagesOf("app-1-building").drop(1), "k7-36a", more = false)); runCurrent()
        assertSame(reply, chat.messages.last(), "the same message again")
        chat.restart(); runCurrent()
        server.answer(waiting + "k7-36a", page(messagesOf("app-1-building"), "k7-36b", more = false)); runCurrent()
        assertSame(reply, chat.messages.last(), "after a restart")
        assertSame(question, chat.messages.first())
        chat.loadOlder(); server.answer("$LIST?before=105", page("first-page")); runCurrent()
        assertEquals(listOf(101L, 102L, 105L, 106L), chat.ids)
        assertSame(reply, chat.messages.last(), "with an older page")
        assertSame(question, chat.messages[2])

        // Each change of the reply is a new object, and only of that message.
        server.answer(waiting + "k7-36b", page("app-2-finished")); runCurrent()
        val grown = chat.messages.last()
        assertTrue(grown !== reply && grown != reply)
        assertSame(question, chat.messages[2])
        assertSame(reply.parts[0], grown.parts[0], "its first part did not change either")
    }

    private val closedCard = res(200, sample("app-2-finished").replace("\"state\": \"open\"", "\"state\": \"closed\", \"message\": \"This was answered or closed.\""))
    private fun Chat.card() = messages.single { it.id == 106L }.parts.filterIsInstance<ChatPart.Surface>().single()

    @Test fun the_reread_is_the_loops_own_read() = runTest {
        val waiting = "$LIST?after=106&seen=k7-37"
        val again = "$LIST?after=105&limit=1"
        val (server, chat) = opened(page("app-2-finished"))
        assertEquals("open", chat.card().state)

        // It ends the waiting read and goes first. The same message twice is one read, one that is not held is none.
        chat.reread(106); chat.reread(106); chat.reread(105); runCurrent()
        assertEquals(listOf(LIST, waiting, again), server.log)
        server.answer(again, closedCard); runCurrent()
        assertEquals(listOf(LIST, waiting, again, waiting), server.log)
        assertEquals("closed" to "This was answered or closed.", chat.card().state to chat.card().message)

        // Off screen it waits for the way back.
        chat.onScreen(false); chat.reread(106); runCurrent()
        assertEquals(4, server.log.size)
        chat.onScreen(true); runCurrent()
        assertEquals(again, server.log.last())
    }

    @Test fun a_card_read_as_closed_stays_closed() = runTest {
        val (server, chat) = opened(page("app-2-finished"))
        server.answer("$LIST?after=105&limit=1", closedCard); chat.reread(106); runCurrent()
        val held = chat.messages.single()
        // An answer that was made before the card closed comes in after it.
        server.answer("$LIST?after=106&seen=k7-37", page(messagesOf("app-2-finished"), "k7-38", more = false)); runCurrent()
        assertEquals("$LIST?after=106&seen=k7-38", server.log.last())
        assertEquals("closed", chat.card().state)
        assertSame(held, chat.messages.single())
    }

    @Test fun a_lost_reread_goes_out_again() = runTest {
        val waiting = "$LIST?after=106&seen=k7-37"
        val again = "$LIST?after=105&limit=1"
        val (server, chat) = opened(page(messagesOf("app-2-finished"), "k7-37", more = true))
        server.answer(again, null); server.answer(again, error(503, "NOT_READ"))
        chat.reread(106); runCurrent()
        assertEquals(ChatState.NOT_CONNECTED, chat.state)
        // It also survives a restart of the loop and an older page.
        chat.restart(); runCurrent()
        chat.loadOlder(); server.answer("$LIST?before=106", page("first-page")); runCurrent()
        assertFalse(chat.hasOlder)
        advanceTimeBy(1000); runCurrent()
        assertEquals(listOf(again, again, "$LIST?before=106", again), server.log.drop(2))

        // Its `rev` and `more` say nothing about the list: the read for news goes on with what it had.
        server.answer(again, res(200, closedCard.body.replace("k7-37", "other").replace("\"more\": false", "\"more\": true"))); runCurrent()
        assertEquals(waiting, server.log.last())
        assertEquals(ChatState.LIVE to "closed", chat.state to chat.card().state)
        assertFalse(chat.hasOlder)
    }

    @Test fun rereads_go_one_after_another_and_a_gone_message_takes_nothing() = runTest {
        val (server, chat) = opened(page("reopened"))
        val ids = (200L..209L).toList()
        // Each call finds the request of the one before under way, and leaves it alone.
        for (id in ids) { chat.reread(id); runCurrent() }
        assertEquals(listOf("$LIST?after=199&limit=1"), server.log.drop(2), "one request at a time")
        // 200 is gone: the server answers with the message after it, which is not taken in its place.
        val held = chat.messages
        val next = messagesOf("reopened").filter { it.id == 201L }.map { Json.parseToJsonElement(it.toString().replace("\"done\"", "\"failed\"")) }
        server.answer("$LIST?after=199&limit=1", page(next, "x", more = true))
        for (id in ids.drop(1)) server.answer("$LIST?after=${id - 1}&limit=1", page(emptyList(), "x", more = false))
        runCurrent()
        assertEquals(ids.map { "$LIST?after=${it - 1}&limit=1" } + "$LIST?after=218&seen=k7-152", server.log.drop(2))
        assertEquals(held, chat.messages)

        // A chat that was emptied reads nothing again.
        chat.reread(205); chat.forget(); chat.onScreen(true); runCurrent()
        assertEquals(LIST, server.log.last())
    }

    @Test fun a_reread_keeps_the_new_chat_line() = runTest {
        val (server, chat) = opened(page("app-2-finished"))
        server.answer(NEW, newAccepted); chat.newChat(); runCurrent()
        assertTrue(chat.entries.single().accepted)
        server.answer("$LIST?after=105&limit=1", closedCard); chat.reread(106); runCurrent()
        assertEquals("closed", chat.card().state)
        assertEquals(1, chat.entries.size, "only a complete answer ends the line")
    }

    @Test fun a_stop_right_after_a_reply_ended_does_not_stop_the_next_one() = runTest {
        val (server, chat) = opened(page("waiting"))
        val ended = messagesOf("waiting").filter { it.id == 225L }.map { Json.parseToJsonElement(it.toString().replace("\"status\":\"running\"", "\"status\":\"done\"")) }
        server.answer("$LIST?after=224&seen=k7-165", page(ended, "r2", more = false)); runCurrent()
        assertEquals(listOf(227L), chat.messages.filter { it.running }.map { it.id })
        // The finger was on its way to the reply that has just ended.
        chat.stop(); advanceTimeBy(499); chat.stop(); runCurrent()
        assertEquals(emptyList(), server.stops)
        advanceTimeBy(1); chat.stop(); runCurrent()
        assertEquals(listOf(stopOf(227)), server.stops)
    }

    @Test fun a_clock_set_back_ends_the_minute_and_leaves_stop_alive() = runTest {
        var skew = 3_600_000L
        val server = ChatServer(LIST to page("sent-2-comes-back"), *Array(40) { SEND to null })
        val chat = Chat(server.http, file, backgroundScope, StandardTestDispatcher(testScheduler), { currentTime + skew }, { true })
        chat.onScreen(true); runCurrent()
        chat.send("Yes, do it"); runCurrent()
        skew = 0
        advanceTimeBy(600_000); runCurrent()
        assertEquals(1, server.sent.size, "only a tap sends it now")
        assertFalse(chat.sending)
        chat.stop(); runCurrent()
        assertEquals(listOf(stopOf(108)), server.stops)
    }

    @Test fun a_final_refusal_lets_the_next_one_go_without_another_tap() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        chat.send("Too long"); chat.send("Next"); runCurrent()
        assertEquals(listOf("Too long"), server.sent.map { it.first })
        server.answer(SEND, error(413, "TOO_LONG")); runCurrent()
        assertEquals(listOf("Too long", "Next"), server.sent.map { it.first })
    }

    @Test fun a_send_without_an_answer_goes_again_off_screen() = runTest {
        val (server, chat) = opened(page("first-page"))
        server.answer(SEND, null); chat.send("Yes"); runCurrent()
        chat.onScreen(false); advanceTimeBy(1000); runCurrent()
        assertEquals(List(2) { "Yes" to chat.entries.single().clientId }, server.sent)
    }

    @Test fun a_read_after_a_lost_one_does_not_wait_for_news() = runTest {
        val (server, chat) = opened(page("first-page"))
        server.answer("$LIST?after=102&seen=k7-31", null); runCurrent()
        assertEquals(ChatState.NOT_CONNECTED, chat.state)
        advanceTimeBy(1000); runCurrent()
        assertEquals("$LIST?after=102", server.log.last())
        server.answer("$LIST?after=102", page(emptyList(), "k7-31", more = false)); runCurrent()
        assertEquals(ChatState.LIVE, chat.state)
        assertEquals("$LIST?after=102&seen=k7-31", server.log.last())
    }

    @Test fun back_on_screen_pair_this_phone_is_asked_anew() = runTest {
        val (server, chat) = opened(page("first-page"))
        chat.forget(); chat.forget()
        assertEquals(ChatState.NOT_PAIRED, chat.state)
        chat.onScreen(true)
        assertEquals(ChatState.LOADING, chat.state)
        server.answer(LIST, error(403, "DEVICE_TOKEN_REJECTED")); runCurrent()
        assertEquals(ChatState.NOT_PAIRED, chat.state)
    }

    @Test fun restart_reads_again_after_the_reading_ended() = runTest {
        // A login page on one network; the phone moves to another.
        val (server, chat) = opened(res(302, ""))
        assertEquals(ChatState.SIGN_IN, chat.state)
        server.answer(LIST, page("first-page")); chat.restart(); runCurrent()
        assertEquals(ChatState.LIVE, chat.state)
        chat.onScreen(false); chat.restart(); runCurrent()
        assertEquals(listOf(LIST, LIST, "$LIST?after=102&seen=k7-31"), server.log)
    }

    @Test fun restart_sends_at_once_what_waits_in_a_pause() = runTest {
        val server = ChatServer(SEND to null, SEND to null)
        val chat = chat(server)
        chat.send("Yes"); runCurrent(); advanceTimeBy(1000); runCurrent()
        assertEquals(2, server.sent.size)
        // The network is back in the middle of the 2 s pause.
        advanceTimeBy(500); chat.restart(); runCurrent()
        assertEquals(List(3) { "Yes" to chat.entries.single().clientId }, server.sent)
    }

    @Test fun a_message_read_as_a_new_chat_is_not_taken_for_sent() = runTest {
        val (server, chat) = opened(page("first-page"))
        server.answer(SEND, null)
        chat.send("/new and more"); chat.send("Hello"); runCurrent()
        val (first, hello) = chat.entries
        // Its answer was lost. The list shows the marker it made, with its client_id.
        val marker = Json.parseToJsonElement("""{"id":103,"role":"new","origin":"companion","status":"done","reply_to":null,"session":null,"at":"2026-12-22T13:25:00+00:00","activity":null,"client_id":"${first.clientId}","parts":[]}""")
        server.answer("$LIST?after=102&seen=k7-31", page(listOf(marker), "k7-32", more = false)); runCurrent()
        assertEquals(first.clientId, chat.messages.last().clientId)
        assertEquals(listOf(first, hello), chat.entries, "a marker is not the message")

        server.answer(SEND, res(202, sample("sent-slash-new-accepted"))); server.answer(SEND, accepted(105))
        advanceTimeBy(1000); runCurrent()
        assertEquals(listOf("/new and more", "/new and more", "Hello"), server.sent.map { it.first })
        assertEquals(listOf(hello.clientId to null), chat.entries.map { it.clientId to it.refusal })
        assertEquals(1, chat.messages.count { it.role == "new" })
    }

    @Test fun an_accepted_new_chat_is_followed_by_a_read_that_does_not_wait() = runTest {
        val (server, chat) = opened(page("first-page"))
        server.answer(NEW, newAccepted); chat.newChat(); runCurrent()
        assertEquals("$LIST?after=102", server.log.last())
        // Nothing changed on the server: the complete answer ends the line all the same.
        server.answer("$LIST?after=102", page(emptyList(), "k7-31", more = false)); runCurrent()
        assertEquals(emptyList(), chat.entries)
    }

    @Test fun what_was_not_sent_in_its_minute_goes_only_by_its_own_tap() = runTest {
        val server = ChatServer()
        val chat = chat(server)
        repeat(10) { server.answer(SEND, null) }   // after 0, 1, 3, 7 and 15 s, and after the tap at 30, 31, 33, 37 and 45 s
        chat.send("Yes, do it"); runCurrent(); advanceTimeBy(30_000); chat.send("And then?"); advanceTimeBy(30_000); runCurrent()
        assertEquals(listOf(true, true), chat.entries.map { it.setAside }, "the minute of the first one ends the run")
        assertFalse(chat.sending)
        val tries = server.sent.size

        // Neither Send nor "Try again" nor a change of network sends them.
        server.answer(SEND, accepted(104))
        chat.send("Hello"); chat.retry(); chat.restart(); runCurrent()
        assertEquals(listOf("Hello"), server.sent.drop(tries).map { it.first })
        // Its own tap sends one, for a minute from that tap.
        val old = chat.entries.first()
        repeat(6) { server.answer(SEND, null) }
        advanceTimeBy(3_600_000); chat.retry(old.clientId); runCurrent(); advanceTimeBy(59_000); runCurrent()
        assertTrue(chat.sending)
        assertEquals("Yes, do it" to old.clientId, server.sent.last())
        advanceTimeBy(1000); runCurrent()
        assertEquals(listOf(true, true, false), chat.entries.map { it.setAside })
    }

    @Test fun what_an_earlier_start_left_unsent_goes_only_by_its_own_tap() = runTest {
        val before = chat(ChatServer())
        before.send("Yes, do it"); before.newChat(); before.send("Hello"); runCurrent()

        val server = ChatServer()
        val chat = chat(server)
        assertEquals(listOf("Yes, do it" to true, "Hello" to true), chat.entries.map { it.text to it.setAside }, "the New chat is dropped")
        assertTrue(chat.newChatLost)
        assertEquals(chat.entries, chat(ChatServer()).entries, "and so it is in the file")
        server.answer(SEND, accepted(104))
        chat.send("Now"); runCurrent()
        assertEquals(listOf("Now"), server.sent.map { it.first })
        assertFalse(chat.newChatLost)
    }

    @Test fun a_new_chat_that_did_not_reach_the_server_is_dropped_and_said() = runTest {
        val server = ChatServer(LIST to page("first-page"))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        repeat(6) { server.answer(NEW, null) }
        chat.newChat(); chat.send("Hello"); runCurrent()
        assertFalse(chat.newChatLost)
        advanceTimeBy(60_000); runCurrent()
        assertEquals(listOf("Hello" to true), chat.entries.map { it.text to it.setAside }, "what was typed behind it does not go into the old chat")
        assertTrue(chat.newChatLost)
        assertEquals(emptyList(), server.sent.filter { it.first != null })

        // One that is refused is dropped as well, and what was typed behind it is set aside in the same way.
        server.answer(NEW, error(400, "BAD_REQUEST"))
        chat.newChat(); chat.send("Next"); runCurrent()
        assertTrue(chat.newChatLost)
        assertEquals(listOf("Hello" to true, "Next" to true), chat.entries.map { it.text to it.setAside })
        assertEquals(emptyList(), server.sent.filter { it.first != null })
        assertFalse(chat.sending)
    }

    @Test fun a_second_reread_of_one_message_asks_again() = runTest {
        val again = "$LIST?after=105&limit=1"
        val (server, chat) = opened(page("app-2-finished"))
        chat.reread(106); runCurrent()
        // Its answer is on the way when the card changes once more: that answer may be the older one.
        chat.reread(106); runCurrent()
        assertEquals(listOf(again, again), server.log.drop(2))
        server.answer(again, closedCard); runCurrent()
        assertEquals("closed", chat.card().state)
        assertEquals("$LIST?after=106&seen=k7-37", server.log.last())
    }

    @Test fun a_reread_after_the_reading_ended_waits_for_the_next_start() = runTest {
        val (server, chat) = opened(page("app-2-finished"))
        server.answer("$LIST?after=106&seen=k7-37", error(404, "CHAT_OFF")); runCurrent()
        chat.reread(106); runCurrent()
        assertEquals(2, server.log.size)
        assertEquals(ChatState.OFF, chat.state)
        chat.onScreen(true); runCurrent()
        assertEquals("$LIST?after=105&limit=1", server.log.last())
    }

    @Test fun an_answer_without_news_that_comes_at_once_is_not_asked_for_again_at_once() = runTest {
        val waiting = "$LIST?after=102&seen=k7-31"
        val nothingNew = page(emptyList(), "k7-31", more = false)
        val (server, _) = opened(page("first-page"))
        repeat(3) { server.answer(waiting, nothingNew) }
        runCurrent(); advanceTimeBy(299); runCurrent()
        assertEquals(2, server.log.size)
        advanceTimeBy(1); runCurrent()
        assertEquals(3, server.log.size)
        advanceTimeBy(600); runCurrent()
        assertEquals(5, server.log.size)
        // An answer that was waited for is followed at once.
        advanceTimeBy(20_000); server.answer(waiting, nothingNew); runCurrent()
        assertEquals(6, server.log.size)
    }

    @Test fun where_a_page_was_read_an_answer_without_the_chat_counts_as_no_connection() = runTest {
        for (answer in listOf(res(404, "Not Found"), res(405, ""))) {
            file.delete()
            val (server, chat) = opened(page("first-page"))
            server.answer(SEND, answer); server.answer(SEND, accepted(104))
            chat.send("Yes"); runCurrent()
            assertEquals(ChatState.LIVE to listOf(false), chat.state to chat.entries.map { it.setAside })
            advanceTimeBy(1000); runCurrent()
            assertEquals(104L, chat.entries.single().replyId)
            server.answer("$LIST?after=102&seen=k7-31", answer); runCurrent()
            assertEquals(ChatState.NOT_CONNECTED, chat.state)
            advanceTimeBy(1000); runCurrent()
            assertEquals("$LIST?after=102", server.log.last())
        }
    }

    @Test fun a_first_read_without_the_chat_says_no_chat_and_sets_aside() = runTest {
        for (answer in listOf(res(404, "Not Found"), res(405, ""))) {
            file.delete()
            val server = ChatServer(LIST to answer)
            val chat = chat(server)
            chat.send("Yes"); chat.onScreen(true); runCurrent()
            assertEquals(ChatState.NO_CHAT to listOf(true), chat.state to chat.entries.map { it.setAside })
            advanceTimeBy(3_600_000); runCurrent()
            assertEquals(listOf(LIST), server.log.filter { it.startsWith(LIST) })
        }
    }

    @Test fun a_reply_can_be_stopped_whatever_its_origin_unless_it_is_telegrams() = runTest {
        for (origin in listOf("phone", "companion", "watch", "telegram")) {
            val chat = chat(ChatServer(LIST to res(200, sample("sent-2-comes-back").replace("\"phone\"", "\"$origin\""))))
            chat.onScreen(true); runCurrent()
            assertEquals(if (origin == "telegram") ChatButton.SEND_OFF else ChatButton.STOP, chat.button, origin)
            chat.onScreen(false)
        }
    }

    @Test fun after_forget_the_next_server_is_asked_as_a_first_one() = runTest {
        val (server, chat) = opened(page("first-page"))
        server.answer(NEW, error(400, "BAD_REQUEST")); chat.newChat(); runCurrent()
        assertTrue(chat.newChatLost)
        chat.forget()
        assertFalse(chat.newChatLost)
        // It is paired again, with a server that has no chat: nothing read before says that there is one.
        server.answer(LIST, res(404, "Not Found")); chat.onScreen(true); runCurrent()
        assertEquals(ChatState.NO_CHAT, chat.state)
    }

    // ------------------------------------------------------------------ the current conversation

    private fun row(id: Long, role: String, session: String?, status: String = "done", origin: String = "phone", clientId: String? = null) =
        """{"id":$id,"role":"$role","origin":"$origin","status":"$status","reply_to":null,"client_id":${clientId?.let { "\"$it\"" }},"session":${session?.let { "\"$it\"" }},"at":"2026-01-05T09:00:00+00:00","activity":null,"steps":null,"parts":[]}"""
    private fun from(start: Long, rev: String, vararg rows: String, more: Boolean = false) =
        res(200, """{"rev":"$rev","start":$start,"reset":false,"more":$more,"messages":[${rows.joinToString()}]}""")

    @Test fun a_new_conversation_takes_the_place_of_the_old_one_whose_reply_is_still_followed() = runTest {
        val old = row(2, "assistant", "s1", "running")
        val server = ChatServer(LIST to from(1, "a", row(1, "user", "s1"), old, more = true))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertFalse(chat.hasOlder, "what is older belongs to another conversation")
        server.answer("$LIST?after=1&seen=a", from(3, "b", old, row(3, "new", null))); runCurrent()
        assertEquals(emptyList(), chat.shown)
        assertEquals(listOf(2L), chat.previous.map { it.id })
        assertEquals(ChatButton.SEND_OFF, chat.button)
        chat.newChat(); assertEquals(emptyList(), chat.entries, "it is new already")
        server.answer("$LIST?after=1&seen=b", from(4, "c", old, row(3, "new", null), row(4, "user", "s2"), row(5, "assistant", "s2", "running"))); runCurrent()
        assertEquals(listOf(4L, 5L), chat.ids)
        // Each reply has its own Stop.
        advanceTimeBy(501)
        assertEquals(ChatButton.STOP, chat.button)
        chat.stop(chat.previous.single()); runCurrent()
        assertEquals(stopOf(2), server.log.last())
        assertTrue(chat.isStopping(chat.previous.single()))
        server.answer("$LIST?after=1&seen=c", from(4, "d", row(2, "assistant", "s1", "stopped"), row(4, "user", "s2"), row(5, "assistant", "s2", "running"))); runCurrent()
        assertEquals(emptyList(), chat.previous)
        assertEquals(ChatButton.STOP, chat.button)
        assertEquals("$LIST?after=4", server.log.last().substringBefore("&"))
        chat.forget()
        assertNull(chat.start)
    }

    @Test fun whoever_listens_hears_of_an_answer_when_all_of_it_is_there() = runTest {
        val server = ChatServer(LIST to from(1, "a", row(1, "user", "s1"), row(2, "assistant", "s1")))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.send("Hi"); runCurrent()
        val heard = mutableListOf<Pair<Long?, List<Long>>>(); chat.onChange { heard += chat.start to chat.ids }
        server.answer("$LIST?after=2&seen=a", from(3, "b", row(3, "user", "s2", clientId = chat.entries.single().clientId), row(4, "assistant", "s2"))); runCurrent()
        assertEquals(emptyList(), chat.entries)
        assertEquals(setOf(3L to listOf(3L, 4L)), heard.toSet())
    }

    @Test fun a_long_way_to_the_current_conversation_is_taken_up_where_it_broke_off() = runTest {
        val server = ChatServer(LIST to from(1, "a", row(1, "user", "s1"), row(2, "assistant", "s1")))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.send("Hello"); server.answer(SEND, null); runCurrent()
        val sent = server.sent.single().second!!
        server.answer("$LIST?after=2&seen=a", from(9, "b", row(3, "user", "s1", clientId = sent), row(4, "assistant", "s1"), more = true))
        server.answer("$LIST?after=4", null); runCurrent()
        assertEquals(emptyList(), chat.ids)
        assertEquals(emptyList(), chat.entries, "Nous has it, although it is not shown here")
        // Not from the beginning of the new conversation: what lies between can be a reply that still runs.
        server.answer("$LIST?after=4", from(9, "c", row(8, "assistant", "s1", "running"), row(9, "user", "s2"), row(10, "assistant", "s2"))); advanceTimeBy(1_001); runCurrent()
        assertEquals(listOf(9L, 10L), chat.ids)
        assertEquals(listOf(8L), chat.previous.map { it.id })
        assertFalse(chat.hasOlder)
    }

    @Test fun a_second_stop_for_the_previous_conversation_does_not_reach_its_next_reply() = runTest {
        val first = row(2, "assistant", "s1", "running"); val next = row(4, "assistant", "s1", "running")
        val server = ChatServer(LIST to from(5, "a", row(1, "user", "s1"), first, row(3, "user", "s1"), next, row(5, "new", null)))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals(listOf(2L, 4L), chat.previous.map { it.id })
        chat.stop(chat.previous.first()); runCurrent()
        server.answer("$LIST?after=1&seen=a", from(5, "b", row(2, "assistant", "s1", "stopped"), row(3, "user", "s1"), next, row(5, "new", null))); runCurrent()
        assertEquals(listOf(4L), chat.previous.map { it.id })
        chat.stop(chat.previous.first()); runCurrent()
        assertEquals(listOf(stopOf(2)), server.log.filter { it.endsWith("/stop") })
        advanceTimeBy(501); chat.stop(chat.previous.first()); runCurrent()
        assertEquals(listOf(stopOf(2), stopOf(4)), server.log.filter { it.endsWith("/stop") })
    }

    @Test fun older_pages_end_at_the_beginning_of_the_conversation() = runTest {
        val server = ChatServer(LIST to from(3, "a", row(5, "user", "s2"), row(6, "assistant", "s2"), more = true))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertTrue(chat.hasOlder)
        chat.loadOlder(); server.answer("$LIST?before=5", from(3, "a", row(1, "user", "s1"), row(2, "assistant", "s1"), row(3, "user", "s2"), row(4, "assistant", "s2"), more = true)); runCurrent()
        assertEquals(listOf(3L, 4L, 5L, 6L), chat.ids)
        assertFalse(chat.hasOlder)
    }

    @Test fun an_older_page_that_comes_after_a_new_conversation_began_is_not_taken() = runTest {
        val server = ChatServer(LIST to from(3, "a", row(5, "user", "s2"), row(6, "assistant", "s2"), more = true))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        chat.loadOlder(); server.answer("$LIST?before=5", from(7, "b", row(3, "user", "s2"), row(4, "assistant", "s2"))); runCurrent()
        assertEquals(listOf(5L, 6L), chat.ids)
        assertFalse(chat.loadingOlder)
        chat.loadOlder(); server.answer("$LIST?after=6&seen=a", from(7, "b", row(7, "new", null))); runCurrent()
        assertFalse(chat.loadingOlder)
        server.answer("$LIST?before=5", from(7, "b", row(4, "assistant", "s2"))); runCurrent()
        assertEquals(emptyList(), chat.shown)
    }
}
