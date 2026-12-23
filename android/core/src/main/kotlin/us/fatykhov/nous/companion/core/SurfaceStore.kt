package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonObject

/** One live surface as the client holds it (mirror of `SurfaceState`). */
data class SurfaceState(
    val surfaceId: String,
    val catalogId: String,
    val components: Map<String, JsonObject>,
    val dataModel: JsonElement,
    val nonce: String,
    val priority: Int,
    /** F093 theme id; empty = nous-default. */
    val theme: String,
    val title: String,
)

/** What stays of a card that was answered on this phone: its title, the answer in words, and when Nous took it. */
data class Answered(val title: String, val answer: String, val at: String)

enum class Connection { CONNECTING, LIVE, RESYNCING, ERROR }

/**
 * Port of `store.svelte.ts` (spec §3.2 R3, R4, R5, R7, R9). Pure Kotlin:
 * observers subscribe through [onChange]; the clock is injected so tests
 * hand-feed time instead of faking timers.
 *
 * Not thread-safe — the app confines it to the main dispatcher.
 */
class SurfaceStore(private val nowMs: () -> Long = System::currentTimeMillis) {
    private val _surfaces = LinkedHashMap<String, SurfaceState>()
    val surfaces: Map<String, SurfaceState> get() = _surfaces
    var connection: Connection = Connection.CONNECTING
        set(v) { field = v; changed() }

    val activity = HashMap<String, Activity>()
    val doneAt = HashMap<String, Long>()
    val tappedAt = HashMap<String, Long>()
    val stampSeen = HashMap<String, String>()

    /** ISO times by card. Only the list says when a card was made; a card that Nous replaces under its id keeps that time. */
    val createdAt = HashMap<String, String>()
    /** From the list, then from every change the stream brings. */
    val updatedAt = HashMap<String, String>()

    /** Cards answered here, by id, in memory only: the list and the open card show them in place until the person leaves. */
    private val _answered = LinkedHashMap<String, Answered>()
    val answered: Map<String, Answered> get() = _answered
    /** The same for the chat, which shows them until the app ends. */
    private val _answeredInChat = HashMap<String, Answered>()
    val answeredInChat: Map<String, Answered> get() = _answeredInChat
    /** The nonce of the question that was answered. Another one under the same id is a new question. */
    private val answeredNonce = HashMap<String, String?>()
    fun keepAnswered(surfaceId: String, a: Answered) { keep(surfaceId, a, _surfaces[surfaceId]?.nonce); changed() }
    private fun keep(id: String, a: Answered, nonce: String?) { _answered[id] = a; _answeredInChat[id] = a; answeredNonce[id] = nonce }
    fun forgetAnswered() { if (_answered.isNotEmpty()) { _answered.clear(); changed() } }

    /** An answer on its way to the question with this [nonce]. [gone] once Nous has taken the card away, which is mostly before the reply is here. */
    private class Awaited(val nonce: String?, var gone: Boolean = false)
    private val awaited = HashMap<String, Awaited>()
    /** From here until [replied] the card stays in its place: only the reply says whether this answer counted. */
    fun awaitReply(surfaceId: String) { awaited[surfaceId] = Awaited(_surfaces[surfaceId]?.nonce) }
    /** [a] only if Nous took the answer. A new question that came under this id meanwhile stays, and no answer stands in its place. */
    fun replied(surfaceId: String, a: Answered? = null) {
        val asked = awaited.remove(surfaceId) ?: return   // after a fresh start
        val kept = a?.takeIf { _surfaces[surfaceId].let { it == null || it.nonce == asked.nonce } }
        if (kept != null) keep(surfaceId, kept, asked.nonce)
        if (asked.gone || kept != null) { _surfaces.remove(surfaceId); activity.remove(surfaceId) }
        changed()
    }

    /** What a person put into a field, for when the card is loaded again. [base] is the server's value from when typing began. */
    private class Typed(val nonce: String, val base: JsonElement?, val value: JsonElement?, val at: Long)
    /** By card, then by path. In memory only. */
    private val typed = HashMap<String, HashMap<String, Typed>>()

    /** A person's edit of a field: [patchLocal], and noted for a reload of the card. Never what a [secret] (obscured) field has. */
    fun edit(surfaceId: String, path: String, value: JsonElement?, secret: Boolean): Boolean {
        val s = _surfaces[surfaceId] ?: return false
        val fields = typed.getOrPut(surfaceId) { HashMap() }
        val before = fields[path]
        if (secret) fields.remove(path)
        else fields[path] = Typed(s.nonce, if (before != null) before.base else Pointer.get(s.dataModel, path), value, nowMs())
        return patchLocal(surfaceId, path, value)
    }

    /** The server wrote the card: a typed text comes back where the server left the field as it was, and is forgotten where it did not. */
    private fun restoreTyped(id: String) {
        val s = _surfaces[id] ?: return
        var model: JsonElement = s.dataModel
        typed[id]?.entries?.removeAll { (path, t) ->
            val held = Pointer.get(model, path)
            when {
                t.nonce.isEmpty() || t.nonce != s.nonce -> true
                held == t.value -> false   // before the age: whoever types on after a pause still needs the base
                held != t.base || nowMs() - t.at > TYPED_MS -> true
                else -> { model = Pointer.set(model, path, t.value) ?: model; false }
            }
        }
        _surfaces[id] = s.copy(dataModel = model)
    }

    /** Nous took a press on this card: what was typed has been sent. */
    fun forgetTyped(surfaceId: String) { typed.remove(surfaceId) }

    /** Highest seq seen — the resume point, NOT the dedupe test. */
    var lastSeq: Long = 0; private set
    private var seenFloor = 0L
    private var seen = HashSet<Long>()
    private val surfaceUpto = HashMap<String, Long>()
    private var activitySeq = 0L

    private val listeners = java.util.concurrent.CopyOnWriteArrayList<() -> Unit>()
    fun onChange(l: () -> Unit) { listeners += l }
    private fun changed() { listeners.forEach { it() } }

    private fun markSeen(seq: Long): Boolean {
        if (seq <= seenFloor || seq in seen) return false
        seen.add(seq)
        // Advance the floor ONLY through the contiguous prefix.
        while (seen.contains(seenFloor + 1)) { seenFloor += 1; seen.remove(seenFloor) }
        return true
    }

    /** Record a snapshot watermark. Deliberately does NOT raise [lastSeq]. */
    fun setSurfaceUpto(surfaceId: String, uptoSeq: Long) {
        surfaceUpto[surfaceId] = maxOf(surfaceUpto[surfaceId] ?: 0L, uptoSeq)
        settleModelHold(surfaceId)
    }

    private fun targetOf(env: JsonObject): String? {
        for (k in listOf("createSurface", "updateComponents", "updateDataModel", "deleteSurface")) {
            val id = (env[k] as? JsonObject)?.get("surfaceId")?.stringOrNull
            if (id != null) return id
        }
        return null
    }

    /** Apply one envelope; seq=null bypasses dedupe (snapshot hydration). */
    fun apply(seq: Long?, envelope: JsonObject) {
        if (seq != null) {
            if (!markSeen(seq)) return
            lastSeq = maxOf(lastSeq, seq)
            val target = targetOf(envelope)
            if (target != null && seq <= (surfaceUpto[target] ?: 0L)) return
            if (target != null) updatedAt[target] = java.time.Instant.ofEpochMilli(nowMs()).toString()
        }
        (envelope["createSurface"] as? JsonObject)?.let { cs ->
            val id = cs["surfaceId"]?.stringOrNull ?: return
            val ext = ((cs["metadata"] as? JsonObject)?.get("extensions") as? JsonObject) ?: JsonObject(emptyMap())
            val comps = LinkedHashMap<String, JsonObject>()
            (cs["components"] as? JsonArray)?.forEach { c ->
                val o = c as? JsonObject ?: return@forEach
                o["id"]?.stringOrNull?.let { comps[it] = o }
            }
            _surfaces[id] = SurfaceState(
                surfaceId = id,
                catalogId = cs["catalogId"]?.stringOrNull ?: "",
                components = comps,
                dataModel = cs["dataModel"] ?: JsonObject(emptyMap()),
                nonce = ext["com_nous_nonce"]?.let { jsToString(it) } ?: "",
                priority = (ext["com_nous_priority"] as? JsonPrimitive)?.doubleOrNull?.toInt() ?: 0,
                theme = ext["com_nous_theme"]?.let { jsToString(it) } ?: "",
                title = ext["com_nous_title"]?.let { jsToString(it) } ?: "",
            )
            restoreTyped(id)
            awaited[id]?.gone = false
            if (id in _answeredInChat && answeredNonce[id] != _surfaces[id]?.nonce) { _answered.remove(id); _answeredInChat.remove(id) }
            observe(id, seq)
            changed(); return
        }
        (envelope["updateComponents"] as? JsonObject)?.let { uc ->
            val id = uc["surfaceId"]?.stringOrNull ?: return
            val s = _surfaces[id] ?: return
            val merged = LinkedHashMap(s.components)
            (uc["components"] as? JsonArray)?.forEach { c ->
                val o = c as? JsonObject ?: return@forEach
                o["id"]?.stringOrNull?.let { merged[it] = o }
            }
            _surfaces[id] = s.copy(components = merged)
            changed(); return
        }
        (envelope["updateDataModel"] as? JsonObject)?.let { ud ->
            val id = ud["surfaceId"]?.stringOrNull ?: return
            val s = _surfaces[id] ?: return
            val path = ud["path"]?.stringOrNull
            val value = ud["value"]?.let { if (it is JsonNull) null else it }
            val model = if (path == null || path.isEmpty() || path == "/") (value ?: JsonObject(emptyMap()))
                else (Pointer.set(s.dataModel, path, value) ?: JsonObject(emptyMap()))
            _surfaces[id] = s.copy(dataModel = model)
            restoreTyped(id)
            observe(id, seq)
            changed(); return
        }
        (envelope["deleteSurface"] as? JsonObject)?.let { ds ->
            val id = ds["surfaceId"]?.stringOrNull ?: return
            forgetTyped(id)
            awaited[id]?.let { it.gone = true; return }
            _surfaces.remove(id)
            // Nothing in flight any more; tappedAt/doneAt stay for the replacement's create.
            activity.remove(id)
            changed()
        }
    }

    /**
     * A LOCAL two-way-binding write (an input's keystroke): patches the model
     * in place with no seq, no observe(), no network — exactly the web's
     * `setPointer(surface.dataModel, …)` from an adapter. Returns false when
     * the surface is not held.
     */
    fun patchLocal(surfaceId: String, path: String, value: JsonElement?): Boolean {
        val s = _surfaces[surfaceId] ?: return false
        _surfaces[surfaceId] = s.copy(dataModel = Pointer.set(s.dataModel, path, value) ?: JsonObject(emptyMap()))
        changed()
        return true
    }

    private fun observe(surfaceId: String, seq: Long?) {
        val meta = (_surfaces[surfaceId]?.dataModel as? JsonObject)?.get("meta") as? JsonObject
        val record = activity[surfaceId]
        if (seq != null) record?.applied?.add(seq)
        val p = ActivityRules.pendingActionOf(meta)
        if (p != null) {
            if (stampSeen[surfaceId] != p.key) {
                stampSeen[surfaceId] = p.key
                if (record?.holdFor == HoldFor.STAMP) endActivity(surfaceId, false)
            }
            ActivityRules.parseIsoMs(p.at)?.let { tappedAt[surfaceId] = it }
        } else {
            val tapped = tappedAt.remove(surfaceId)
            if (tapped != null) {
                val composedAt = meta?.get("composedAt")?.stringOrNull
                if (composedAt != null && ActivityRules.recomposedAfter(composedAt, tapped)) doneAt[surfaceId] = nowMs()
            }
        }
        settleModelHold(surfaceId)
    }

    private fun settleModelHold(surfaceId: String) {
        val r = activity[surfaceId] ?: return
        if (r.holdFor == HoldFor.MODEL && modelArrived(surfaceId, r)) endActivity(surfaceId, true)
    }

    /** Hydration-first reconnect: drop local surfaces the index no longer lists. */
    fun pruneAbsent(liveIds: Set<String>) {
        typed.keys.retainAll(liveIds)
        for (id in _surfaces.keys.toList()) if (id !in liveIds) {
            val asked = awaited[id]
            if (asked != null) { asked.gone = true; continue }
            _surfaces.remove(id); surfaceUpto.remove(id); activity.remove(id)
        }
        changed()
    }

    /** Everything at/below the hydration watermark counts as delivered. */
    fun setDeliveredFloor(seq: Long) {
        if (seq <= seenFloor) return
        seenFloor = seq
        lastSeq = maxOf(lastSeq, seq)
        seen = seen.filterTo(HashSet()) { it > seq }
    }

    fun beginActivity(surfaceId: String, kind: ActivityKind, id: String): Long {
        val token = ++activitySeq
        activity[surfaceId] = Activity(kind, id, nowMs(), token, stampSeenBefore = stampSeen[surfaceId])
        doneAt.remove(surfaceId)
        changed()
        return token
    }

    fun endActivityIf(surfaceId: String, token: Long, ok: Boolean) {
        if (activity[surfaceId]?.token == token) endActivity(surfaceId, ok)
    }

    fun holdForStamp(surfaceId: String, token: Long): Boolean {
        val a = activity[surfaceId]
        if (a?.token != token) return false
        if (stampSeen[surfaceId] != a.stampSeenBefore) { endActivity(surfaceId, false); return false }
        activity[surfaceId] = a.copy(holdSince = nowMs(), holdFor = HoldFor.STAMP)
        return true
    }

    fun holdForModel(surfaceId: String, token: Long, seq: Long?): Boolean {
        var a = activity[surfaceId]
        if (a?.token != token) return false
        a = a.copy(seq = seq); activity[surfaceId] = a
        if (modelArrived(surfaceId, a)) { endActivity(surfaceId, true); return false }
        activity[surfaceId] = a.copy(holdSince = nowMs(), holdFor = HoldFor.MODEL)
        return true
    }

    private fun modelArrived(surfaceId: String, a: Activity): Boolean {
        if (_surfaces[surfaceId] == null || a.seq == null) return false
        return a.seq <= (surfaceUpto[surfaceId] ?: 0L) || a.applied.contains(a.seq)
    }

    fun endActivity(surfaceId: String, ok: Boolean) {
        activity.remove(surfaceId)
        if (ok) doneAt[surfaceId] = nowMs()
        changed()
    }

    fun markDone(surfaceId: String) { doneAt[surfaceId] = nowMs(); changed() }

    /** Everything, including transient activity — a fresh start. */
    fun reset() {
        resync(); activity.clear(); doneAt.clear(); tappedAt.clear(); stampSeen.clear()
        _answered.clear(); _answeredInChat.clear(); awaited.clear(); createdAt.clear(); updatedAt.clear(); typed.clear(); changed()
    }

    /** control:resync / reconnect: surfaces and cursors restart; in-flight activity (R5) and typed text are KEPT. */
    fun resync() {
        _surfaces.clear(); lastSeq = 0; seenFloor = 0; seen = HashSet(); surfaceUpto.clear(); changed()
    }

    /** Feed order: priority desc, then insertion order (stable sort). */
    fun ordered(): List<SurfaceState> = _surfaces.values.sortedByDescending { it.priority }

    private fun jsToString(e: JsonElement): String = when (e) {
        is JsonNull -> ""          // TS `?? ''` on an explicit null
        is JsonPrimitive -> e.content   // String(x) for a number gives its JS repr; nonce/theme/title are strings in practice
        else -> e.toString()
    }

    private companion object { const val TYPED_MS = 10 * 60_000L }
}
