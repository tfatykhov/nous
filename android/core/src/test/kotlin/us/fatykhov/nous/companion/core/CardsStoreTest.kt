package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.test.runTest
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import java.time.Instant
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull

/** What the Cards screen needs from the store besides the cards themselves. */
class CardsStoreTest {
    private fun j(s: String) = Json.parseToJsonElement(s).jsonObject
    private fun card(id: String) = """{"createSurface":{"surfaceId":"$id","catalogId":"c","components":[],"dataModel":{}}}"""
    private fun ok(body: String, vararg h: Pair<String, String>) = Http.Response(200, body, h.toMap())
    private fun store() = SurfaceStore(nowMs = { Instant.parse("2026-12-22T14:05:59Z").toEpochMilli() })

    /** One full read of the list, then what the stream brings. */
    private suspend fun SurfaceStore.read(list: String, vararg stream: String) {
        val ids = Regex(""""surface_id":"(\w+)"""").findAll(list).map { it.groupValues[1] }
        val http = SyncEngineTest.FakeHttp(
            mapOf("/a2ui/surfaces" to ok("""{"latest_seq":4,"surfaces":[$list]}""")) + ids.map { "/a2ui/surfaces/$it" to ok(card(it), "X-A2UI-Upto-Seq" to "4") },
            stream.mapIndexed { i, e -> "id: ${i + 5}\nevent: a2ui\ndata: $e\n\n" },
        )
        SyncEngine(this, http, CoroutineScope(Dispatchers.Unconfined)).cycle()
    }

    @Test fun waiting_since_or_no_line() = runTest {
        val s = store()
        s.read("""{"surface_id":"listed","created_at":"2026-12-22T13:40:00+00:00"},{"surface_id":"silent"}""", card("arrived"))
        assertEquals("Waiting since Dec 22 13:40 UTC", Words.waitingSince(s.createdAt["listed"]))
        assertNull(Words.waitingSince(s.createdAt["silent"]))
        assertNull(Words.waitingSince(s.createdAt["arrived"]), "only the list knows when a card was made")
        s.apply(6, j("""{"deleteSurface":{"surfaceId":"listed"}}"""))
        s.apply(7, j(card("listed")))
        assertEquals("Waiting since Dec 22 13:40 UTC", Words.waitingSince(s.createdAt["listed"]), "Nous replaced the card: it waits since the first")
    }

    @Test fun updated_comes_from_the_list_and_then_from_the_stream() = runTest {
        val s = store()
        s.read("""{"surface_id":"a","updated_at":"2026-12-22T13:50:00+00:00"},{"surface_id":"b","updated_at":"2026-12-22T13:55:00+00:00"}""", card("arrived"))
        val change = j("""{"updateDataModel":{"surfaceId":"a","path":"/x","value":1}}""")
        s.apply(3, change)
        assertEquals("Updated Dec 22 13:50 UTC", Words.updated(s.updatedAt["a"]), "the snapshot had this change already")
        s.apply(6, change)
        assertEquals("Updated Dec 22 14:05 UTC", Words.updated(s.updatedAt["a"]))
        assertEquals("Updated Dec 22 13:55 UTC", Words.updated(s.updatedAt["b"]))
        assertEquals("Updated Dec 22 14:05 UTC", Words.updated(s.updatedAt["arrived"]))
    }
}
