package us.fatykhov.nous.companion.core

import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Locale

/** The one way the app writes a time: date and time of day in UTC, in English whatever language the phone uses. */
object Words {
    /** "Dec 22 14:05 UTC" */
    fun time(ms: Long): String =
        DateTimeFormatter.ofPattern("MMM d HH:mm 'UTC'", Locale.US).withZone(ZoneOffset.UTC).format(Instant.ofEpochMilli(ms))

    /** "Updated Dec 22 14:02 UTC", for a row of a list, however old. Everywhere else: [FreshnessFormatter.format], which adds the age. */
    fun updated(iso: String?): String =
        ActivityRules.parseIsoMs(iso)?.let { "Updated ${time(it)}" } ?: "Updated at an unknown time"

    /** "Waiting since Dec 22 13:40 UTC"; null (no line) when the time is missing or cannot be read. */
    fun waitingSince(iso: String?): String? =
        ActivityRules.parseIsoMs(iso)?.let { "Waiting since ${time(it)}" }
}
