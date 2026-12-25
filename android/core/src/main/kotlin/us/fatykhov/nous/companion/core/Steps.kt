package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlin.math.floor

/**
 * What a reply has done so far, as the server timed it ("Reply progress" in docs/reference/companion-chat.md).
 * [at] is when these values arrived, on a clock that never jumps: a running reply is counted on from there. It
 * does not count when two are compared, so values that were held keep the moment they came in with.
 */
class Steps(val seconds: Double, val items: List<Step>, val at: Long) {
    override fun equals(other: Any?) = other is Steps && seconds == other.seconds && items == other.items
    override fun hashCode() = 31 * seconds.hashCode() + items.hashCode()

    /** The one line of a reply that has ended. */
    val summary: String get() = "${items.size} ${if (items.size == 1) "step" else "steps"}, ${time(seconds)}."

    /** The first step that did not work, -1 without one. */
    val firstFailed: Int get() = items.indexOfFirst { it.state == "failed" }

    /** The line for what did not work, or null. A single step is named by its label: its reason says why Nous took it, not why it failed. */
    val failed: String? get() {
        val failed = items.filter { it.state == "failed" }
        return when (failed.size) {
            0 -> null
            1 -> failed[0].sentence.let { if (it.isEmpty()) "1 step did not work." else "1 step did not work: $it" }
            else -> "${failed.size} steps did not work."
        }
    }

    /** What is left for thinking and writing. Counted from the whole seconds that are shown, so that they add up. */
    val rest: Double get() = (floor(seconds) - items.sumOf { floor(it.seconds) }).coerceAtLeast(0.0)

    companion object {
        fun time(seconds: Double): String {
            val whole = seconds.toLong()
            return when {
                whole < 1 -> "under 1 sec"
                whole < 60 -> "$whole sec"
                whole % 60 == 0L -> "${whole / 60} min"
                else -> "${whole / 60} min ${whole % 60} sec"
            }
        }

        /** Null when there are none, or when they cannot be read: a reply is shown without them then. */
        fun of(json: JsonElement?, at: Long): Steps? = try {
            (json as? JsonObject)?.let { o -> Steps(o.seconds(), o.getValue("items").jsonArray.map { Step(it.jsonObject) }, at) }?.takeIf { it.items.isNotEmpty() }
        } catch (_: Exception) { null }
    }
}

/** [label] and [detail] are the server's words. A [kind] or [state] this app does not know changes nothing in how it is shown. */
data class Step(val kind: String, val label: String, val detail: String?, val state: String, val seconds: Double, val count: Int, val views: List<Views> = emptyList(), val failure: String? = null) {
    internal constructor(o: JsonObject) : this(
        o["kind"]?.stringOrNull.orEmpty(), requireNotNull(o["label"]?.stringOrNull), o["detail"]?.stringOrNull,
        o["state"]?.stringOrNull.orEmpty(), o.seconds(), (o["count"] as? JsonPrimitive)?.intOrNull ?: 1,
        (o["views"] as? JsonArray).orEmpty().mapNotNull(Views::of), o["failure"]?.stringOrNull?.trim()?.ifEmpty { null },
    )

    val running: Boolean get() = state == "running"
    /** The label as a sentence: a full stop only where it has no end of its own. The web has the same rule. */
    internal val sentence: String get() = label.trim().let { if (it.isEmpty() || it.last() in ".!?…") it else "$it." }
    /** [failure] is Nous's own sentence for why it failed, where it knows one. */
    val words: String get() = when (state) { "failed" -> "$sentence ${failure ?: "It did not work."}".trim(); "stopped" -> "$sentence Stopped.".trim(); else -> label }

    /** What the pictures of this step show, null for a step without any. A browser's place is known before its first picture. */
    val sees: String? get() = if (kind == "browser") BROWSER else if (views.any { it.computer }) COMPUTER else null
}

private const val BROWSER = "Nous's browser"
private const val COMPUTER = "Nous's computer"

/** The pictures of one run, 1 to [count]. A computer's first one tells the shape of its screen. */
data class Views(val run: String, val count: Int, val computer: Boolean, val width: Int? = null, val height: Int? = null) {
    companion object {
        /** It becomes part of an address and the name of a file. */
        private val RUN = JsRegex.compile("[A-Za-z0-9_-]{1,64}")

        fun of(json: JsonElement): Views? {
            val o = json as? JsonObject ?: return null
            fun number(key: String) = (o[key] as? JsonPrimitive)?.intOrNull
            val run = o["run"]?.stringOrNull?.takeIf(RUN::matches) ?: return null
            return Views(run, number("count")?.takeIf { it >= 0 } ?: return null, o["source"]?.stringOrNull == "computer", number("width")?.takeIf { it > 0 }, number("height")?.takeIf { it > 0 })
        }
    }
}

/** Picture [n] of a run. */
data class Sight(val run: String, val n: Int, val computer: Boolean) {
    val of: String get() = if (computer) COMPUTER else BROWSER
}

/** The most pictures of one run that are offered, the newest ones. The server alone says how many there are. */
private const val MOST = 200

/** The pictures of these steps in the order they were taken. */
fun List<Step>.sights(): List<Sight> = flatMap { it.views }.flatMap { v -> (maxOf(1, v.count - MOST + 1)..v.count).map { Sight(v.run, it, v.computer) } }

/** What Nous sees in [reply] now: its last step with pictures says what it is. [ratio] is the shape of the place, which is there before the first picture. */
data class Live(val reply: Long, val computer: Boolean, val reason: String?, val ratio: Float, val sights: List<Sight>) {
    val title: String get() = if (computer) COMPUTER else BROWSER

    companion object {
        fun of(reply: ChatMessage): Live? {
            val steps = reply.steps?.items.orEmpty()
            val last = steps.lastOrNull { it.sees != null } ?: return null
            val shape = steps.flatMap { it.views }.firstOrNull { it.computer && it.width != null && it.height != null }
            val ratio = if (last.sees == BROWSER) 1.6f else shape?.let { (it.width!! / it.height!!.toFloat()).coerceIn(0.4f, 4f) } ?: (16 / 9f)
            return Live(reply.id, last.sees == COMPUTER, last.detail?.takeIf { it.isNotBlank() }, ratio, steps.filter { it.sees == last.sees }.sights())
        }
    }
}

private fun JsonObject.seconds(): Double = requireNotNull((get("seconds") as? JsonPrimitive)?.doubleOrNull?.takeIf { it.isFinite() && it >= 0 })
