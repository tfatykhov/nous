package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull

/** F128: where a strip draws the usual range and the reading, as fractions of its width from the left. The web and the server read the same cases. */
data class RangeStrip(val from: Double, val to: Double, val dot: Double, val tone: Tone) {
    companion object {
        /** The strip of a row's `{value, low?, high?, tone?}`, or null when the numbers make none: a refresh writes rows that nobody checked. */
        fun of(band: JsonElement?): RangeStrip? {
            if (band !is JsonObject) return null
            fun number(key: String) = (band[key] as? JsonPrimitive)?.takeIf { !it.isString }?.doubleOrNull?.takeIf { it.isFinite() }
            val value = number("value") ?: return null
            val limits = listOf("low", "high").filter { it in band }.map { number(it) ?: return null }.ifEmpty { return null }
            val low = number("low"); val high = number("high")
            if (low != null && high != null && low > high) return null
            val least = minOf(value, limits.min())
            val spread = maxOf(value, limits.max()) - least
            if (!spread.isFinite()) return null
            // Room of 0.15 of the spread at each side.
            fun x(v: Double) = if (spread == 0.0) 0.5 else ((v - least) / spread + 0.15) / 1.3
            return RangeStrip(low?.let(::x) ?: 0.0, high?.let(::x) ?: 1.0, x(value), Chart.normalizeTone(band["tone"]))
        }
    }
}
