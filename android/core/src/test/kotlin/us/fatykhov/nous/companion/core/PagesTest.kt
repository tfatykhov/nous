package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import java.time.ZoneId
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

@OptIn(ExperimentalCoroutinesApi::class)
class PagesTest {
    private val said = mutableListOf<String>(); private val states = mutableListOf<PageStatus>(); private val links = mutableListOf<String>(); private val errors = mutableListOf<String>()
    private fun TestScope.talk() = PageTalk(backgroundScope, { said += it }, { states += it }, { links += it }, { errors += it })
    private fun types() = said.map { (Json.parseToJsonElement(it) as JsonObject)["type"]!!.stringOrNull }
    private fun value(n: Int) = JsonObject(mapOf("value" to JsonPrimitive(n)))
    private fun TestScope.pass(ms: Long) { advanceTimeBy(ms); runCurrent() }

    @Test fun `only an engine that knows the header`() {
        assertTrue(Pages.supports("Mozilla/5.0 (Linux; Android 10; K; wv) Chrome/156.0.0.0 Mobile Safari/537.36"))
        for (old in listOf("Chrome/155.0.0.0", "Firefox/160.0", "NotChrome/160", "Chrome/9", "")) assertFalse(Pages.supports(old), old)
    }

    @Test fun `the address of a version`() = assertEquals("/a2ui/pages/main%3Anous%3Apage%3Aab12/3", Pages.path("main:nous:page:ab12", 3))

    @Test fun `how old it is`() {
        val zone = ZoneId.of("America/New_York")
        fun age(text: String) = Pages.age(Json.parseToJsonElement(text), zone)
        assertEquals("Live data, updated 14:05", age("""{"live":true,"composedAt":"2026-12-29T19:05:00+00:00"}"""))
        assertEquals("Fixed content from 29 Dec", age("""{"composedAt":"2026-12-29T19:05:00.123Z"}"""))
        assertEquals("Fixed content", age("""{"live":false,"composedAt":"yesterday"}"""))
        assertEquals("Live data", age("""{"live":true}"""))
        assertEquals("Fixed content", Pages.age(null, zone))
        val meta = Json.parseToJsonElement("""{"live":true,"composedAt":"2026-12-29T19:05:00Z"}"""); fun ms(text: String) = java.time.Instant.parse(text).toEpochMilli()
        assertEquals("Live data, updated 14:09", Pages.age(meta, zone, PageNews(ms("2026-12-29T19:09:00Z"))))
        assertEquals("Live data, updated 14:05", Pages.age(meta, zone, PageNews(ms("2026-12-29T18:09:00Z"))))
        assertEquals("Could not update. Data from 14:09", Pages.age(meta, zone, PageNews(ms("2026-12-29T19:09:00Z"), failed = true)))
        assertEquals("Could not update.", Pages.age(Json.parseToJsonElement("""{"live":true}"""), zone, PageNews(failed = true)))
        assertEquals("Fixed content", Pages.age(null, zone, PageNews(1, failed = true)))
    }

    @Test fun `a page that is ready gets its data and colours`() = runTest {
        val talk = talk()
        talk.theme(mapOf("--bg" to "#ffffff")); talk.data(value(1))
        assertEquals(emptyList(), said, "nobody listens yet")
        talk.heard("""{"type":"loaded","page":true}""")
        assertEquals("""{"type":"init","data":{"value":1},"theme":{"--bg":"#ffffff"}}""", said[0])
        assertEquals("""{"type":"visible","visible":true}""", said[1])
        assertEquals("""{"type":"ping"}""", said[2])
        talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}"""); talk.heard("""{"type":"pong"}""")
        assertEquals(listOf(PageStatus.READY), states)
    }

    @Test fun `a page that is ready early is not seen before it has taken its colours`() = runTest {
        val talk = talk()
        talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}""")
        talk.heard("""{"type":"loaded","page":true}""")
        assertEquals(listOf("init", "visible", "ping"), types())
        assertEquals(emptyList(), states, "sent is not taken")
        talk.heard("""{"type":"pong"}""")
        assertEquals(listOf(PageStatus.READY), states)
    }

    @Test fun `a page that is ready and never takes its colours is late`() = runTest {
        val talk = talk()
        talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"loaded","page":true}"""); pass(10_500)
        assertEquals(listOf(PageStatus.LATE), states)
    }

    @Test fun `ten seconds that somebody watched, then it is late`() = runTest {
        val talk = talk()
        pass(6_000); talk.see(false); pass(60_000); talk.see(true); pass(3_500)
        assertEquals(emptyList(), states)
        pass(1_000)
        assertEquals(listOf(PageStatus.LATE), states)
    }

    @Test fun `three questions without an answer, and it has stopped`() = runTest {
        val talk = talk()
        talk.heard("""{"type":"loaded","page":true}"""); talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}"""); pass(1_000); said.clear()
        repeat(6) { pass(5_000); talk.heard("""{"type":"pong"}""") }
        assertEquals(listOf(PageStatus.READY), states)
        talk.see(false); pass(60_000); talk.see(true)
        assertEquals(6, types().count { it == "ping" }, "none while it is out of sight")
        pass(15_000)
        assertEquals(listOf(PageStatus.READY), states)
        pass(5_000)
        assertEquals(listOf(PageStatus.READY, PageStatus.STOPPED), states)
        pass(60_000)
        assertEquals(9, types().count { it == "ping" })
        talk.see(false)   // the screen takes it away
        assertEquals(true, talk.hangs && !talk.answers, "its process has to end, or the next page waits for it")
    }

    @Test fun `news at most every quarter of a second, the newest last`() = runTest {
        val at = mutableListOf<Long>()
        val talk = PageTalk(backgroundScope, { said += it; at += testScheduler.currentTime }, {}, {}, {})
        talk.heard("""{"type":"loaded","page":true}"""); said.clear(); at.clear()
        for (n in 1..50) { talk.data(value(n)); pass(10) }
        pass(300)
        assertTrue(at.zipWithNext { a, b -> b - a }.all { it >= 250 }, at.toString())
        val sent = said.toList()
        assertTrue(sent.size in 3..4, sent.toString())
        assertEquals("""{"type":"data","data":{"value":50}}""", sent.last())
        talk.data(value(50)); pass(1_000)
        assertEquals(sent, said, "nothing new")
    }

    @Test fun `only known words, each with its limit`() = runTest {
        val talk = talk()
        for (odd in listOf("", "no", "[]", "null", "7", """{"type":7}""", """{"type":"link"}""", """{"type":"link","id":7}""", """{"type":"error","message":{}}""", """{"type":"say","text":"hello"}""", """{"type":"link","id":"${"a".repeat(5_000)}"}""")) talk.heard(odd)
        assertEquals(emptyList(), links + errors + states.map { it.name } + said)
        talk.heard("""{"type":"link","id":"guide","url":"https://other.example"}""")
        assertEquals(listOf("guide"), links)
        repeat(20) { talk.heard("""{"type":"error","message":"${"x".repeat(900)}"}""") }
        assertEquals(List(10) { "x".repeat(300) }, errors)
    }

    private val calls = mutableListOf<Pair<String, String>>()
    private fun TestScope.asking(vararg queries: String = arrayOf("week", "search"), ask: suspend (String) -> CallResult = { got("1") }): PageTalk {
        val talk = PageTalk(backgroundScope, { said += it }, { states += it }, {}, {}, queries.toList()) { query, inputs -> calls += query to inputs.toString(); ask(query) }
        talk.heard("""{"type":"loaded","page":true}"""); talk.heard("""{"type":"ready"}"""); talk.heard("""{"type":"pong"}""")
        return talk
    }
    private fun got(data: String) = CallResult(true, Json.parseToJsonElement("""{"data":$data}"""), "")
    private fun PageTalk.query(id: Any, query: String = "week", inputs: String = "{}") = heard("""{"type":"query","id":$id,"query":"$query","inputs":$inputs}""")
    private fun answers() = said.filter { "\"answer\"" in it }
    private fun codes() = answers().map { val o = Json.parseToJsonElement(it) as JsonObject; "${o["id"]} ${o["code"]?.stringOrNull ?: "ok"}" }

    @Test fun `a page hears that it can ask only when its card declares a query`() = runTest {
        asking(); assertTrue(said[0].endsWith(""","can":["query"]}"""), said[0])
        said.clear(); val talk = asking(*emptyArray()); assertFalse("can" in said[0])
        talk.query(1); runCurrent()
        assertEquals(listOf("1 refused"), codes()); assertEquals(emptyList(), calls)
    }

    @Test fun `an answer brings the data and nothing else`() = runTest {
        val talk = asking { got("""{"beds":[1,null]}""") }
        talk.query(7, "week", """{"start":"2026-12-22"}"""); runCurrent()
        assertEquals(listOf("""{"type":"answer","id":7,"ok":true,"data":{"beds":[1,null]}}"""), answers())
        assertEquals(listOf("week" to """{"start":"2026-12-22"}"""), calls)
    }

    @Test fun `a page may ask before it is ready`() = runTest {
        val talk = PageTalk(backgroundScope, { said += it }, { states += it }, {}, {}, listOf("week")) { _, _ -> got("null") }
        talk.heard("""{"type":"loaded","page":true}"""); talk.query(0); runCurrent()
        assertEquals("""{"type":"answer","id":0,"ok":true,"data":null}""", answers().single()); assertEquals(emptyList(), states)
    }

    @Test fun `what is not declared or not well formed never reaches Nous`() = runTest {
        val talk = asking()
        for (id in listOf("-1", "1000000001", "1.5", "\"3\"", "null", "{}", "[]", "99999999999999999999")) talk.query(id)
        talk.heard("""{"type":"query","query":"week","inputs":{}}"""); runCurrent()
        assertEquals(emptyList(), answers(), "no id, no answer")
        talk.query(1, "month"); talk.query(2, inputs = "[]"); talk.query(3, inputs = "null"); talk.query(4, inputs = "\"a\"")
        talk.query(5, inputs = """{"q":"${"a".repeat(1_993)}"}"""); talk.heard("""{"type":"query","id":6,"query":7,"inputs":{}}"""); talk.heard("""{"type":"query","id":8,"query":"week"}"""); runCurrent()
        assertEquals(listOf(1, 2, 3, 4, 5, 6, 8).map { "$it refused" }, codes()); assertEquals(emptyList(), calls)
        talk.query(1_000_000_000, inputs = """{"q":"${"a".repeat(1_992)}"}"""); runCurrent()
        assertEquals("1000000000 ok", codes().last())
    }

    @Test fun `one runs and three wait`() = runTest {
        val talk = asking { delay(1_000); got("1") }
        for (id in 1..6) talk.query(id)
        runCurrent(); assertEquals(1, calls.size); assertEquals(listOf("5 busy", "6 busy"), codes())
        pass(1_000); assertEquals(2, calls.size)
        pass(3_000); assertEquals(listOf("5 busy", "6 busy", "1 ok", "2 ok", "3 ok", "4 ok"), codes())
    }

    @Test fun `thirty a minute go to Nous`() = runTest {
        val talk = asking()
        for (id in 1..31) { talk.query(id); talk.query(100 + id, "month"); runCurrent() }
        assertEquals(30, calls.size, "a refused one does not count"); assertEquals("31 busy", codes().dropLast(1).last())
        pass(59_000); talk.query(40); runCurrent(); assertEquals(30, calls.size)
        pass(1_000); talk.query(41); runCurrent(); assertEquals(31, calls.size)
    }

    @Test fun `out of sight it is busy, offline it fails`() = runTest {
        val talk = asking { delay(1_000); got("1") }
        for (id in 1..3) talk.query(id)
        runCurrent(); talk.see(false); assertEquals(listOf("2 busy", "3 busy"), codes())
        pass(1_000); talk.query(4); runCurrent()
        assertEquals(listOf("2 busy", "3 busy", "1 ok", "4 busy"), codes())
        talk.see(true); talk.online(false); talk.query(5); runCurrent(); assertEquals("5 failed", codes().last()); assertEquals(1, calls.size)
        talk.online(true); talk.query(6); pass(1_000); assertEquals("6 ok", codes().last())
        said.clear(); talk.query(7); talk.query(8); runCurrent(); talk.online(false); talk.query(9); assertEquals(listOf("8 failed", "9 failed"), codes(), "at once, while one still runs")
        talk.online(true); pass(5_000); assertEquals(listOf("8 failed", "9 failed", "7 ok"), codes()); assertEquals(3, calls.size)
    }

    @Test fun `the page gets a code, never the words of the server`() = runTest {
        val said = mapOf(422 to "refused", 429 to "busy", 404 to "unavailable", 500 to "failed", null to "failed")
        for ((status, code) in said) { this@PagesTest.said.clear(); asking { CallResult(false, null, "secret words", status = status) }.query(1); runCurrent(); assertEquals("""{"type":"answer","id":1,"ok":false,"code":"$code"}""", answers().single()) }
        for (value in listOf("{}", "7", "null")) { this@PagesTest.said.clear(); asking { CallResult(true, Json.parseToJsonElement(value), "") }.query(1); runCurrent(); assertEquals(listOf("1 failed"), codes()) }
    }

    @Test fun `a call that hangs holds up the others for 25 seconds, and nobody waits longer than 30`() = runTest {
        val talk = asking { CompletableDeferred<CallResult>().await() }
        talk.query(1); talk.query(2); talk.query(3)
        pass(24_900); assertEquals(emptyList(), codes())
        pass(200); assertEquals(listOf("1 failed"), codes()); assertEquals(2, calls.size)
        pass(5_000); assertEquals(listOf("1 failed", "3 busy"), codes())
        pass(20_000); assertEquals(listOf("1 failed", "3 busy", "2 failed"), codes()); assertEquals(2, calls.size)
    }

    @Test fun `no answer after the page is gone`() = runTest {
        val talk = asking { try { delay(1_000) } catch (_: Exception) {}; got("1") }   // the engine answers even when it was cut off
        talk.query(1); talk.query(2); runCurrent(); talk.stop(); pass(60_000)
        assertEquals(emptyList(), answers()); assertEquals(1, calls.size)
    }

    private val asks = mutableListOf<Long>(); private val news = mutableListOf<PageNews>()
    private fun TestScope.updates(seconds: Long = 30, age: Long? = 0, ask: suspend () -> CallResult = { fine() }) =
        PageUpdates(backgroundScope, seconds, { age }, { testScheduler.currentTime }, { asks += testScheduler.currentTime / 1_000; ask() }) { news += it }.also { it.front(true) }
    private fun fine(at: String = "2026-12-29T19:05:00Z") = CallResult(true, Json.parseToJsonElement("""{"refreshed":[],"seq":0,"checkedAt":"$at"}"""), "")
    private val broken = CallResult(false, null, "")

    @Test fun `an open page looks for new data every so often`() = runTest {
        updates().see(true, live = true); pass(95_000)
        assertEquals(listOf<Long>(30, 60, 90), asks); assertEquals(PageNews(java.time.Instant.parse("2026-12-29T19:05:00Z").toEpochMilli()), news.last())
    }

    @Test fun `the first look depends on how old the data is`() = runTest {
        for ((age, first) in listOf(null to 0L, 40_000L to 0L, 10_000L to 20L, 0L to 30L, -600_000L to 30L)) {
            val from = testScheduler.currentTime / 1_000; asks.clear()
            val u = updates(age = age); u.see(true, live = true); pass(30_000); u.see(false, live = true)
            assertEquals(first, asks.first() - from, "$age")
        }
    }

    @Test fun `none without a time, and never more often than every 15 seconds`() = runTest {
        for (none in listOf(0L, -5L)) updates(none).see(true, live = true)
        pass(600_000); assertEquals(emptyList(), asks)
        updates(1).see(true, live = true); pass(31_000); assertEquals(2, asks.size)
    }

    @Test fun `only in sight and connected, and at once after a long time away`() = runTest {
        val u = updates(); u.see(true, live = true); pass(31_000); asks.clear()
        u.see(false, live = true); pass(12_000); u.see(true, live = true); pass(16_000); assertEquals(emptyList(), asks); pass(1_000); assertEquals(1, asks.size)
        u.see(true, live = false); pass(100_000); assertEquals(1, asks.size)
        u.see(true, live = true); runCurrent(); assertEquals(2, asks.size)
        u.front(false); pass(100_000); assertEquals(2, asks.size, "the app is not on the screen"); u.front(true); runCurrent(); assertEquals(3, asks.size)
    }

    @Test fun `it counts from the answer on`() = runTest {
        updates { delay(10_000); fine() }.see(true, live = true); pass(120_000)
        assertEquals(listOf<Long>(30, 70, 110), asks)
    }

    @Test fun `three failures in a row and it stops, until Refresh or a new connection`() = runTest {
        var answer = broken
        val u = updates { answer }; u.see(true, live = true); pass(600_000)
        assertEquals(listOf<Long>(30, 60, 90), asks); assertEquals(PageNews(null, failed = true), news.last())
        u.see(false, live = true); u.see(true, live = true); pass(60_000); assertEquals(3, asks.size, "coming back is no new start")
        u.pressed(); answer = fine(); u.answered(fine()); assertFalse(news.last().failed); pass(30_000); assertEquals(4, asks.size)
        answer = broken; pass(600_000); assertEquals(7, asks.size)
        u.see(true, live = false); u.see(true, live = true); runCurrent(); assertEquals(8, asks.size)
    }

    @Test fun `a failure keeps the time of the data`() = runTest {
        val u = updates(); u.answered(fine()); u.answered(broken)
        assertEquals(PageNews(java.time.Instant.parse("2026-12-29T19:05:00Z").toEpochMilli(), failed = true), news.last())
    }

    @Test fun `a press does not wait for the update that runs`() = runTest {
        val u = updates { try { delay(20_000) } catch (_: Exception) {}; broken }; u.see(true, live = true); pass(31_000)
        u.pressed(); pass(25_000); assertEquals(emptyList(), news, "its answer no longer counts")
        u.see(false, live = true); u.see(true, live = false); u.see(true, live = true); pass(60_000); assertEquals(1, asks.size, "none before the answer to the press")
        u.answered(fine()); pass(29_000); assertEquals(1, asks.size); pass(1_000); assertEquals(2, asks.size)
    }

    /** The messages that server, web and app agreed on. */
    @Test fun `the shared messages`() = runTest {
        val all = Json.parseToJsonElement(RepoFiles.root.resolve("tests/fixtures/a2ui_page_messages.json").readText()) as JsonObject
        val frame = all["frame"] as JsonObject; val asked = mutableListOf<JsonObject>()
        assertEquals(all["closed"]!!.stringOrNull, "Reads: " + Pages.words(frame["reads"]).joinToString("; "))
        suspend fun TestScope.said(visible: Boolean = true, online: Boolean = true, answer: suspend () -> CallResult): Pair<JsonElement, JsonElement> {
            val heard = mutableListOf<JsonElement>()
            val talk = PageTalk(backgroundScope, { heard += Json.parseToJsonElement(it) }, {}, {}, {}, Pages.words(frame["queries"])) { query, inputs ->
                asked += JsonObject(mapOf("call" to JsonPrimitive("app.query"), "args" to Pages.question(query, inputs))); answer()
            }
            talk.data((all["init"] as JsonObject)["data"]!!); talk.online(online); talk.see(visible)
            talk.heard("""{"type":"loaded","page":true}"""); talk.heard(all["query"].toString()); pass(26_000); talk.stop()
            return heard.first() to heard.first { (it as JsonObject)["type"]!!.stringOrNull == "answer" }
        }
        assertEquals(all["init"]!! to all["answer"]!!, said { CallResult(true, all["value"], "") })
        assertEquals(listOf(all["call"]), asked.toList<JsonElement?>()); asked.clear()
        assertEquals(all["offline"], said(online = false) { error("not asked") }.second); assertEquals(all["hidden"], said(visible = false) { error("not asked") }.second)
        assertEquals(emptyList(), asked); assertEquals((all["refresh"] as JsonObject)["args"], Pages.AUTO)
        assertEquals(all["timeout"], said { delay(60_000); error("late") }.second)
        for ((name, status) in mapOf("refused" to 422, "unavailable" to 404)) assertEquals(all[name], said { CallResult(false, null, "", status = status) }.second, name)

        val answers = ArrayDeque(listOf("changed", "unchanged")); val start = testScheduler.currentTime / 1_000; val u = updates((frame["refreshSeconds"] as JsonPrimitive).content.toLong()) { CallResult(true, all[answers.removeFirst()], "") }
        u.see(true, live = true); pass(61_000)
        assertEquals(listOf<Long>(30, 60), asks.map { it - start })
        val meta = (((all["update"] as JsonObject)["updateDataModel"] as JsonObject)["value"] as JsonObject)["meta"]
        assertEquals(listOf("Live data, updated 08:10", "Live data, updated 08:11"), news.map { Pages.age(meta, ZoneId.of("UTC"), it) })
    }

    @Test fun `what the card says is words or nothing`() {
        assertEquals(listOf("Your memory", "a"), Pages.words(Json.parseToJsonElement("""["Your memory",7,null,{}," a ",""]""")))
        for (odd in listOf("7", "{}", "null", "\"a\"")) assertEquals(emptyList(), Pages.words(Json.parseToJsonElement(odd)))
        assertEquals(emptyList(), Pages.words(null))
    }

    @Test fun `a shell without its page`() = runTest {
        val talk = talk()
        talk.heard("""{"type":"loaded","page":false}"""); pass(60_000)
        assertEquals(listOf(PageStatus.UNAVAILABLE), states)
    }
}
