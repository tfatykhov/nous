package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long

/** What work in the background has brought: a `report`, a `warning`, or the `result` of a task from the chat. */
data class Update(
    val id: Long,
    val kind: String,
    val source: String,
    val title: String,
    val preview: String,
    /** ISO 8601, as [readAt]. */
    val createdAt: String,
    /** Null while it is unread, on every device. */
    val readAt: String?,
    /** One of [Updates.GROUPS], or null when the server does not say. */
    val group: String? = null,
    /** Something the owner should see: a warning, or a goal that waits for them. */
    val needsLook: Boolean = kind == "warning",
) {
    val unread get() = readAt == null
}

/** An update in full. */
data class Report(val update: Update, val parts: List<ChatPart>)

/**
 * The updates of docs/reference/companion-chat.md, held in memory only. Whether one is read is the server's to say.
 * [refused] is called when an answer was none of the updates: the chat then finds out why. Used on the main thread, like [Chat].
 */
class Updates(
    private val http: Http,
    private val scope: CoroutineScope,
    private val parsing: CoroutineDispatcher = Dispatchers.Default,
    private val refused: suspend (Http.Response) -> Unit = {},
    /** The list is also read while nobody looks at it: a notification may stand for one that was read elsewhere. */
    private val wanted: () -> Boolean = { false },
) {
    /** Null while the server has not said that it has updates. */
    var unread: Int? = null; private set
    /** By falling id. */
    var rows: List<Update> = emptyList(); private set
    /** The server has rows below the last one held. */
    var more = false; private set
    /** Which of [GROUPS] is shown, null for all. Kept while the app runs. */
    var group: String? = null; private set
    /** The server tells the groups apart, so they can be chosen. */
    var grouped = false; private set
    var loading = false; private set
    /** The list was not read, or not further. */
    var failed = false; private set
    var saving = false; private set
    /** What was last marked as read did not get there. */
    var readFailed = false; private set

    /** The one that is open, and null until it is here. */
    var report: Report? = null; private set
    /** Why the open one is not here. */
    var trouble: String? = null; private set

    private var visible = false
    /** Changes with the updates, also when a file is added to one. */
    var rev: String? = null; private set
    /** The [rev] that [rows] are of. */
    private var rowsRev: String? = null
    private var list: Job? = null
    private var opening: Job? = null
    private var marking: Job? = null

    private val listeners = java.util.concurrent.CopyOnWriteArrayList<() -> Unit>()
    fun onChange(l: () -> Unit) { listeners += l }
    private fun changed() { listeners.forEach { it() } }

    /** What every read of the chat says. */
    fun news(unread: Int, rev: String) {
        if (this.unread == unread && this.rev == rev) return
        this.unread = unread
        this.rev = rev
        if (rowsRev != rev && (visible || wanted())) load()
        changed()
    }

    /** The list is on the screen. */
    fun onScreen(visible: Boolean) {
        this.visible = visible
        if (visible && (rowsRev == null || rowsRev != rev || failed)) load()
    }

    /** Shows one of [GROUPS], or all with null. What is held of it stays until the server has answered. */
    fun choose(group: String?) {
        if (group == this.group) return
        this.group = group
        if (group != null) rows = rows.filter { it.group == group }
        rowsRev = null; more = false
        load()
    }

    /** Reads the list anew, as far down as it was held. */
    fun load() = read(older = false)

    /** Below a list that is behind, the newest would stay missing: that one is read anew first. */
    fun loadOlder() { if (more && !loading) if (rowsRev == rev) read(older = true) else load() }

    private fun read(older: Boolean) {
        list?.cancel()
        loading = true
        failed = false
        changed()
        list = scope.launch {
            val of = rev
            var held = if (older) rows else emptyList()
            val last = rows.lastOrNull()?.id.takeIf { !older && rowsRev != null }   // what is held of another group says nothing about this one
            var left = true
            do {
                val body = ask { http.get("/updates?limit=30" + (held.lastOrNull()?.let { "&before=${it.id}" } ?: "") + (group?.let { "&group=$it" } ?: "")) }
                val page = body?.let { withContext(parsing) { try { Page(it) } catch (_: Exception) { null } } }
                if (page == null) { loading = false; failed = true; changed(); return@launch }
                held = held + page.updates
                left = page.more && page.updates.isNotEmpty()
                unread = page.unread
            } while (left && last != null && held.last().id > last)
            rows = held.distinctBy { it.id }.filter { last == null || it.id >= last }
            left = left || last != null && held.any { it.id < last }
            grouped = grouped || rows.any { it.group != null }
            more = left
            rowsRev = of
            loading = false
            changed()
            if (rev != of && (visible || wanted())) load()
        }
    }

    /** Reads one in full, also one that is open, and marks it as read once it is here. */
    fun open(id: Long) {
        opening?.cancel()
        if (report?.update?.id != id) report = null
        trouble = null
        changed()
        opening = scope.launch {
            val answer = try { http.get("/updates/$id?files=1") } catch (_: Exception) { currentCoroutineContext().ensureActive(); null }
            val got = answer?.takeIf { it.ok }?.let { res -> withContext(parsing) { try { report(res.body) } catch (_: Exception) { null } } }
            if (got == null) {
                val gone = answer?.status == 404 && answer.body.contains("\"NOT_FOUND\"")   // a proxy has a 404 too
                trouble = if (gone) "This update is no longer kept." else "Could not load this update."
                if (answer != null && !gone && answer.status < 500) refused(answer)
                changed()
                return@launch
            }
            report = got
            changed()
            if (got.update.unread) { ids += id; mark() }
        }
    }

    /** All up to the newest one shown, so that one which has come since stays unread. In one group, or while all are on their way, the newest of all is not held, and is asked for. */
    fun readAll() { if (group != null || rowsRev == null) { all = true; mark() } else rows.firstOrNull()?.id?.let { upTo = it; mark() } }

    /** After [readFailed]. */
    fun markAgain() { if (allFailed) all = true; mark() }

    /** What the server has yet to hear, all of it: one that was opened stays among them when the next one is. */
    private val ids = linkedSetOf<Long>()
    private var upTo = 0L
    private var all = false
    /** Only the person asks for all again: the next one opened must not take those along that have come since. */
    private var allFailed = false

    private fun mark() {
        if (saving) return
        saving = true
        readFailed = false; allFailed = false
        changed()
        marking = scope.launch {
            while (all || upTo > 0 || ids.isNotEmpty()) {
                if (all) {
                    val newest = ask { http.get("/updates?limit=1") }?.let { try { Page(it).updates.firstOrNull()?.id ?: 0 } catch (_: Exception) { null } }
                    if (newest == null) { all = false; allFailed = true; readFailed = true; break }
                    upTo = maxOf(upTo, newest); all = false
                    continue
                }
                val top = upTo; val some = ids.take(100).toSet()   // the server takes no more at once
                val body = if (top > 0) """{"up_to":$top}""" else some.joinToString(",", """{"ids":[""", "]}")
                val left = ask { http.postJson("/updates/read", body) }?.let { try { it.getValue("unread").jsonPrimitive.int } catch (_: Exception) { null } }
                if (left == null) { readFailed = true; break }
                val done = { id: Long -> if (top > 0) id <= top else id in some }
                ids.removeAll(done)
                if (upTo == top) upTo = 0
                unread = left
                // The next read of the list brings the server's own time.
                rows = rows.map { if (done(it.id) && it.unread) it.copy(readAt = it.createdAt) else it }
            }
            saving = false
            changed()
        }
    }

    /** With the chat: the pairing has ended, or this device may not chat. */
    fun clear() {
        list?.cancel(); opening?.cancel(); marking?.cancel()
        unread = null; rev = null; rowsRev = null
        rows = emptyList(); more = false; loading = false; failed = false; saving = false; readFailed = false
        report = null; trouble = null
        group = null; grouped = false
        ids.clear(); upTo = 0; all = false; allFailed = false
        changed()
    }

    private suspend fun ask(request: suspend () -> Http.Response) = askJson(parsing, refused, request)

    private class Page(o: JsonObject) {
        val updates = o.getValue("updates").jsonArray.map { update(it.jsonObject) }
        val more = o.getValue("more").jsonPrimitive.boolean
        val unread = o.getValue("unread").jsonPrimitive.int
    }

    companion object {
        val GROUPS = listOf("checks", "tasks", "goals")

        /** An answer of `/updates/<id>`. Throws when it is none. */
        fun report(body: String): Report {
            val o = Json.parseToJsonElement(body).jsonObject
            return Report(update(o), o.getValue("parts").jsonArray.map { part(it.jsonObject, null, growing = false) })
        }

        /** The rows in an answer of `/updates`. Throws when it is none. */
        fun page(body: String): List<Update> = Page(Json.parseToJsonElement(body).jsonObject).updates

        private fun update(o: JsonObject) = Update(
            o.getValue("id").jsonPrimitive.long, o.text("kind"), o.text("source"), o.text("title"), o.text("preview"),
            o.text("created_at"), (o["read_at"] as? JsonPrimitive)?.takeIf { it.isString }?.content,
            (o["group"] as? JsonPrimitive)?.content?.takeIf { it in GROUPS }, (o["needs_look"] as? JsonPrimitive)?.booleanOrNull ?: (o.text("kind") == "warning"),
        )
    }
}

/** What a good answer holds, or null. [refused] is called with the answer when Nous answered with something else. */
internal suspend fun askJson(parsing: CoroutineDispatcher, refused: suspend (Http.Response) -> Unit, request: suspend () -> Http.Response): JsonObject? {
    val res = try { request() } catch (_: Exception) { currentCoroutineContext().ensureActive(); return null }
    currentCoroutineContext().ensureActive()
    val body = if (res.ok) withContext(parsing) { try { Json.parseToJsonElement(res.body) as? JsonObject } catch (_: Exception) { null } } else null
    if (body == null && res.status < 500) { refused(res); currentCoroutineContext().ensureActive() }   // a refusal can end what asked
    return body
}
