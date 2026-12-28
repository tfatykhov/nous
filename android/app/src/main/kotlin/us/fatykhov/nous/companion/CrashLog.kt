package us.fatykhov.nous.companion

import us.fatykhov.nous.companion.data.Home
import java.io.File
import java.time.Instant

/** The last crash while this person was on the screen, if there was one. "Connection details" shows it and offers to send it; nothing sends it by itself. */
fun lastCrash(home: Home) = File(if (home.id.isEmpty()) home.context.filesDir else home.files, "last-crash.txt")

/** Writes what stops the app into the [file] of that moment, in place of the crash before it. Android then goes on as without this. In UTC: it is read beside the server's log. */
fun recordCrashes(file: () -> File, header: String) {
    val next = Thread.getDefaultUncaughtExceptionHandler()
    Thread.setDefaultUncaughtExceptionHandler { t, e ->
        runCatching { file().writeText("$header ${Instant.now().toString().take(16).replace('T', ' ')} UTC\n${e.stackTraceToString().take(20_000)}") }
        next?.uncaughtException(t, e)
    }
}
