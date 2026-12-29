package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

enum class PageStatus { LOADING, READY, LATE, STOPPED, UNAVAILABLE }

/** The HTML pages of Nous (F130). The rules are those of dashboard-app/src/companion/page.ts: change both. */
object Pages {
    private val ENGINE = JsRegex.compile("(?:^|\\s)(?:Chrome|Chromium)/([0-9]{3,4})(?=\\.|\\s|$)")

    fun supports(agent: String): Boolean = (ENGINE.find(agent)?.groupValues?.get(1)?.toIntOrNull() ?: 0) >= 156

    /** Where the server has this version. Its shell stands below it. */
    fun path(surfaceId: String, version: Int): String = "/a2ui/pages/${encodeURIComponent(surfaceId)}/$version"

    /** What app.refresh gets when nobody pressed Refresh. */
    val AUTO = JsonObject(mapOf("auto" to JsonPrimitive(true)))

    /** What app.query gets. */
    fun question(query: String, inputs: JsonObject) = JsonObject(mapOf("query" to JsonPrimitive(query), "inputs" to inputs))

    /**
     * What a page wrote for Nous, as the person sees it and as it is sent, or null when it may not be sent. Only spaces and line breaks at its
     * ends are cut off. Nothing in it is changed: a character that is not seen, or that changes how others are read, is refused.
     */
    fun message(text: String): String? {
        val cut = text.trim(' ', '\n')
        if (cut.length !in 1..500 || cut.startsWith('/') || cut.count { it == '\n' } > 9) return null
        return cut.takeIf { it.codePoints().allMatch { c -> c == '\n'.code || c == 0x200D || Character.getType(c).toByte() !in HIDDEN } }
    }
    private val HIDDEN = setOf(Character.CONTROL, Character.FORMAT, Character.LINE_SEPARATOR, Character.PARAGRAPH_SEPARATOR, Character.PRIVATE_USE, Character.SURROGATE)

    /** The words of a list on the card. Anything else in it is left out. */
    fun words(list: JsonElement?): List<String> = (list as? JsonArray).orEmpty().mapNotNull { it.stringOrNull?.trim()?.ifEmpty { null } }

    fun composedAt(meta: JsonElement?): Long? = (meta as? JsonObject)?.get("composedAt")?.stringOrNull?.let(ActivityRules::parseIsoMs)

    /** [news]: what the updates of the open page brought. */
    fun age(meta: JsonElement?, zone: ZoneId, news: PageNews = PageNews()): String {
        val live = ((meta as? JsonObject)?.get("live") as? JsonPrimitive)?.booleanOrNull == true
        val at = listOfNotNull(composedAt(meta), news.checkedAt.takeIf { live }).maxOrNull()
        return when {
            live && news.failed -> "Could not update." + if (at == null) "" else " Data from " + Words.clock(at, zone)
            at == null -> if (live) "Live data" else "Fixed content"
            live -> "Live data, updated " + Words.clock(at, zone)
            else -> "Fixed content from " + DateTimeFormatter.ofPattern("d MMM", Locale.US).withZone(zone).format(Instant.ofEpochMilli(at))
        }
    }
}

/** When Nous last looked for new data, and whether the last try failed. */
data class PageNews(val checkedAt: Long? = null, val failed: Boolean = false)

/**
 * Brings new data to one open page by itself, every [seconds]. The data comes over the stream like any other; [ask] only makes Nous look for it.
 * [age]: how old the data was when the page opened. [elapsed] is a clock that nobody sets. On one thread.
 */
class PageUpdates(
    private val scope: CoroutineScope,
    seconds: Long,
    private val age: () -> Long?,
    private val elapsed: () -> Long,
    private val ask: suspend () -> CallResult,
    private val tell: (PageNews) -> Unit,
) {
    private val every = if (seconds <= 0) 0 else seconds.coerceIn(15, 86_400) * 1_000
    private var front = false
    private var ready = false
    private var on = false
    private var connected = false
    private var pressed = false
    private var failures = 0
    private var due: Long? = null
    private var news = PageNews()
    private var job: Job? = null

    /** The app is on the screen or not. To be called at once: a screen that is not seen is not drawn again, so nothing that waits for that hears of it. */
    fun front(now: Boolean) { front = now; turn() }

    fun see(ready: Boolean, live: Boolean) {
        if (live && !connected) failures = 0
        connected = live
        this.ready = ready
        turn()
    }

    private fun turn() {
        val now = front && ready && connected
        if (on == now) return
        on = now
        plan()
    }

    /** Refresh was pressed: it reads anew, so an update that runs is not waited for, and none begins before its answer. */
    fun pressed() { job?.cancel(); pressed = true; failures = 0 }

    fun answered(got: CallResult) {
        val at = (got.value as? JsonObject)?.get("checkedAt")?.stringOrNull?.let(ActivityRules::parseIsoMs)
        failures = if (got.ok) 0 else failures + 1
        news = PageNews(at ?: news.checkedAt, !got.ok)
        due = elapsed() + every   // from the answer on, also after a failure
        pressed = false
        tell(news)
        plan()
    }

    private fun plan() {
        job?.cancel()
        if (!on || pressed || every == 0L || failures >= 3) return
        val at = due ?: (elapsed() + (every - (age() ?: every)).coerceIn(0, every)).also { due = it }
        job = scope.launch {
            delay((at - elapsed()).coerceAtLeast(0))
            val got = ask()
            ensureActive()
            answered(got)
        }
    }
}

/**
 * The talk with one page that is open. [say] takes what goes to it. The page is not trusted: only known words with known fields are heard,
 * and each has a limit. On one thread.
 */
class PageTalk(
    scope: CoroutineScope,
    private val say: (String) -> Unit,
    private val status: (PageStatus) -> Unit,
    private val link: (String) -> Unit,
    private val error: (String) -> Unit,
    private val queries: List<String> = emptyList(),
    /** Null when this page may not ask Nous. */
    private val nous: PageAsking? = null,
    private val ask: suspend (query: String, inputs: JsonObject) -> CallResult = { _, _ -> CallResult(false, null, "") },
) {
    private val own = CoroutineScope(scope.coroutineContext + Job(scope.coroutineContext.job))
    private var ready = false
    private var loaded = false
    private var taken = false
    private var shown = false
    private val front = MutableStateFlow(true)
    private val visible get() = front.value
    private var missed = 0
    private var errors = 0
    private var latest: JsonElement? = null
    private var theme = JsonObject(emptyMap())
    private var sending: Job? = null
    private var online = true
    private class Query(val id: Long, val name: String, val inputs: JsonObject)
    private val waiting = ArrayDeque<Query>()
    private var asking = false
    private var lately = 0
    private class Asked(val id: Long, val text: String) { var sent = false }
    /** The one message to Nous that stands there or waits for its answer. */
    private var asked: Asked? = null
    private var rest: Job? = null

    init { own.launch { watch() } }

    private suspend fun watch() {
        // Time that the page is not seen does not count.
        var seconds = 0
        while (!shown) { delay(1_000); if (visible && !shown && ++seconds >= 10) { hangs = true; status(PageStatus.LATE); return } }
        while (true) {
            delay(5_000)
            if (!visible) continue
            if (missed >= 3) { hangs = true; status(PageStatus.STOPPED); return }
            missed++
            tell("ping")
        }
    }

    private fun tell(type: String, fields: Map<String, JsonElement> = emptyMap()) = say(JsonObject(mapOf("type" to JsonPrimitive(type)) + fields).toString())

    /** [text] as the document around the page passed it on. */
    fun heard(text: String) {
        if (text.length > 4_000) return
        val m = try { Json.parseToJsonElement(text) as? JsonObject } catch (_: Exception) { null } ?: return
        when (m["type"]?.stringOrNull) {
            // From the document around it, which passes on no such word of the page.
            "loaded" -> if ((m["page"] as? JsonPrimitive)?.booleanOrNull != true) { stop(); status(PageStatus.UNAVAILABLE) } else {
                loaded = true
                tell("init", data() + ("theme" to theme) + if (can.isEmpty()) emptyMap() else mapOf("can" to JsonArray(can.map(::JsonPrimitive))))
                see(visible)
                tell("ping")   // its answer says that the page has taken its colours and data
            }
            "ready" -> { ready = true; show() }
            "pong" -> { missed = 0; if (loaded) taken = true; show() }
            "link" -> m["id"]?.stringOrNull?.let(link)
            "query" -> query(m)
            "ask" -> ask(m)
            "error" -> m["message"]?.stringOrNull?.let { if (errors++ < 10) error(it.take(300)) }
        }
    }

    private val can = listOfNotNull("query".takeIf { queries.isNotEmpty() }, "ask".takeIf { nous != null })
    private fun idOf(m: JsonObject) = (m["id"] as? JsonPrimitive)?.takeIf { !it.isString }?.longOrNull?.takeIf { it in 0..1_000_000_000 }

    /** The page wants to say something to Nous. The person sees the text first. `pressed` is what the document around the page knows itself: a page cannot make it up. */
    private fun ask(m: JsonObject) {
        val id = idOf(m) ?: return
        if (nous == null) return no(id, "unavailable")
        val text = m["text"]?.stringOrNull?.let(Pages::message)
        if (text == null || (m["pressed"] as? JsonPrimitive)?.booleanOrNull != true) return no(id, "refused")
        if (!visible || !shown || asked != null || !nous.free()) return no(id, "busy")
        if (!online) return no(id, "failed")
        if (rest?.isActive == true) return no(id, "busy")
        asked = Asked(id, text)
        nous.note(null)
        nous.show(text)
    }

    /** The person does not want it sent. */
    fun cancel() {
        val was = asked?.takeIf { !it.sent } ?: return
        asked = null
        nous?.show(null)
        rest = own.launch { delay(10_000) }
        no(was.id, "cancelled")
    }

    /** The person sends what stands there. */
    fun send() {
        val now = asked?.takeIf { !it.sent } ?: return
        val nous = nous ?: return
        now.sent = true
        nous.show(null)
        nous.note(PageNote.ANSWERING)
        own.launch {
            val got = nous.ask(now.text, front)
            asked = null
            nous.note(if (got.data != null) null else if (got.refused) PageNote.NOT_SENT else PageNote.NO_ANSWER)
            if (got.data != null) yes(now.id, got.data) else no(now.id, got.code)
        }
    }

    /** The page asks for data. Only what its card declares goes to Nous, one at a time, and the page never gets the words of the server. */
    private fun query(m: JsonObject) {
        val id = idOf(m) ?: return
        val name = m["query"]?.stringOrNull; val inputs = m["inputs"] as? JsonObject
        if (name == null || name !in queries || inputs == null || inputs.toString().length > 2_000) return no(id, "refused")
        if (!visible || waiting.size >= 3) return no(id, "busy")
        if (!online) return no(id, "failed")
        val query = Query(id, name, inputs)
        waiting += query
        if (asking) own.launch { delay(30_000); if (waiting.remove(query)) no(id, "busy") }   // the page has given up by now
        next()
    }

    private fun next() {
        while (!asking) {
            val query = waiting.removeFirstOrNull() ?: return
            if (lately >= 30) { no(query.id, "busy"); continue }
            asking = true; lately++
            own.launch { delay(60_000); lately-- }
            own.launch {
                val got = withTimeoutOrNull(25_000) { ask(query.name, query.inputs) }
                val data = got?.takeIf { it.ok }?.let { (it.value as? JsonObject)?.get("data") }
                if (data != null) yes(query.id, data)
                else no(query.id, when (got?.status) { 422 -> "refused"; 429 -> "busy"; 404 -> "unavailable"; else -> "failed" })
                asking = false
                next()
            }
        }
    }

    private fun yes(id: Long, data: JsonElement) = tell("answer", mapOf("id" to JsonPrimitive(id), "ok" to JsonPrimitive(true), "data" to data))

    private fun no(id: Long, code: String) = tell("answer", mapOf("id" to JsonPrimitive(id), "ok" to JsonPrimitive(false), "code" to JsonPrimitive(code)))

    fun online(now: Boolean) { online = now; if (!now) drop("failed") }

    private fun drop(code: String) { while (true) no((waiting.removeFirstOrNull() ?: break).id, code) }

    /** Not before it says so itself and has its colours and data. */
    private fun show() { if (!shown && ready && taken) { shown = true; status(PageStatus.READY) } }

    private fun data() = latest?.let { mapOf("data" to it) }.orEmpty()

    /** At most every 250 ms. What comes meanwhile is replaced by the newest. */
    fun data(now: JsonElement) {
        if (now == latest) return
        latest = now
        if (!loaded || sending?.isActive == true) return
        sending = own.launch { do { val sent = latest; tell("data", data()); delay(250) } while (latest != sent) }
    }

    fun theme(colors: Map<String, String>) {
        theme = buildJsonObject { colors.forEach { (name, color) -> put(name, color) } }
        if (loaded) tell("theme", mapOf("theme" to theme))
    }

    fun see(now: Boolean) {
        front.value = now
        if (now) missed = 0   // a page that hangs still hangs when it is taken away
        if (loaded) tell("visible", mapOf("visible" to JsonPrimitive(now)))
        if (!now) drop("busy")
    }

    /** It was given up. */
    var hangs = false; private set
    /** Nothing it was asked is open. */
    val answers get() = shown && missed == 0

    fun stop() = own.cancel()
}
