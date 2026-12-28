package us.fatykhov.nous.companion

import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.time.LocalDateTime
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.time.temporal.ChronoUnit
import java.util.Locale
import java.util.TimeZone

class CrashLogTest {
    @Test fun crashIsWrittenAndStillReachesAndroid() {
        val old = Thread.getDefaultUncaughtExceptionHandler()
        var passedOn: Throwable? = null
        Thread.setDefaultUncaughtExceptionHandler { _, e -> passedOn = e }
        val file = File.createTempFile("crash", ".txt").apply { deleteOnExit() }
        recordCrashes({ file }, "test")
        val boom = IllegalStateException("boom")
        Thread { throw boom }.apply { start(); join() }
        Thread.setDefaultUncaughtExceptionHandler(old)
        assertSame(boom, passedOn); assertTrue("boom" in file.readText())
        assertTrue(file.readText(), Regex("""test \d{4}-\d\d-\d\d \d\d:\d\d UTC""").matches(file.readLines().first()))
    }

    @Test fun theRecordSaysItsTimeInUtcWhereverThePhoneIs() {
        val old = Thread.getDefaultUncaughtExceptionHandler(); val zone = TimeZone.getDefault()
        val file = File.createTempFile("crash", ".txt").apply { deleteOnExit() }
        val from = LocalDateTime.now(ZoneOffset.UTC)
        try {
            TimeZone.setDefault(TimeZone.getTimeZone("America/New_York"))
            Thread.setDefaultUncaughtExceptionHandler { _, _ -> }
            recordCrashes({ file }, "test")
            Thread { error("boom") }.apply { start(); join() }
        } finally { TimeZone.setDefault(zone); Thread.setDefaultUncaughtExceptionHandler(old) }
        val say = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm", Locale.US)
        val minutes = listOf(from, LocalDateTime.now(ZoneOffset.UTC)).map { "test ${say.format(it.truncatedTo(ChronoUnit.MINUTES))} UTC" }   // a minute may end in between
        val said = file.readLines().first()
        assertTrue(said, said in minutes)
    }
}
