package us.fatykhov.nous.companion

import android.content.Context
import us.fatykhov.nous.companion.core.Words
import java.io.File

/** The last crash, if there was one. "Connection details" shows it and offers to send it; nothing sends it by itself. */
fun lastCrash(context: Context) = File(context.filesDir, "last-crash.txt")

/** Writes what stops the app into [file], in place of the crash before it. Android then goes on as without this. */
fun recordCrashes(file: File, header: String) {
    val next = Thread.getDefaultUncaughtExceptionHandler()
    Thread.setDefaultUncaughtExceptionHandler { t, e ->
        runCatching { file.writeText("$header ${Words.time(System.currentTimeMillis())}\n${e.stackTraceToString().take(20_000)}") }
        next?.uncaughtException(t, e)
    }
}
