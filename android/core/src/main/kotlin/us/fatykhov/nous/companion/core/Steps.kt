package us.fatykhov.nous.companion.core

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
    val summary: String get() {
        val failed = items.count { it.state == "failed" }
        return "${items.size} ${if (items.size == 1) "step" else "steps"}, ${time(seconds)}." + if (failed > 0) " $failed did not work." else ""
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
data class Step(val kind: String, val label: String, val detail: String?, val state: String, val seconds: Double, val count: Int) {
    internal constructor(o: JsonObject) : this(
        o["kind"]?.stringOrNull.orEmpty(), requireNotNull(o["label"]?.stringOrNull), o["detail"]?.stringOrNull,
        o["state"]?.stringOrNull.orEmpty(), o.seconds(), (o["count"] as? JsonPrimitive)?.intOrNull ?: 1,
    )

    val running: Boolean get() = state == "running"
    val words: String get() = when (state) { "failed" -> "$label. It did not work."; "stopped" -> "$label. Stopped."; else -> label }
}

private fun JsonObject.seconds(): Double = requireNotNull((get("seconds") as? JsonPrimitive)?.doubleOrNull?.takeIf { it.isFinite() && it >= 0 })
