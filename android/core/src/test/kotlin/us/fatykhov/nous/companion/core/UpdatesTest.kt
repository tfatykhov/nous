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
        answers["GET /updates/18"] = { res(200, shared["detail"].toString()) }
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
        answers["GET /updates/7"] = { res(404, """{"error":{"code":"NOT_FOUND","message":"x"}}""") }
        answers["GET /updates/8"] = { res(403, """{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"x"}}""") }
        val u = updates()
        u.open(7); runCurrent()
        assertEquals("This update is no longer kept." to 0, u.trouble to refused)
        u.open(8); runCurrent()
        assertEquals("Could not load this update." to 1, u.trouble to refused)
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
}
