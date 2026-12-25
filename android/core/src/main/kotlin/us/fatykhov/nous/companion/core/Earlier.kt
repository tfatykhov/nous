package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.text.Normalizer
import java.time.LocalDate
import java.time.YearMonth
import java.time.ZoneId

/** A conversation before the current one. It counts for the day of its [first] message, which came [at] this moment (ISO 8601). */
data class Conversation(val session: String, val first: Long, val at: String, val messages: Int, val title: String, val telegram: Boolean)

/** A message with the words searched for: the plain text around its first [match]. [field]: where that stands ("text", or "name", "caption" or "title" of a file). [current]: in the current conversation. */
data class Hit(
    val id: Long, val session: String, val at: String, val mine: Boolean, val current: Boolean,
    val field: String, val left: String, val match: String, val right: String,
)

/** The days from the first to the last, both included. */
data class Days(val from: LocalDate, val to: LocalDate)

/**
 * The earlier conversations of docs/reference/companion-chat.md, for reading only and in memory only. Nothing here touches [Chat]:
 * what it holds, where it reads on and what waits to be sent. [refused] is called when an answer was none of these:
 * the chat then finds out why. Used on the main thread, like [Chat].
 */
class Earlier(
    private val http: Http,
    private val scope: CoroutineScope,
    private val parsing: CoroutineDispatcher = Dispatchers.Default,
    /** As for [Steps.at]. */
    private val steadyMs: () -> Long,
    private val refused: suspend (Http.Response) -> Unit = {},
) {
    /** The newest first. */
    val list = Pages<Conversation>({ it.first }, { last -> if (last == null) "" else "&before=${last.first}" }) { o, _ ->
        o.getValue("conversations").jsonArray.map { conversation(it.jsonObject) } to o.getValue("more").jsonPrimitive.boolean
    }
    /** Only conversations of these days are in the [list]; null for all. */
    var days: Days? = null; private set

    /** The conversation that is open, from its first message on: so nothing comes in above what is being read. */
    val reader = Pages<ChatMessage>({ it.id }, { last -> "&after=${last?.id ?: 0}" }) { o, held ->
        Page(o, held.associateBy { it.id }, steadyMs()).let { it.messages to it.more }
    }
    var session: String? = null; private set

    val search = Search()

    /** How many conversations began on each day of the month last asked for; null until that is here. */
    var counts: Map<LocalDate, Int>? = null; private set
    var countsFailed = false; private set
    private var counting: Job? = null

    private val listeners = java.util.concurrent.CopyOnWriteArrayList<() -> Unit>()
    fun onChange(l: () -> Unit) { listeners += l }
    private fun changed() { listeners.forEach { it() } }

    /** Reads the list anew, for the days of this [zone]. */
    fun load(zone: ZoneId, days: Days? = this.days) {
        this.days = days
        list.load("/conversation/earlier?tz=" + encodeURIComponent(zone.id) + if (days == null) "" else "&from=${days.from}&to=${days.to}")
    }

    /** Opens a conversation, or reads the open one anew: a card in it can have ended since. */
    fun open(session: String) {
        this.session = session
        reader.load("/conversation/messages?session=${encodeURIComponent(session)}&limit=100&$ALL_PARTS")
    }

    /** The conversation of the reply [id] when another one has begun since, else "". Null when Nous did not say. */
    suspend fun holding(id: Long): String? = ask(replyPath(id)) { o ->
        Page(o, emptyMap(), 0).run { messages.find { it.id == id && id < (start ?: 0) }?.session.orEmpty() }
    }

    fun count(month: YearMonth, zone: ZoneId) {
        counting?.cancel()
        counts = null; countsFailed = false
        changed()
        counting = scope.launch {
            counts = ask("/conversation/days?tz=${encodeURIComponent(zone.id)}&month=$month") { o ->
                o.getValue("days").jsonObject.entries.associate { (day, count) -> LocalDate.parse(day) to count.jsonPrimitive.int }
            }
            countsFailed = counts == null
            changed()
        }
    }

    /** With the chat: the pairing has ended, or the chat is closed. */
    fun clear() {
        counting?.cancel()
        counts = null; countsFailed = false; days = null; session = null
        list.clear(); reader.clear(); search.reset(); search.words = ""
        changed()
    }

    /** A refusal, or a page to sign in, which can also come with a 200: what is not shown again is not shown from before either. Any other answer takes nothing away. */
    private fun ends(res: Http.Response) = res.status < 400 || res.status == 401 || res.status == 403

    private suspend fun <R : Any> ask(path: String, parse: (JsonObject) -> R): R? =
        askJson(parsing, { if (ends(it)) { search.reset(); list.drop(); reader.drop(); counts = null }; refused(it) }) { http.get(path) }?.let { withContext(parsing) { try { parse(it) } catch (_: Exception) { null } } }

    private fun conversation(o: JsonObject) = Conversation(
        o.text("session"), o.getValue("first").jsonPrimitive.long, o.text("at"), o.getValue("messages").jsonPrimitive.int, o.text("title"), o.getValue("telegram").jsonPrimitive.boolean,
    )

    /**
     * A search in the messages that Nous keeps, the newest first. The words go nowhere but into the request,
     * and with what was found they are held in memory only, until other words are searched for or "Earlier" is left.
     */
    inner class Search {
        /** In the field, as typed. */
        var words = ""; internal set
        /** What was searched for. It stays while other words are typed. */
        var asked = ""; private set
        /** Before a search the conversations stand there. */
        val on get() = asked.isNotEmpty()
        /** The field holds no other words than those searched for. */
        val same get() = on && term == asked
        /** The words were not searched for, because they are more than Nous takes. */
        var tooLong = false; private set
        var hits: List<Hit> = emptyList(); private set
        /** Older messages than this one were not searched yet; null when all were. */
        var before: Long? = null; private set
        /** When the oldest message searched so far came (ISO 8601). */
        var back: String? = null; private set
        var loading = false; private set
        var failed = false; private set
        /** The one that was opened last. */
        var opened: Hit? = null; private set
        private var job: Job? = null

        private val term get() = Normalizer.normalize(words.trim().replace(SPACES, " "), Normalizer.Form.NFC)

        /** An emptied field ends the search. */
        fun type(words: String) {
            if (words == this.words) return
            if (words.isBlank()) reset()
            this.words = words; tooLong = false
            changed()
        }

        fun clear() {
            if (words.isEmpty() && !on) return
            words = ""
            reset()
            changed()
        }

        internal fun reset() {
            job?.cancel()
            asked = ""; tooLong = false; loading = false; failed = false
            drop()
        }

        private fun drop() { hits = emptyList(); before = null; back = null; opened = null }

        fun open(hit: Hit) { opened = hit; changed() }

        /** Begins with the words in the field, also when it held the same ones before. */
        fun find() {
            val words = term
            if (words.isEmpty()) return clear()
            if (words.codePointCount(0, words.length) > 120) { tooLong = true; changed(); return }
            reset()
            asked = words
            more()
        }

        /** Up to 20 more, with at most four requests: one of them may search many messages and find nothing. Also after [failed]. */
        fun more() {
            if (!on || loading) return
            failed = false; loading = true
            changed()
            job = scope.launch {
                val most = hits.size + 20
                var requests = 0
                do {
                    val body = buildJsonObject { put("q", asked); before?.let { put("before", it) }; put("limit", most - hits.size) }.toString()
                    val page = askJson(parsing, { if (it.status == 401 || it.status == 403) drop(); refused(it) }) { http.postJson("/conversation/search", body) }
                        ?.let { withContext(parsing) { try { found(it) } catch (_: Exception) { null } } }
                    if (page == null) { failed = true; break }
                    hits = (hits + page.first).distinctBy { it.id }
                    before = page.second
                    back = page.third ?: back
                    changed()
                } while (before != null && hits.size < most && ++requests < 4)
                loading = false
                changed()
            }
        }

        private fun found(o: JsonObject) = Triple(
            o.getValue("hits").jsonArray.map { hit(it.jsonObject) }, o.getValue("before").jsonPrimitive.longOrNull, o.getValue("scanned_to").jsonPrimitive.contentOrNull,
        )

        private fun hit(o: JsonObject) = Hit(
            o.getValue("id").jsonPrimitive.long, o.text("session"), o.text("at"), o.text("role") == "user", o.getValue("current").jsonPrimitive.boolean,
            o.text("field"), o.text("left"), o.text("match"), o.text("right"),
        )
    }

    /** Rows that come page by page. [next] is what the request for the page after the last row says, [parse] gets the rows held so far. */
    inner class Pages<T : Any>(private val id: (T) -> Long, private val next: (T?) -> String, private val parse: (JsonObject, List<T>) -> Pair<List<T>, Boolean>) {
        var rows: List<T> = emptyList(); private set
        /** The server has rows after the last one held. */
        var more = false; private set
        /** Also before the first read: nothing is known yet. */
        var loading = true; private set
        /** The last read did not bring all that it should. */
        var failed = false; private set
        private var path = ""
        /** The last read began at the first row, not after the last one held. */
        var anew = true; private set
        private var job: Job? = null

        /** As far down as it was held, and what is held stays until then. Another [path] is another list. */
        internal fun load(path: String) {
            if (path != this.path) { clear(); this.path = path }
            read(anew = true)
        }

        fun loadMore() { if (more && !loading) read(anew = false) }

        /** Its screen is left: nothing more is asked for, and [load] begins anew. */
        fun stop() { job?.cancel() }

        /** After [failed]. */
        fun again() = read(anew)

        private fun read(anew: Boolean) {
            job?.cancel()
            this.anew = anew
            loading = true; failed = false
            changed()
            job = scope.launch {
                var held = if (anew) emptyList() else rows
                var left: Boolean
                do {
                    val known = rows
                    val (page, further) = ask(path + next(held.lastOrNull())) { parse(it, known) } ?: run { loading = false; failed = true; changed(); return@launch }
                    held = held + page
                    left = further && page.isNotEmpty()
                } while (left && held.size < rows.size)
                rows = held.distinctBy(id)
                more = left
                loading = false
                changed()
            }
        }

        internal fun drop() { rows = emptyList(); more = false }

        internal fun clear() {
            job?.cancel()
            drop()
            loading = true; failed = false; path = ""
        }
    }
}

private val SPACES = JsRegex.compile("""\s+""")
