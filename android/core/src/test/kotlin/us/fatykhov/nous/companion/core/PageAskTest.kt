package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.io.IOException
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** A page asks Nous something: what may be asked, when the person is asked, what is sent, and what the page gets back. */
@OptIn(ExperimentalCoroutinesApi::class)
class PageAskTest {
    private fun TestScope.pass(ms: Long) { advanceTimeBy(ms); runCurrent() }

    @Test fun `what may be sent, and nothing in it is changed`() {
        for ((written, seen) in listOf("What blocks this?" to "What blocks this?", " \n What?\n\n " to "What?", "a\nb" to "a\nb", "What?\u00A0" to "What?\u00A0", "\uD83D\uDC69\u200D\uD83C\uDF3E beds" to "\uD83D\uDC69\u200D\uD83C\uDF3E beds",
            "x".repeat(500) to "x".repeat(500), " ".repeat(90) + "x".repeat(500) to "x".repeat(500), "1\n2\n3\n4\n5\n6\n7\n8\n9\n10" to "1\n2\n3\n4\n5\n6\n7\n8\n9\n10", "a /new" to "a /new", "\u05D1\u05D2" to "\u05D1\u05D2")) assertEquals(seen, Pages.message(written))
        for (odd in listOf("", " \n ", "x".repeat(501), "\uD83D\uDC69".repeat(251), "1\n2\n3\n4\n5\n6\n7\n8\n9\n10\n11", "/new", "\n /between", "What?\uFEFF", "a\tb", "a\rb", "a\u0000b", "a\u007Fb", "a\u0085b", "a\u00ADb", "a\u200Bb", "a\u202Eb", "a\u2066b", "a\u2028b", "a\u2029b",
            "a\uE000b", "a\uD800b", "a\uDC00", "a\uDB40\uDC41b")) assertNull(Pages.message(odd), odd.map { it.code.toString(16) }.toString())
    }

    private val said = mutableListOf<String>(); private val shown = mutableListOf<String?>(); private val notes = mutableListOf<PageNote?>(); private val sent = mutableListOf<String>(); private val links = mutableListOf<String>()
    private var free = true
    private val good = PageReply(buildJsonObject { put("text", "The **seeds** are late."); put("more", false) })
    private fun TestScope.page(open: Boolean = true, ask: suspend (StateFlow<Boolean>) -> PageReply = { good }): PageTalk {
        val talk = PageTalk(backgroundScope, { said += it }, {}, { links += it }, {}, nous = PageAsking({ free }, { shown += it }, { notes += it }) { text, front -> sent += text; ask(front) })
        talk.heard("""{"type":"loaded","page":true}"""); if (open) { talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}""") }
        return talk
    }
    private fun PageTalk.ask(id: Any, text: String = "What blocks this?", pressed: String = "true") = heard(JsonObject(mapOf("type" to JsonPrimitive("ask"), "id" to Json.parseToJsonElement("$id"), "pressed" to Json.parseToJsonElement(pressed), "text" to JsonPrimitive(text))).toString())
    private fun codes() = said.filter { "\"answer\"" in it }.map { val o = Json.parseToJsonElement(it) as JsonObject; "${o["id"]} ${o["code"]?.stringOrNull ?: "ok"}" }

    @Test fun `nothing goes to Nous before Send, and then what was shown`() = runTest {
        val talk = page(); assertTrue(said[0].endsWith(""","can":["ask"]}"""), said[0])
        talk.ask(3, "  What blocks this?\n"); pass(60_000)
        assertEquals(listOf<String?>("What blocks this?"), shown); assertEquals(emptyList(), sent); assertEquals(emptyList(), codes())
        talk.send(); talk.send(); assertEquals(PageNote.ANSWERING, notes.last()); runCurrent()
        assertEquals(listOf("What blocks this?"), sent); assertEquals(listOf("What blocks this?", null), shown); assertNull(notes.last())
        assertEquals("""{"type":"answer","id":3,"ok":true,"data":{"text":"The **seeds** are late.","more":false}}""", said.last { "answer" in it })
        talk.send(); talk.cancel(); runCurrent(); assertEquals(1, sent.size); assertEquals(1, codes().size)
    }

    @Test fun `a page that may not ask, and one that nobody pressed`() = runTest {
        val none = PageTalk(backgroundScope, { said += it }, {}, {}, {}, listOf("week"))
        none.heard("""{"type":"loaded","page":true}"""); assertTrue(said[0].endsWith(""","can":["query"]}"""), said[0]); none.ask(1); none.ask(2, "/new")
        assertEquals(listOf("1 unavailable", "2 unavailable"), codes()); said.clear()
        val talk = page(); for (id in listOf("-1", "1.5", "\"3\"", "null", "{}")) talk.ask(id)
        assertEquals(emptyList(), codes(), "no id, no answer")
        for ((i, pressed) in listOf("false", "null", "1", "{}").withIndex()) talk.ask(i, pressed = pressed)
        talk.heard("""{"type":"ask","id":4,"text":"What?"}"""); talk.heard("""{"type":"ask","id":5,"pressed":true}"""); talk.heard("""{"type":"ask","id":6,"pressed":true,"text":["What?"]}"""); talk.ask(7, "/new")
        assertEquals((0..7).map { "$it refused" }, codes()); assertEquals(emptyList(), shown)
    }

    @Test fun `one at a time, only in sight, ready and connected`() = runTest {
        val talk = page(open = false); talk.ask(1); assertEquals("1 busy", codes().last(), "not ready")
        talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}""")
        talk.see(false); talk.ask(2); assertEquals("2 busy", codes().last()); talk.see(true)
        free = false; talk.ask(3); assertEquals("3 busy", codes().last(), "a link is asked about, or a New chat is on its way"); free = true
        talk.online(false); talk.ask(4); assertEquals("4 failed", codes().last()); talk.online(true)
        assertEquals(emptyList(), shown)
        talk.ask(5); talk.ask(6); assertEquals("6 busy", codes().last()); assertEquals(listOf<String?>("What blocks this?"), shown)
        talk.see(false); talk.online(false); talk.see(true); talk.online(true); assertEquals("6 busy", codes().last(), "it still stands there"); talk.send(); runCurrent(); assertEquals("5 ok", codes().last())
    }

    @Test fun `after Cancel ten seconds of peace`() = runTest {
        val talk = page(); talk.ask(1); talk.cancel(); talk.cancel()
        assertEquals(listOf("1 cancelled"), codes()); assertEquals(listOf("What blocks this?", null), shown)
        pass(9_900); talk.ask(2); talk.send(); runCurrent(); assertEquals("2 busy", codes().last()); assertEquals(emptyList(), sent)
        pass(200); talk.ask(3); assertEquals("What blocks this?", shown.last()); talk.send(); runCurrent(); assertEquals("3 ok", codes().last())
        talk.ask(4); assertEquals("What blocks this?", shown.last(), "none after an answer")
    }

    @Test fun `queries go on while Nous answers, and no second message goes out`() = runTest {
        val answer = CompletableDeferred<PageReply>()
        val talk = PageTalk(backgroundScope, { said += it }, {}, {}, {}, listOf("week"), PageAsking({ true }, {}, { notes += it }) { _, _ -> answer.await() }) { _, _ -> CallResult(true, Json.parseToJsonElement("""{"data":1}"""), "") }
        talk.heard("""{"type":"loaded","page":true}"""); talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}"""); assertTrue(said[0].endsWith(""","can":["query","ask"]}"""), said[0])
        talk.ask(1); talk.send(); runCurrent(); talk.heard("""{"type":"query","id":2,"query":"week","inputs":{}}"""); talk.ask(3); runCurrent()
        assertEquals(setOf("2 ok", "3 busy"), codes().toSet()); assertEquals(PageNote.ANSWERING, notes.last())
        answer.complete(PageReply(null, "failed")); runCurrent(); assertEquals("1 failed", codes().last()); assertEquals(PageNote.NO_ANSWER, notes.last())
        talk.ask(4); assertNull(notes.last(), "the next one begins anew")
    }

    @Test fun `the page hears nothing after it is gone`() = runTest {
        val talk = page { delay(1_000); good }; talk.ask(1); talk.send(); runCurrent(); talk.stop(); pass(5_000); assertEquals(emptyList(), codes())
        val other = page(); other.ask(1); other.stop(); other.send(); runCurrent(); assertEquals(1, sent.size, "it was not sent")
    }

    // What goes to Nous

    private val calls = mutableListOf<Pair<Long, String>>(); private val heard = mutableListOf<Int>(); private val front = MutableStateFlow(true); private var token = true; private var slept = 0L
    private fun ok(body: String, status: Int = 200) = Http.Response(status, body, emptyMap())
    private fun no(status: Int, code: String? = "NOPE") = Http.Response(status, if (code == null) "<html>" else """{"error":{"code":"$code","message":"secret words"}}""", emptyMap())
    private fun TestScope.nous(post: suspend (Int) -> Http.Response = { ok("""{"id":7}""", 202) }, get: suspend (Int) -> Http.Response) = PageAsk(object : Http {
        override suspend fun get(path: String): Http.Response { calls += testScheduler.currentTime to "GET $path"; return get(calls.count { "GET" in it.second }) }
        override suspend fun postJson(path: String, body: String): Http.Response { calls += testScheduler.currentTime to "POST $path $body"; return post(calls.count { "POST" in it.second }) }
        override suspend fun putJson(path: String, body: String) = error("not used")
        override suspend fun delete(path: String) = error("not used")
        override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = error("not used")
    }, backgroundScope, { token }, { testScheduler.currentTime + slept }) { heard += it.status }
    private val done = """{"status":"done","text":"Late seeds.","more":true}"""
    private fun PageReply.line() = data?.toString() ?: (code + if (refused) " refused" else "")

    @Test fun `the message and its answer`() = runTest {
        val nous = nous { if (it < 3) ok("""{"status":"running"}""") else ok(done) }
        assertEquals("""{"text":"Late seeds.","more":true}""", nous.ask("main:nous:page:ab12", 3, "Line \"1\"\nLine 2", front).line())
        val (post, gets) = calls.map { it.second }.partition { "POST" in it }
        val body = Json.parseToJsonElement(post.single().removePrefix("POST /conversation/messages ")) as JsonObject
        assertEquals(setOf("page", "client_id"), body.keys); assertEquals("""{"surface":"main:nous:page:ab12","version":3,"text":"Line \"1\"\nLine 2"}""", body["page"].toString())
        assertEquals(List(3) { "GET /conversation/messages/7/page-answer" }, gets); assertEquals(listOf(0L, 300, 600), calls.drop(1).map { it.first }, "never without a break")
        nous.ask("main:nous:page:ab12", 3, "Again", front); assertEquals(2, calls.mapNotNull { JsRegex.compile("\"client_id\":\"([^\"]+)\"").find(it.second)?.groupValues?.get(1) }.toSet().size, "a new id for each press")
    }

    @Test fun `lost on the way it goes out again as the same message, for a minute`() = runTest {
        val nous = nous({ n -> when (n) { 1 -> throw IOException(); 2 -> no(502, null); 3 -> no(503, "PROOF_NOT_CHECKED"); 4 -> no(403, "OWNER_PROOF_REQUIRED"); else -> ok("""{"id":7}""", 202) } }) { ok(done) }
        assertTrue(nous.ask("a", 1, "What?", front).data != null); assertEquals(1, calls.filter { "POST" in it.second }.map { it.second }.toSet().size); assertEquals(listOf(0L, 1_000, 3_000, 7_000, 15_000), calls.dropLast(1).map { it.first })
        calls.clear(); val from = testScheduler.currentTime
        val lost = nous({ throw IOException() }) { error("not asked") }.ask("a", 1, "What?", front)
        assertEquals("failed", lost.line(), "nobody knows whether it arrived"); assertEquals(listOf(0L, 1_000, 3_000, 7_000, 15_000, 30_000, 45_000), calls.map { it.first - from }); assertEquals(emptyList(), heard)
    }

    @Test fun `after a sleep of the device an old message does not go out`() = runTest {
        nous({ slept += 120_000; throw IOException() }) { error("not asked") }.ask("a", 1, "What?", front); assertEquals(1, calls.size)
    }

    @Test fun `when Nous takes no message`() = runTest {
        for ((status, line) in listOf(429 to "busy refused", 403 to "unavailable refused", 404 to "unavailable refused", 400 to "refused refused", 422 to "refused refused", 413 to "failed refused", 409 to "failed refused", 302 to "failed", 200 to "failed")) {
            calls.clear(); heard.clear()
            assertEquals(line, nous({ no(status) }) { error("not asked") }.ask("a", 1, "What?", front).line(), "$status"); assertEquals(1, calls.size); assertEquals(listOf(status), heard, "the chat may have to know")
        }
        token = false; assertEquals("unavailable refused", nous({ no(403, "OWNER_PROOF_REQUIRED") }) { error("not asked") }.ask("a", 1, "What?", front).line(), "not paired any more")
    }

    @Test fun `how the wait for the answer ends`() = runTest {
        for (end in listOf(ok("""{"status":"failed"}"""), ok("""{"status":"stopped"}"""), ok("""{"status":"interrupted"}"""), ok("""{"status":"done"}"""), ok("""{"status":7}"""), ok("<html>"), ok("[]"), no(400), no(403), no(404), no(401, null), no(302, null))) {
            calls.clear(); assertEquals("failed", nous { end }.ask("a", 1, "What?", front).line(), "${end.status} ${end.body}"); assertEquals(2, calls.size, "${end.status} ${end.body}")
        }
        calls.clear(); val from = testScheduler.currentTime
        val back = nous { when (it) { 1 -> throw IOException(); 2 -> no(502, null); 3 -> no(404, null); 4 -> no(503); else -> ok("""{"status":"done","text":"","more":true}""") } }
        assertEquals("""{"text":"","more":true}""", back.ask("a", 1, "What?", front).line(), "an answer without words is an answer"); assertEquals(8_000, testScheduler.currentTime - from)
    }

    @Test fun `ten minutes, and not while the page is out of sight`() = runTest {
        val from = testScheduler.currentTime
        assertEquals("failed", nous { delay(20_000); ok("""{"status":"running"}""") }.ask("a", 1, "What?", front).line()); assertTrue(testScheduler.currentTime - from in 600_000..621_000)
        calls.clear(); var ready = false
        val got = backgroundScope.async { nous { if (ready) ok(done) else { delay(20_000); ok("""{"status":"running"}""") } }.ask("a", 1, "What?", front) }
        pass(30_000); front.value = false; pass(20_000); val asked = calls.size; pass(300_000); assertEquals(asked, calls.size, "it rests")
        ready = true; front.value = true; runCurrent(); assertTrue(got.isCompleted); assertEquals("""{"text":"Late seeds.","more":true}""", got.await().line())
        calls.clear(); val late = backgroundScope.async { nous { delay(20_000); ok("""{"status":"running"}""") }.ask("a", 1, "What?", front) }
        pass(30_000); front.value = false; pass(700_000); val before = calls.size; front.value = true; runCurrent(); assertEquals("failed", late.await().line()); assertEquals(before, calls.size, "the ten minutes ran on")
    }

    /** The messages that server, web and app agreed on. */
    @Test fun `the shared messages`() = runTest {
        val all = Json.parseToJsonElement(RepoFiles.root.resolve("tests/fixtures/a2ui_page_messages.json").readText()) as JsonObject
        fun all(name: String) = all[name] as JsonObject
        fun texts(name: String) = (all[name] as JsonArray).map { it.stringOrNull!! }
        for (good in texts("askGoodTexts")) assertEquals(good, Pages.message(good))
        for (odd in texts("askRefusedTexts")) assertNull(Pages.message(odd), odd)
        assertEquals(all("askTrim")["text"]!!.stringOrNull, Pages.message(all("askTrim")["input"]!!.stringOrNull!!))

        val got = mutableListOf(all("askRunning"), all("askDone")); val frame = all("askFrame"); val text = all("ask")["text"]!!.stringOrNull!!
        val nous = nous({ ok(all("askAccepted").toString(), 202) }) { ok(got.removeAt(0).toString()) }
        fun talk() = PageTalk(backgroundScope, { said += it }, {}, {}, {}, Pages.words(frame["queries"]), PageAsking({ true }, { shown += it }, {}) { words, front -> nous.ask("sample", 1, words, front) }).also { talk ->
            talk.data(all("askInit")["data"]!!); talk.heard("""{"type":"loaded","page":true}"""); talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}""")
            talk.heard(JsonObject(all("ask") + ("pressed" to JsonPrimitive(true))).toString())
        }
        talk().cancel(); assertEquals(all["askInit"], Json.parseToJsonElement(said[0])); assertEquals(all["askCancelled"], Json.parseToJsonElement(said.last { "answer" in it }))
        said.clear(); shown.clear(); talk().send(); pass(1_000); assertEquals(listOf(text, null), shown); assertEquals(all["askAnswer"], Json.parseToJsonElement(said.last { "answer" in it }))
        val body = Json.parseToJsonElement(calls.first().second.removePrefix("POST /conversation/messages ")) as JsonObject
        assertEquals(all("askSend")["page"], body["page"]); assertEquals(all("askSend").keys, body.keys); assertEquals("GET /conversation/messages/42/page-answer", calls.last().second)
    }

    @Test fun `what was sent goes out also when the page is closed, but not after the pairing has ended`() = runTest {
        val nous = nous({ n -> if (n < 3) throw IOException() else ok("""{"id":7}""", 202) }) { error("nobody waits for it") }
        val page = backgroundScope.launch { nous.ask("a", 1, "What?", front) }; runCurrent(); page.cancel(); pass(60_000)
        assertEquals(3, calls.size); assertFalse(calls.any { "GET" in it.second })
        calls.clear(); val lost = nous({ throw IOException() }) { error("not asked") }
        backgroundScope.launch { lost.ask("a", 1, "What?", front) }; pass(5_000); val before = calls.size; lost.clear(); pass(60_000); assertEquals(before, calls.size)
    }
}
