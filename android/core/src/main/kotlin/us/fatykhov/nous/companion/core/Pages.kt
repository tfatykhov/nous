package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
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

    fun age(meta: JsonElement?, zone: ZoneId): String {
        val o = meta as? JsonObject
        val live = (o?.get("live") as? JsonPrimitive)?.booleanOrNull == true
        val at = o?.get("composedAt")?.stringOrNull?.let(ActivityRules::parseIsoMs)
        return when {
            at == null -> if (live) "Live data" else "Fixed content"
            live -> "Live data, updated " + Words.clock(at, zone)
            else -> "Fixed content from " + DateTimeFormatter.ofPattern("d MMM", Locale.US).withZone(zone).format(Instant.ofEpochMilli(at))
        }
    }
}

/**
 * The talk with one page that is open. [say] takes what goes to it. The page is not trusted: only known words with known fields are heard,
 * and each has a limit. On one thread.
 */
class PageTalk(
    private val scope: CoroutineScope,
    private val say: (String) -> Unit,
    private val status: (PageStatus) -> Unit,
    private val link: (String) -> Unit,
    private val error: (String) -> Unit,
) {
    private var ready = false
    private var loaded = false
    private var taken = false
    private var shown = false
    private var visible = true
    private var missed = 0
    private var errors = 0
    private var latest: JsonElement? = null
    private var theme = JsonObject(emptyMap())
    private var sending: Job? = null
    private val clock = scope.launch {
        // Time that the page is not seen does not count.
        var seconds = 0
        while (!shown) { delay(1_000); if (visible && !shown && ++seconds >= 10) { hangs = true; status(PageStatus.LATE); return@launch } }
        while (true) {
            delay(5_000)
            if (!visible) continue
            if (missed >= 3) { hangs = true; status(PageStatus.STOPPED); return@launch }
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
                tell("init", data() + ("theme" to theme))
                see(visible)
                tell("ping")   // its answer says that the page has taken its colours and data
            }
            "ready" -> { ready = true; show() }
            "pong" -> { missed = 0; if (loaded) taken = true; show() }
            "link" -> m["id"]?.stringOrNull?.let(link)
            "error" -> m["message"]?.stringOrNull?.let { if (errors++ < 10) error(it.take(300)) }
        }
    }

    /** Not before it says so itself and has its colours and data. */
    private fun show() { if (!shown && ready && taken) { shown = true; status(PageStatus.READY) } }

    private fun data() = latest?.let { mapOf("data" to it) }.orEmpty()

    /** At most every 250 ms. What comes meanwhile is replaced by the newest. */
    fun data(now: JsonElement) {
        if (now == latest) return
        latest = now
        if (!loaded || sending?.isActive == true) return
        sending = scope.launch { do { val sent = latest; tell("data", data()); delay(250) } while (latest != sent) }
    }

    fun theme(colors: Map<String, String>) {
        theme = buildJsonObject { colors.forEach { (name, color) -> put(name, color) } }
        if (loaded) tell("theme", mapOf("theme" to theme))
    }

    fun see(now: Boolean) {
        visible = now
        if (now) missed = 0   // a page that hangs still hangs when it is taken away
        if (loaded) tell("visible", mapOf("visible" to JsonPrimitive(now)))
    }

    /** It was given up. */
    var hangs = false; private set
    /** Nothing it was asked is open. */
    val answers get() = shown && missed == 0

    fun stop() { clock.cancel(); sending?.cancel() }
}
