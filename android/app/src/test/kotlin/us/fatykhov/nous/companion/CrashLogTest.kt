package us.fatykhov.nous.companion

import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class CrashLogTest {
    @Test fun crashIsWrittenAndStillReachesAndroid() {
        val old = Thread.getDefaultUncaughtExceptionHandler()
        var passedOn: Throwable? = null
        Thread.setDefaultUncaughtExceptionHandler { _, e -> passedOn = e }
        val file = File.createTempFile("crash", ".txt").apply { deleteOnExit() }
        recordCrashes(file, "test")
        val boom = IllegalStateException("boom")
        Thread { throw boom }.apply { start(); join() }
        Thread.setDefaultUncaughtExceptionHandler(old)
        assertSame(boom, passedOn); assertTrue("boom" in file.readText())
    }
}
