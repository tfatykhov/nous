package us.fatykhov.nous.companion

import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import androidx.work.Configuration
import androidx.work.WorkManager
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.push.TokenState
import java.io.File

/** Every return to the app registers the phone again, so the answer to the notification permission dialog reaches Nous. */
@RunWith(RobolectricTestRunner::class)
@Config(application = NousApp::class, sdk = [34])
class ResumeRegistersTest {
    @Test fun a_return_to_the_app_registers_again() {
        val app = ApplicationProvider.getApplicationContext<NousApp>()
        if (!WorkManager.isInitialized()) WorkManager.initialize(app, Configuration.Builder().build())
        val work = WorkManager.getInstance(app)
        fun ids() = work.getWorkInfosForUniqueWork("push-token").get().map { it.id }
        app.graph.settings.baseUrl = "https://127.0.0.1:9"
        app.graph.settings.firebaseOptions = mapOf("project_id" to "p", "application_id" to "1:2:android:3", "api_key" to "A" + "b".repeat(38), "sender_id" to "123")
        try {
            val old = File(app.cacheDir, "chat-files/seen-ab-1").apply { parentFile!!.mkdirs(); writeText("x"); setLastModified(System.currentTimeMillis() - 8 * 86_400_000L) }
            val activity = Robolectric.buildActivity(MainActivity::class.java).create().start()
            val before = ids()
            activity.resume()
            val after = ids()
            assertTrue(after.isNotEmpty())
            assertNotEquals(before, after)
            app.graph.lifecycle.onStart(ProcessLifecycleOwner.get())   // the process may have been in front since an earlier test
            val end = System.currentTimeMillis() + 5_000
            while (old.exists() && System.currentTimeMillis() < end) Thread.sleep(20)
            assertFalse("what Nous saw eight days ago has gone", old.exists())
        } finally {
            app.graph.engine.stop()
            // The worker runs on a thread of its own: cancel it first, then clear what it may have written.
            work.cancelUniqueWork("push-token").result.get()
            TokenState.lastError = null
            // The process outlives this test: a later one that puts it in front must not make this app connect.
            ProcessLifecycleOwner.get().lifecycle.removeObserver(app.graph.lifecycle)
        }
    }
}
