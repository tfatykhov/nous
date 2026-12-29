package us.fatykhov.nous.companion.core

import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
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

    @Test fun `a shell without its page`() = runTest {
        val talk = talk()
        talk.heard("""{"type":"loaded","page":false}"""); pass(60_000)
        assertEquals(listOf(PageStatus.UNAVAILABLE), states)
    }
}
