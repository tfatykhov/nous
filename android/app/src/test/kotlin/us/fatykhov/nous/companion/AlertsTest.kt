package us.fatykhov.nous.companion

import android.app.NotificationManager
import android.os.SystemClock
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.messaging.RemoteMessage
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.NousMessagingService
import us.fatykhov.nous.companion.push.PushManager

/** Which alerts reach the owner, and how often. A cancelled notification stands for one that was swiped away. */
@RunWith(RobolectricTestRunner::class)
@Config(application = NousApp::class, sdk = [34])
class AlertsTest {
    private val app = ApplicationProvider.getApplicationContext<NousApp>()
    private val nm = app.getSystemService(NotificationManager::class.java)

    private fun push(id: String, title: String, type: String = "surface") = Robolectric.buildService(NousMessagingService::class.java).get()
        .onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("v" to "1", "type" to type, "surface_id" to id, "title" to title, "priority" to "2")).build())
    private fun shown() = nm.activeNotifications.map { it.tag }
    private fun later(ms: Long) = SystemClock.setCurrentTimeMillis(SystemClock.uptimeMillis() + ms)

    @Before fun configure() { app.graph.settings.baseUrl = "https://nous.invalid" }

    @Test fun a_priority_above_two_is_an_approval_too() {
        assertEquals(PushManager.CHANNEL_APPROVALS, PushManager.channelFor(3))
    }

    @Test fun the_same_alert_sent_again_seconds_later_does_not_come_back() {
        push("again", "May I?")
        assertEquals(listOf("again"), shown())
        Notifications.cancel(app, "again")
        later(10_000)
        push("again", "May I?")
        assertEquals(emptyList<String>(), shown())
    }

    @Test fun another_question_under_the_same_card_alerts() {
        push("changed", "May I?")
        Notifications.cancel(app, "changed")
        push("changed", "And now?")
        assertEquals(listOf("changed"), shown())
    }

    @Test fun the_same_alert_alerts_anew_after_a_minute() {
        push("late", "May I?")
        Notifications.cancel(app, "late")
        later(61_000)
        push("late", "May I?")
        assertEquals(listOf("late"), shown())
    }

    @Test fun every_test_notification_alerts() {
        push("", "Nous", type = "test")
        Notifications.cancel(app, "test")
        push("", "Nous", type = "test")
        assertEquals(listOf("test"), shown())
    }
}
