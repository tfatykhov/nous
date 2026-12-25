@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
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
    private fun reader(session: String, after: Long) = "GET /conversation/messages?session=$session&limit=100&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&after=$after"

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
        answers["$list&before=3"] = { page(2 downTo 1, false) }
        e.list.again(); runCurrent()
        assertEquals(4, e.list.rows.size)
        answers[list] = { res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""") }
        e.load(zone); runCurrent()
        assertEquals(true to 1, e.list.failed to refused)
        assertEquals(emptyList(), e.list.rows, "what this device may not read is not shown from before")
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
