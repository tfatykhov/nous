package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Test
import java.io.File
import java.io.IOException
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

@OptIn(ExperimentalCoroutinesApi::class)
class UpdatesTest {
    private val shared = Json.parseToJsonElement(File("../../tests/fixtures/chat/updates.json").readText()).jsonObject
    private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())
    private fun row(id: Int, read: Boolean = false) =
        """{"id":$id,"kind":"report","source":"Goal","title":"T$id","preview":"P","created_at":"2026-12-23T12:00:00+00:00","read_at":${if (read) "\"2026-12-23T13:00:00+00:00\"" else null}}"""
    private fun page(ids: Iterable<Int>, more: Boolean, unread: Int) = res(200, """{"updates":[${ids.joinToString { row(it) }}],"more":$more,"unread":$unread}""")

    private var refused = 0
    private var alerts = false
    private val answers = HashMap<String, () -> Http.Response>()
    private val http = ScriptedHttp { method, path -> (answers["$method $path"] ?: error("not expected: $method $path"))() }
    private fun TestScope.updates() = Updates(http, backgroundScope, StandardTestDispatcher(testScheduler), refused = { refused++ }, wanted = { alerts })
    private fun ids(u: Updates) = u.rows.map { it.id.toInt() }

    @Test fun the_shared_example_is_read_opened_and_marked() = runTest {
        answers["GET /updates?limit=30"] = { res(200, shared["page"].toString()) }
        answers["GET /updates/18?files=1"] = { res(200, shared["detail"].toString()) }
        answers["POST /updates/read"] = { res(200, shared["after_read"].toString()) }
        val u = updates()
        assertNull(u.unread, "nothing is known yet")
        u.news(1, "a"); u.onScreen(true); runCurrent()
        assertEquals(listOf("Garden plan" to true), u.rows.map { it.title to it.unread })
        u.open(18); runCurrent()
        assertEquals(listOf(Block.Heading::class, Block.Paragraph::class), (u.report!!.parts.single() as ChatPart.Text).blocks.map { it::class })
        assertEquals(shared["read"], Json.parseToJsonElement(http.bodies.single()))
        assertEquals(0 to false, u.unread to u.rows.single().unread)
        u.readAll(); runCurrent()
        assertEquals(shared["read_all"], Json.parseToJsonElement(http.bodies.last()))
    }

    @Test fun a_news_reads_the_open_list_again_as_far_as_it_was_held() = runTest {
        answers["GET /updates?limit=30"] = { page(40 downTo 11, true, 3) }
        answers["GET /updates?limit=30&before=11"] = { page(10 downTo 1, false, 3) }
        val u = updates()
        u.news(3, "a"); u.onScreen(true); runCurrent()
        assertTrue(u.more)
        u.loadOlder(); runCurrent()
        assertEquals((40 downTo 1).toList(), ids(u))
        assertFalse(u.more)
        answers["GET /updates?limit=30"] = { page(41 downTo 12, true, 4) }
        answers["GET /updates?limit=30&before=12"] = { page(11 downTo 1, false, 4) }
        u.news(4, "b"); runCurrent()
        assertEquals((41 downTo 1).toList(), ids(u))
        val asked = http.log.size
        u.news(4, "b"); runCurrent()
        assertEquals(asked, http.log.size, "no news")
        u.onScreen(false); u.news(5, "c"); runCurrent()
        assertEquals(asked to 5, http.log.size to u.unread, "only the count, while nobody looks")
        alerts = true; u.news(5, "d"); runCurrent()
        assertTrue(http.log.size > asked, "a notification may stand for one that was read elsewhere")
    }

    @Test fun without_a_connection_the_list_stays_and_can_be_asked_again() = runTest {
        answers["GET /updates?limit=30"] = { page(3 downTo 1, false, 3) }
        val u = updates()
        u.news(3, "a"); u.onScreen(true); runCurrent()
        answers["GET /updates?limit=30"] = { throw IOException() }
        answers["POST /updates/read"] = { throw IOException() }
        u.load(); runCurrent()
        assertEquals(listOf(3, 2, 1) to true, ids(u) to u.failed)
        u.readAll(); runCurrent()
        assertTrue(u.readFailed && u.rows.all { it.unread })
        answers["POST /updates/read"] = { res(200, """{"unread":0}""") }
        u.markAgain(); runCurrent()
        assertFalse(u.readFailed || u.rows.any { it.unread })
        assertEquals(0, refused, "a lost answer is no refusal")
    }

    @Test fun one_that_is_gone_says_so_and_a_refusal_is_the_chats_to_explain() = runTest {
        answers["GET /updates/7?files=1"] = { res(404, """{"error":{"code":"NOT_FOUND","message":"x"}}""") }
        answers["GET /updates/8?files=1"] = { res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""") }
        val u = updates()
        u.open(7); runCurrent()
        assertEquals("This update is no longer kept." to 0, u.trouble to refused)
        u.open(8); runCurrent()
        assertEquals("Could not load this update." to 1, u.trouble to refused)
    }

    @Test fun a_group_is_asked_for_page_by_page_and_all_are_marked_also_from_there() = runTest {
        fun one(id: Int, group: String) = row(id).dropLast(1) + ",\"group\":\"$group\",\"needs_look\":${id == 7}}"
        fun of(group: String, ids: Iterable<Int>, more: Boolean, unread: Int) = res(200, """{"updates":[${ids.joinToString { one(it, group) }}],"more":$more,"unread":$unread}""")
        answers["GET /updates?limit=30"] = { page(40 downTo 11, true, 9) }
        val u = updates()
        u.news(9, "a"); u.onScreen(true); runCurrent()
        assertFalse(u.grouped, "this server does not tell them apart"); assertNull(u.rows[0].group)
        answers["GET /updates?limit=30"] = { of("tasks", 40 downTo 11, true, 9) }
        u.load(); runCurrent(); assertTrue(u.grouped)
        answers["GET /updates?limit=30&group=checks"] = { of("checks", listOf(9, 7), true, 9) }
        answers["GET /updates?limit=30&before=7&group=checks"] = { of("checks", listOf(3), false, 9) }
        u.choose("checks")
        assertEquals(emptyList<Int>() to true, ids(u) to u.loading, "none of what is held is a check")
        runCurrent(); u.loadOlder(); runCurrent()
        assertEquals(listOf(9, 7, 3), ids(u)); assertEquals(listOf(false, true, false), u.rows.map { it.needsLook })
        // The newest of all is 41, a task.
        answers["GET /updates?limit=1"] = { of("tasks", listOf(41), true, 9) }
        answers["POST /updates/read"] = { res(200, """{"unread":0}""") }
        u.readAll(); runCurrent()
        assertEquals("""{"up_to":41}""", http.bodies.single()); assertFalse(u.rows.any { it.unread })
        answers["GET /updates?limit=1"] = { throw IOException() }
        u.readAll(); runCurrent(); assertTrue(u.readFailed)
        answers["GET /updates/9?files=1"] = { res(200, row(9).dropLast(1) + ""","body":"","parts":[]}""") }
        u.open(9); runCurrent(); assertEquals("""{"ids":[9]}""", http.bodies.last(), "one that is opened does not take all along")
        answers["GET /updates?limit=1"] = { throw IOException() }
        u.readAll(); runCurrent(); assertTrue(u.readFailed)
        answers["GET /updates?limit=1"] = { of("tasks", listOf(42), true, 9) }
        u.markAgain(); runCurrent(); assertEquals("""{"up_to":42}""", http.bodies.last()); assertFalse(u.readFailed)
        u.choose(null); assertEquals(listOf(9, 7, 3), ids(u), "they stay until all are here")
        u.readAll(); runCurrent()
        assertEquals("""{"up_to":42}""", http.bodies.last(), "not only up to the newest of the group")
        assertEquals((40 downTo 11).toList(), ids(u))
        u.choose("goals"); u.clear(); assertNull(u.group)
    }

    @Test fun without_a_word_of_the_server_a_warning_needs_a_look() {
        fun one(more: String) = Updates.page("""{"updates":[{"id":1,"kind":"warning","source":"Check","title":"T","preview":"","created_at":"x","read_at":null$more}],"more":false,"unread":1}""").single()
        assertEquals(null to true, one("").run { group to needsLook })
        assertEquals("checks" to false, one(""","group":"checks","needs_look":false""").run { group to needsLook })
        assertNull(one(""","group":"later"""").group)
    }

    @Test fun nothing_comes_back_after_the_end_of_the_pairing() = runTest {
        val late = CompletableDeferred<Unit>()
        val slow = ScriptedHttp { _, _ -> late.await(); page(3 downTo 1, false, 3) }
        val u = Updates(slow, backgroundScope, StandardTestDispatcher(testScheduler))
        u.news(3, "a"); u.onScreen(true); runCurrent()
        u.clear()
        late.complete(Unit); runCurrent()
        assertEquals(emptyList<Int>() to null, ids(u) to u.unread)
        assertFalse(u.loading)
    }

    @Test fun what_was_opened_is_marked_also_when_the_next_one_opens_before_the_answer() = runTest {
        answers["GET /updates?limit=30"] = { page(3 downTo 1, false, 3) }
        for (id in 1..3) answers["GET /updates/$id?files=1"] = { res(200, row(id).dropLast(1) + ""","body":"","parts":[]}""") }
        answers["POST /updates/read"] = { throw IOException("gone") }
        val u = updates()
        u.news(3, "a"); u.onScreen(true); runCurrent()
        u.open(1); runCurrent()
        assertTrue(u.readFailed)
        answers["POST /updates/read"] = { if (u.report?.update?.id == 2L) u.open(3); res(200, """{"unread":1}""") }   // while the answer is on its way
        u.open(2); runCurrent()
        assertEquals(listOf("""{"ids":[1]}""", """{"ids":[1,2]}""", """{"ids":[3]}"""), http.bodies.map { it.toString() }.take(3))
        assertEquals(false to emptyList(), u.readFailed to u.rows.filter { it.unread })
    }

    @Test fun no_more_than_100_are_marked_with_one_request() = runTest {
        for (id in 1..101) answers["GET /updates/$id?files=1"] = { res(200, row(id).dropLast(1) + ""","body":"","parts":[]}""") }
        answers["POST /updates/read"] = { throw IOException("gone") }
        val u = updates()
        for (id in 1..101) { u.open(id.toLong()); runCurrent() }
        answers["POST /updates/read"] = { res(200, """{"unread":0}""") }
        http.bodies.clear(); u.markAgain(); runCurrent()
        assertEquals(listOf("""{"ids":${(1..100).toList().toString().replace(" ", "")}}""", """{"ids":[101]}"""), http.bodies.map { it.toString() })
        assertFalse(u.readFailed)
    }

    @Test fun older_ones_never_stand_below_a_list_that_is_behind() = runTest {
        answers["GET /updates?limit=30"] = { page(40 downTo 11, true, 1) }
        val u = updates()
        u.news(1, "a"); u.onScreen(true); runCurrent()
        answers["GET /updates?limit=30"] = { throw IOException("gone") }
        u.news(2, "b"); runCurrent()
        assertTrue(u.failed)
        answers["GET /updates?limit=30"] = { page(41 downTo 12, true, 2) }
        answers["GET /updates?limit=30&before=12"] = { page(11 downTo 1, false, 2) }
        u.loadOlder(); runCurrent()
        assertEquals((41 downTo 11).toList(), ids(u), "the last one stays: it can be the one that is open")
        assertTrue(u.more)
    }
}
