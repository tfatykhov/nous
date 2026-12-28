package us.fatykhov.nous.companion

import android.app.NotificationManager
import android.os.SystemClock
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.messaging.RemoteMessage
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.data.Settings
import us.fatykhov.nous.companion.push.NoAlerts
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

    private val options = mapOf("project_id" to "p", "application_id" to "1:2:android:3", "api_key" to "A" + "b".repeat(38), "sender_id" to "123")
    private val notPaired = """{"error":{"code":"OWNER_PROOF_REQUIRED","message":"m"}}"""
    private val push get() = app.graph.push

    @After fun forget() { app.graph.settings.clear(); push.tokens.lastError = null; push.tokens.registeredAt = null }

    @Test fun without_firebase_options_nothing_is_sent() {
        assertEquals(NoAlerts.NOT_SENT, push.noAlerts(rings = true))
        assertEquals("Android first", NoAlerts.BLOCKED, push.noAlerts(rings = false))
    }

    @Test fun a_refused_registration_is_told_with_its_cause_until_one_succeeds() {
        app.graph.settings.firebaseOptions = options
        assertNull("not known yet", push.noAlerts(rings = true))
        push.answered(403, notPaired)
        assertEquals(NoAlerts.NOT_PAIRED, push.noAlerts(rings = true))
        push.answered(404, "Not Found")
        push.answered(503, "")
        assertEquals("neither settles anything", NoAlerts.NOT_PAIRED, push.noAlerts(rings = true))
        push.answered(409, "")
        assertEquals(NoAlerts.NOT_SENT, push.noAlerts(rings = true))
        push.answered(200, "{}")
        assertNull(push.noAlerts(rings = true))
    }

    @Test fun a_try_that_is_repeated_leaves_the_registration_before_it() {
        app.graph.settings.firebaseOptions = options
        push.answered(200, "{}")
        push.answered(502, "")
        push.noToken()
        assertNull(push.noAlerts(rings = true))
    }

    @Test fun without_a_token_from_google_a_new_phone_gets_nothing() {
        app.graph.settings.firebaseOptions = options
        push.noToken()
        assertEquals(NoAlerts.NOT_SENT, push.noAlerts(rings = true))
    }

    @Test fun a_refusal_is_still_known_after_a_restart() {
        app.graph.settings.firebaseOptions = options
        push.answered(403, notPaired)
        assertEquals(NoAlerts.NOT_PAIRED, PushManager(Home(app), Settings(app), app.graph.http).noAlerts(rings = true))
    }

    @Test fun a_priority_above_two_is_an_approval_too() {
        assertEquals(PushManager.CHANNEL_APPROVALS, PushManager.channelFor(3))
    }

    @Test fun the_same_alert_sent_again_seconds_later_does_not_come_back() {
        push("again", "May I?")
        assertEquals(listOf("again"), shown())
        Notifications.cancel(Home(app), "again")
        later(10_000)
        push("again", "May I?")
        assertEquals(emptyList<String>(), shown())
    }

    @Test fun another_question_under_the_same_card_alerts() {
        push("changed", "May I?")
        Notifications.cancel(Home(app), "changed")
        push("changed", "And now?")
        assertEquals(listOf("changed"), shown())
    }

    @Test fun the_same_alert_alerts_anew_after_a_minute() {
        push("late", "May I?")
        Notifications.cancel(Home(app), "late")
        later(61_000)
        push("late", "May I?")
        assertEquals(listOf("late"), shown())
    }

    @Test fun every_test_notification_alerts() {
        push("", "Nous", type = "test")
        Notifications.cancel(Home(app), "test")
        push("", "Nous", type = "test")
        assertEquals(listOf("test"), shown())
    }
}
