package us.fatykhov.nous.companion.core

import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/**
 * The one way the app writes a time: in the phone's own zone, without its name, and in English whatever language the phone uses.
 * The zone is read at every call and never kept: a phone travels, and the app's process lives on.
 */
object Words {
    /** "Dec 22 14:05" */
    fun time(ms: Long, zone: ZoneId = ZoneId.systemDefault()): String = format("MMM d HH:mm", ms, zone)

    /** "14:05", where the day is clear or stands in a line of its own. */
    fun clock(ms: Long, zone: ZoneId = ZoneId.systemDefault()): String = format("HH:mm", ms, zone)

    /** "Updated Dec 22 14:02", for a row of a list, however old. Everywhere else: [FreshnessFormatter.format], which adds the age. */
    fun updated(iso: String?, zone: ZoneId = ZoneId.systemDefault()): String =
        ActivityRules.parseIsoMs(iso)?.let { "Updated ${time(it, zone)}" } ?: "Updated at an unknown time"

    /** "Waiting since Dec 22 13:40"; null (no line) when the time is missing or cannot be read. */
    fun waitingSince(iso: String?): String? =
        ActivityRules.parseIsoMs(iso)?.let { "Waiting since ${time(it)}" }

    private fun format(pattern: String, ms: Long, zone: ZoneId) =
        DateTimeFormatter.ofPattern(pattern, Locale.US).withZone(zone).format(Instant.ofEpochMilli(ms))
}
