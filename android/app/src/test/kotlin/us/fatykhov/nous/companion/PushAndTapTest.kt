package us.fatykhov.nous.companion

import android.app.NotificationManager
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.messaging.RemoteMessage
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.push.NousMessagingService

/** The real app as a phone runs it: its messaging service gets the pushes, its activity the taps. */
@RunWith(RobolectricTestRunner::class)
@Config(application = NousApp::class, sdk = [34])
class PushAndTapTest {
    private val app = ApplicationProvider.getApplicationContext<NousApp>()
    private val nm = app.getSystemService(NotificationManager::class.java)
    private val process = ProcessLifecycleOwner.get().lifecycle as LifecycleRegistry

    private fun push(type: String, id: String, priority: Int = 0) = Robolectric.buildService(NousMessagingService::class.java).get()
        .onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("v" to "1", "type" to type, "surface_id" to id, "priority" to "$priority")).build())
    private fun shown() = nm.activeNotifications.map { it.tag }

    @Before fun configure() {
        process.removeObserver(app.graph.lifecycle)   // or this app would connect when a test puts the process in front
        app.graph.settings.baseUrl = "https://nous.invalid"
    }

    @Test fun an_approval_is_announced_with_the_app_in_front() {
        process.currentState = Lifecycle.State.STARTED
        try {
            push("surface", "approval", priority = 2)
            push("surface", "update", priority = 1)
            assertEquals(listOf("approval"), shown())
        } finally {
            process.currentState = Lifecycle.State.CREATED
        }
    }
}
