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

    private val answer = Answered("Send the December newsletter?", "Send it", "2026-12-22T14:05:59Z")
    private fun gone(id: String) = j("""{"deleteSurface":{"surfaceId":"$id"}}""")

    /** The stream takes an answered card away, mostly before the reply is here, and a refusal must find the card in its place. */
    @Test fun a_card_waits_for_the_reply_to_its_answer() {
        for ((how, takeAway) in mapOf<String, (SurfaceStore) -> Unit>("by the stream" to { it.apply(1, gone("a")) }, "by the list" to { it.pruneAbsent(emptySet()) })) {
            val taken = store().apply { apply(null, j(card("a"))); awaitReply("a") }
            takeAway(taken)
            assertEquals(setOf("a"), taken.surfaces.keys, "$how: still in its place")
            taken.replied("a", answer)
            assertEquals(emptySet(), taken.surfaces.keys, how)
            assertEquals(answer, taken.answered["a"], how)
            val refused = store().apply { apply(null, j(card("a"))); awaitReply("a") }
            takeAway(refused)
            refused.replied("a")
            assertEquals(emptySet(), refused.surfaces.keys, "$how: gone, and not by this answer")
            assertEquals(emptyMap(), refused.answered, how)
        }
    }

    @Test fun an_answer_counts_only_when_nous_took_it() {
        val s = store().apply { apply(null, j(card("a"))) }
        s.awaitReply("a"); s.replied("a")
        assertEquals(setOf("a"), s.surfaces.keys, "refused, so it still waits")
        assertEquals(emptyMap(), s.answered)
        s.awaitReply("a"); s.replied("a", answer)
        assertEquals(emptySet(), s.surfaces.keys, "taken, also before the stream says so")
        s.apply(1, gone("a"))
        assertEquals(answer, s.answered["a"])
    }

    /** Nous replaced it while the answer to the old one was on its way: that one is refused, the new one stays. */
    @Test fun a_card_that_was_replaced_meanwhile_stays() {
        val s = store().apply { apply(null, j(card("a"))); awaitReply("a") }
        s.apply(1, gone("a")); s.apply(2, j(card("a")))
        s.replied("a")
        assertEquals(setOf("a"), s.surfaces.keys)
        s.apply(3, gone("a"))
        assertEquals(emptySet(), s.surfaces.keys, "nothing is awaited any more")
    }
}
