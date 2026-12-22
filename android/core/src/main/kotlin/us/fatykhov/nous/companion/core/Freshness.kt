package us.fatykhov.nous.companion.core

/** The micro-app AppHeader stamp (spec §3.2 R10): [stale] as in `freshness.ts`, the label in the app's own [Words]. */
data class Freshness(val label: String, val stale: Boolean)

object FreshnessFormatter {
    const val DEFAULT_STALE_AFTER_S = 3600.0
    private const val DAY_MS = 86_400_000L

    /**
     * "Updated Dec 22 14:02 UTC", and once stale also the age: "Updated Dec 20 18:30 UTC, 2 days ago".
     * [composedAtIso] may end in `Z` or in `+00:00` (what production `compose.py` emits).
     */
    fun format(composedAtIso: String, nowMs: Long, staleAfterS: Double = DEFAULT_STALE_AFTER_S): Freshness {
        val updated = Words.updated(composedAtIso)
        val composedMs = ActivityRules.parseIsoMs(composedAtIso) ?: return Freshness(updated, stale = true)
        val ageS = maxOf(0.0, (nowMs - composedMs) / 1000.0)
        val threshold = if (staleAfterS > 0) staleAfterS else DEFAULT_STALE_AFTER_S
        val stale = ageS >= threshold
        // From one UTC date to the other, as a reader counts from the date shown, not in spans of 24 hours.
        val days = Math.floorDiv(nowMs, DAY_MS) - Math.floorDiv(composedMs, DAY_MS)
        val (n, unit) = when {
            ageS < 3600 -> maxOf(1L, (ageS / 60).toLong()) to "minute"
            ageS < 86400 -> (ageS / 3600).toLong() to "hour"
            days < 14 -> days to "day"
            else -> days / 7 to "week"
        }
        return Freshness(if (stale) "$updated, $n $unit${if (n == 1L) "" else "s"} ago" else updated, stale)
    }
}
