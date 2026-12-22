@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import java.io.IOException
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse

/**
 * Answers each request with its next scripted answer; null is a lost one. A request without an
 * answer waits until [answer] brings one, as a read does while there is no news.
 */
private class ChatServer(vararg answers: Pair<String, Http.Response?>) {
    private val left = MutableStateFlow(answers.asList())
    val http = ScriptedHttp { method, path ->
        val request = "$method $path"
        val next = left.first { all -> all.any { it.first == request } }.first { it.first == request }
        left.value -= next
        next.second ?: throw IOException("connection lost")
    }
    val log: List<String> get() = http.log
    fun answer(request: String, with: Http.Response?) { left.value += request to with }
}

private const val LIST = "GET /conversation/messages"

private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())
private fun error(status: Int, code: String) = res(status, """{"error":{"code":"$code","message":"Words for $code."}}""")

/** A file of `src/test/resources/chat`: answers in the format of docs/reference/companion-chat.md. */
private fun sample(name: String): String = ChatTest::class.java.getResource("/chat/$name.json")!!.readText()
private fun messagesOf(name: String): List<JsonElement> = Json.parseToJsonElement(sample(name)).jsonObject["messages"]!!.jsonArray
private fun page(name: String) = res(200, sample(name))
private fun page(messages: List<JsonElement>, rev: String, more: Boolean) =
    res(200, """{"rev":"$rev","reset":false,"more":$more,"messages":${JsonArray(messages)}}""")

private fun TestScope.chat(server: ChatServer, token: Boolean = true) =
    Chat(server.http, backgroundScope, StandardTestDispatcher(testScheduler), { currentTime }, { token })

private val Chat.ids get() = messages.map { it.id }

class ChatTest {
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
        val server = ChatServer(*story.map { (request, name) -> request to page(name) }.toTypedArray())
        val chat = chat(server)
        chat.onScreen(true); runCurrent()

        assertEquals(story.map { it.first } + "$LIST?after=229&seen=m2-4", server.log)
        assertEquals((101L..229L).toList(), chat.ids)
        // The server's list is the last state it sent of each message; read in one page it must be the same list.
        val last = story.flatMap { (_, name) -> messagesOf(name) }.associateBy { it.jsonObject["id"].toString().toLong() }
        val whole = chat(ChatServer(LIST to page(last.toSortedMap().values.toList(), "r", more = false)))
        whole.onScreen(true); runCurrent()
        assertEquals(whole.messages, chat.messages)
        assertEquals(ChatState.LIVE, chat.state)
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

    @Test fun a_page_with_one_unreadable_message_is_not_taken() = runTest {
        val broken = sample("growing-1").replace("\"id\": 104", "\"id\": null")
        val server = ChatServer(LIST to page("first-page"), "$LIST?after=102&seen=k7-31" to res(200, broken))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals(ChatState.NOT_CONNECTED, chat.state)
        assertEquals(listOf(101L, 102L), chat.ids)
    }

    @Test fun unknown_role_status_and_part_survive() = runTest {
        val server = ChatServer(LIST to res(200, """{"rev":"r 1&x","reset":false,"more":false,"later":1,"messages":[
            {"id":9,"role":"result","origin":"watch","status":"paused","reply_to":null,"client_id":null,"session":null,"later":{},
             "at":"2026-01-05T09:00:00+00:00","activity":{"state":"dreaming"},
             "parts":[{"type":"clip","url":"u"},{"type":"text","text":"Found."},{"type":"surface","surface_id":"s","title":"","kind":"poll"}]}]}"""))
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        val parts = listOf(ChatPart.Unknown("clip"), ChatPart.Text("Found."), ChatPart.Surface("s", "", "poll", "open", null))
        assertEquals(listOf(ChatMessage(9, "result", "watch", "paused", null, null, null, "2026-01-05T09:00:00+00:00", "dreaming", parts)), chat.messages)
        // An unknown status counts as finished, and `rev` is given back as it came.
        assertEquals("$LIST?after=9&seen=r%201%26x", server.log.last())
    }

    @Test fun reset_drops_what_is_held_and_takes_the_page() = runTest {
        val newest = res(200, sample("reopened").replace("\"reset\": false", "\"reset\": true"))
        val server = ChatServer(LIST to page("first-page"), "$LIST?after=102&seen=k7-31" to newest)
        val chat = chat(server)
        chat.onScreen(true); runCurrent()
        assertEquals((169L..218L).toList(), chat.ids)
        // `more` means older messages here, so nothing is read on.
        assertEquals(listOf(LIST, "$LIST?after=102&seen=k7-31", "$LIST?after=218&seen=k7-152"), server.log)
    }

    @Test fun reading_on_cut_off_keeps_the_old_seen() = runTest {
        val requests = listOf(
            LIST to page("sent-2-comes-back"),
            "$LIST?after=107&seen=k7-39" to page("missed-1"),
            "$LIST?after=157" to null,
            "$LIST?after=157&seen=k7-39" to page("missed-2"),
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

        for (answer in listOf(error(503, "NOT_READ"), res(503, login), res(500, ""), res(400, ""), res(200, "{}"))) {
            val (server, chat) = answered(answer, token = true)
            assertEquals(ChatState.NOT_CONNECTED, chat.state, "${answer.status} ${answer.body}")
            advanceTimeBy(1000); runCurrent()
            assertEquals(listOf(LIST, read, read), server.log, "is asked again")
        }

        val ends = listOf(
            Triple(error(404, "CHAT_OFF"), true, ChatState.OFF),
            Triple(res(404, "Not Found"), true, ChatState.NO_CHAT),
            Triple(res(405, ""), true, ChatState.NO_CHAT),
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
            assertEquals(Regex("Words for [A-Z_]+\\.").find(answer.body)?.value, chat.reason, case)
            chat.restart(); advanceTimeBy(3_600_000); runCurrent()
            assertEquals(listOf(LIST, read), server.log, "$case ends the reading")
            chat.onScreen(false); chat.onScreen(true); runCurrent()
            assertEquals(3, server.log.size, "$case, on screen again")
            assertFalse("seen" in server.log.last(), "$case, on screen again without seen")
            chat.retry(); runCurrent()
            assertEquals(4, server.log.size, "$case, tried again")
        }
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
        repeat(3) { server.answer(waiting, null) }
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
}
