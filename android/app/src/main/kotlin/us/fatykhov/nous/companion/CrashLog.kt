package us.fatykhov.nous.companion

import android.content.Context
import java.io.File
import java.time.Instant
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Locale

/** The last crash, if there was one. "Connection details" shows it and offers to send it; nothing sends it by itself. */
fun lastCrash(context: Context) = File(context.filesDir, "last-crash.txt")

// In UTC and it says so, unlike the times on the screen: somebody else reads the record, perhaps in another zone.
private val AT = DateTimeFormatter.ofPattern("MMM d HH:mm 'UTC'", Locale.US).withZone(ZoneOffset.UTC)

/** Writes what stops the app into [file], in place of the crash before it. Android then goes on as without this. */
fun recordCrashes(file: File, header: String) {
    val next = Thread.getDefaultUncaughtExceptionHandler()
    Thread.setDefaultUncaughtExceptionHandler { t, e ->
        runCatching { file.writeText("$header ${AT.format(Instant.now())}\n${e.stackTraceToString().take(20_000)}") }
        next?.uncaughtException(t, e)
    }
}
