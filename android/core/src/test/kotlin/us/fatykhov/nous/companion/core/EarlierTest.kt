@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import java.io.File
import java.io.IOException
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class EarlierTest {
    private val zone = ZoneId.of("America/New_York")
    private val list = "GET /conversation/earlier?tz=America%2FNew_York"
    private fun reader(session: String, after: Long) = "GET /conversation/messages?session=$session&limit=100&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1&after=$after"

    private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())
    private fun page(ids: Iterable<Int>, more: Boolean) = res(200, """{"conversations":[${ids.joinToString {
        """{"session":"s$it","first":$it,"at":"2026-12-23T12:00:00+00:00","messages":2,"title":"T$it","telegram":false}"""
    }}],"more":$more}""")
    private fun messages(ids: Iterable<Int>, more: Boolean, state: String = "open") = res(200, """{"rev":"r","start":900,"reset":false,"more":$more,"messages":[${ids.joinToString {
        """{"id":$it,"role":"assistant","origin":"phone","status":"done","reply_to":null,"client_id":null,"session":"s","at":"2026-12-23T12:00:00+00:00","activity":null,"steps":null,
            "parts":[{"type":"surface","surface_id":"c$it","title":"C","kind":"approval","state":"$state"}]}"""
    }}]}""")

    private var refused = 0
    private val answers = HashMap<String, () -> Http.Response>()
    private val http = ScriptedHttp { method, path -> (answers["$method $path"] ?: error("not expected: $method $path"))() }
    private fun TestScope.earlier() = Earlier(http, backgroundScope, StandardTestDispatcher(testScheduler), { 0 }) { refused++ }

    @Test fun the_list_goes_on_and_is_read_anew_as_far_as_it_was_held() = runTest {
        answers[list] = { page(40 downTo 11, true) }
        answers["$list&before=11"] = { page(10 downTo 1, false) }
        val e = earlier()
        assertTrue(e.list.loading, "nothing is known yet")
        e.load(zone); runCurrent()
        e.list.loadMore(); runCurrent()
        assertEquals((40 downTo 1).map { "s$it" }, e.list.rows.map { it.session })
        assertFalse(e.list.more || e.list.loading)
        answers[list] = { page(41 downTo 12, true) }
        answers["$list&before=12"] = { page(11 downTo 1, false) }
        e.load(zone)
        assertEquals(40, e.list.rows.size, "what is held stays until then")
        runCurrent()
        assertEquals((41 downTo 1).map { "s$it" }, e.list.rows.map { it.session })
    }

    @Test fun other_days_are_another_list() = runTest {
        answers[list] = { page(4 downTo 1, false) }
        answers["$list&from=2026-12-17&to=2026-12-23"] = { page(4 downTo 3, false) }
        val e = earlier()
        e.load(zone); runCurrent()
        e.load(zone, Days(LocalDate.of(2026, 12, 17), LocalDate.of(2026, 12, 23)))
        assertEquals(emptyList(), e.list.rows)
        runCurrent()
        assertEquals(listOf("s4", "s3"), e.list.rows.map { it.session })
        e.load(zone); runCurrent()
        assertEquals(2, e.list.rows.size, "the days stay chosen")
        e.load(zone, null); runCurrent()
        assertEquals(4, e.list.rows.size)
    }

    @Test fun a_lost_page_is_asked_for_again_by_a_press_and_a_refusal_goes_to_the_chat() = runTest {
        answers[list] = { page(4 downTo 3, true) }
        answers["$list&before=3"] = { throw IOException("connection lost") }
        val e = earlier()
        e.load(zone); runCurrent(); e.list.loadMore(); runCurrent()
        assertTrue(e.list.failed && e.list.more)
        assertEquals(2 to 0, e.list.rows.size to refused)
        answers["$list&before=3"] = { res(404, "Not Found") }
        e.list.again(); runCurrent()
        assertEquals(listOf(2, 1), listOf(e.list.rows.size, refused), "an answer from something in between takes nothing away")
        answers["$list&before=3"] = { page(2 downTo 1, false) }
        e.list.again(); runCurrent()
        assertEquals(4, e.list.rows.size)
        for ((i, closed) in listOf(
            res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}"""), res(401, ""), res(302, ""), res(200, "<html><body>Sign in</body></html>"),
        ).withIndex()) {
            answers[list] = { page(4 downTo 1, false) }
            e.load(zone); runCurrent()
            assertEquals(4, e.list.rows.size)
            answers[list] = { closed }
            e.load(zone); runCurrent()
            assertEquals(true to 2 + i, e.list.failed to refused)
            assertEquals(emptyList(), e.list.rows, "${closed.status}: what this device may not read is not shown from before")
        }
        e.clear()
        assertEquals(emptyList(), e.list.rows)
    }

    @Test fun a_conversation_is_read_from_its_first_message_and_anew_when_it_is_opened_again() = runTest {
        answers[reader("s", 0)] = { messages(1..100, true) }
        answers[reader("s", 100)] = { messages(101..120, false) }
        val e = earlier()
        e.open("s"); runCurrent()
        assertTrue(e.reader.more)
        e.reader.loadMore(); runCurrent()
        assertEquals((1L..120L).toList(), e.reader.rows.map { it.id })
        answers[reader("s", 0)] = { messages(1..100, true, "closed") }
        e.open("s"); runCurrent()
        assertEquals("closed", (e.reader.rows.first().parts.single() as ChatPart.Surface).state)
        assertEquals(120, e.reader.rows.size)
        answers[reader("t", 0)] = { messages(emptyList(), false) }
        e.open("t")
        assertEquals(emptyList(), e.reader.rows)
        runCurrent()
        assertFalse(e.reader.loading || e.reader.failed)
    }

    private val search = "POST /conversation/search"
    private fun hits(ids: Iterable<Int>, before: Int?, back: String = "2026-11-03T14:00:00+00:00") = res(200, """{"hits":[${ids.joinToString {
        """{"id":$it,"session":"s","at":"2026-12-23T12:00:00+00:00","role":"user","current":false,"field":"text","left":"","match":"map","right":""}"""
    }}],"before":$before,"scanned_to":"$back"}""")

    @Test fun every_shared_answer_of_a_search_is_read() = runTest {
        val shared = Json.parseToJsonElement(File("../../tests/fixtures/chat/search.json").readText()).jsonArray.map { it.jsonObject }
        for (case in shared) {
            answers[search] = { res(200, case.getValue("response").toString()) }
            val e = earlier()
            e.search.type(case.getValue("request").jsonObject.text("q")); e.search.find()
            assertTrue(e.search.loading)
            runCurrent()
            val expected = case.getValue("response").jsonObject.getValue("hits").jsonArray.map { it.jsonObject }
            assertEquals(expected.map { o -> listOf("left", "match", "right", "field", "session").map(o::text) }, e.search.hits.map { listOf(it.left, it.match, it.right, it.field, it.session) }, case.text("name"))
            assertEquals(expected.map { it.text("role") == "user" }, e.search.hits.map { it.mine })
            assertFalse(e.search.loading || e.search.failed)
        }
        assertEquals(1, shared.count { it.getValue("response").jsonObject.getValue("before").toString() == "41" }, "one with more to search")
    }

    @Test fun a_search_goes_on_until_twenty_are_found_with_four_requests_at_most() = runTest {
        val pages = ArrayDeque(listOf(hits(100 downTo 86, 86), hits(emptyList(), 70), hits(60 downTo 56, 56), hits(emptyList(), 50), hits(emptyList(), 40), hits(emptyList(), 30), hits(emptyList(), 20, "2026-11-02T14:00:00+00:00"), hits(9..9, null)))
        answers[search] = { pages.removeFirst() }
        val s = earlier().search
        s.type("  the \t map ")
        assertFalse(s.on, "typing asks nothing")
        s.find(); runCurrent()
        assertEquals(20 to 56L, s.hits.size to s.before)
        assertEquals(listOf("""{"q":"the map","limit":20}""", """{"q":"the map","before":86,"limit":5}""", """{"q":"the map","before":70,"limit":5}"""), http.bodies)
        s.type("another"); s.more(); runCurrent()
        assertTrue(http.bodies.all { "the map" in it }, "it goes on with the words it began with"); s.type("  the \t map ")
        assertEquals(7, http.bodies.size, "four without a hit, then the reader decides")
        assertEquals("2026-11-02T14:00:00+00:00" to 20L, s.back to s.before)
        s.more(); runCurrent()
        assertEquals(21 to null, s.hits.size to s.before)
        assertEquals("  the \t map ", s.words)
    }

    @Test fun a_lost_search_keeps_what_was_found_and_a_search_for_other_words_ends_it() = runTest {
        answers[search] = { hits(40 downTo 21, 21) }
        val e = earlier(); val s = e.search
        s.find(); assertFalse(s.on, "nothing to search for")
        s.type("map"); s.find(); runCurrent()
        s.open(s.hits.first())
        for (answer in listOf({ throw IOException("connection lost") }, { res(404, "<html>") })) {
            answers[search] = answer
            s.more(); runCurrent()
            assertEquals(listOf(true, false, 20, 21L), listOf(s.failed, s.loading, s.hits.size, s.before))
        }
        assertTrue(s.same); s.type("maps"); assertTrue(s.on && !s.same)
        s.type("a".repeat(121)); val asked = http.bodies.size
        s.find(); runCurrent()
        assertTrue(s.on && s.asked == "map" && s.tooLong && !s.loading && s.hits.size == 20, "what is there stays")
        assertEquals(asked, http.bodies.size)
        answers[search] = { hits(20 downTo 1, null) }
        s.type("maps"); assertFalse(s.tooLong)
        s.more(); s.find()
        assertEquals(listOf(true, false, true, 0, null), listOf(s.on, s.failed, s.loading, s.hits.size, s.opened))
        runCurrent()
        assertEquals((20 downTo 1).map { it.toLong() }, s.hits.map { it.id }); assertTrue("maps" in http.bodies.last())
        answers[search] = { hits(22 downTo 3, null) }
        s.find(); runCurrent()
        assertEquals((22 downTo 3).map { it.toLong() }, s.hits.map { it.id }, "the same words once more begin at the newest message")
        s.type("a".repeat(119) + "e\u0301"); s.find()
        assertFalse(s.tooLong, "counted as Nous counts them")
        s.clear(); runCurrent()
        assertEquals(listOf("", false, 0), listOf(s.words, s.on, s.hits.size), "an answer on its way does not come in")
        s.type("map"); s.find(); s.type("  "); runCurrent()
        assertEquals(listOf("  ", "", 0, false), listOf(s.words, s.asked, s.hits.size, s.loading), "an emptied field ends it too")
    }

    @Test fun what_was_found_goes_with_the_permission() = runTest {
        answers[search] = { hits(listOf(9), 9) }
        val e = earlier(); val s = e.search
        s.type("map"); s.find(); runCurrent()
        answers[search] = { res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""") }
        s.more(); runCurrent()
        assertEquals(listOf(emptyList<Hit>(), true, 1), listOf(s.hits, s.failed, refused))
        answers[search] = { hits(listOf(9), 9) }
        s.find(); runCurrent(); assertEquals(1, s.hits.size)
        answers[reader("s", 0)] = { res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""") }
        e.open("s"); runCurrent()
        assertEquals(listOf(emptyList<Hit>(), false), listOf(s.hits, s.on), "also when a conversation says so")
        e.clear()
        assertEquals("" to false, s.words to s.on)
    }

    @Test fun a_month_says_which_days_have_conversations() = runTest {
        answers["GET /conversation/days?tz=America%2FNew_York&month=2026-03"] = { res(200, """{"days":{"2026-03-08":2}}""") }
        answers["GET /conversation/days?tz=America%2FNew_York&month=2026-02"] = { throw IOException("connection lost") }
        val e = earlier()
        e.count(YearMonth.of(2026, 3), zone)
        assertNull(e.counts)
        runCurrent()
        assertEquals(mapOf(LocalDate.of(2026, 3, 8) to 2), e.counts)
        e.count(YearMonth.of(2026, 2), zone); runCurrent()
        assertEquals(null to true, e.counts to e.countsFailed)
    }
}
