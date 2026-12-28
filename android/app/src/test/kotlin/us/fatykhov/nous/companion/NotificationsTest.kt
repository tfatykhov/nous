package us.fatykhov.nous.companion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.os.SystemClock
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.Tombstones
import us.fatykhov.nous.companion.push.announces
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route

/** Spec §10.4: post/cancel by tag, channel mapping, tombstones, reconcile. And what the list says when approvals would not alert. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class NotificationsTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    private val n = Notification.Builder(ctx, PushManager.CHANNEL_UPDATES).setContentTitle("t").build()

    @Test fun channelMapping() {
        assertEquals(PushManager.CHANNEL_APPROVALS, PushManager.channelFor(2))
        assertEquals(PushManager.CHANNEL_UPDATES, PushManager.channelFor(1))
        assertEquals(PushManager.CHANNEL_GENERAL, PushManager.channelFor(0))
    }

    @Test fun onlyAnApprovalIsAnnouncedWithTheAppInFront() {
        assertTrue(announces(2, inFront = true))
        assertFalse(announces(1, inFront = true))
        assertTrue(announces(1, inFront = false))
    }

    @Test fun aTapLeavesAnApprovalsNotification() {
        Notifications.post(Home(ctx), "approval", "t", "b", priority = 2, expiresAt = null)
        Notifications.post(Home(ctx), "update", "t", "b", priority = 1, expiresAt = null)
        fun goesOnTap(id: String) = (shadowOf(nm).getNotification(id, PushManager.NOTIF_ID).flags and Notification.FLAG_AUTO_CANCEL) != 0
        assertFalse(goesOnTap("approval"))
        assertTrue(goesOnTap("update"))
    }

    @Test fun cancelByTagAndReconcile() {
        nm.notify("s1", PushManager.NOTIF_ID, n); nm.notify("s2", PushManager.NOTIF_ID, n)
        assertEquals(2, shadowOf(nm).size())
        Notifications.cancel(Home(ctx), "s1")
        assertEquals(1, shadowOf(nm).size())
        Notifications.reconcile(Home(ctx), liveIds = emptySet(), postedBefore = 0)
        assertEquals("posted after the reload began", 1, shadowOf(nm).size())
        Notifications.reconcile(Home(ctx), liveIds = emptySet())
        assertEquals(0, shadowOf(nm).size())
    }

    /** Robolectric stamps `postTime` with a clock of its own that starts near 0; `System.currentTimeMillis()` in app code is the PC's. */
    private fun notifyNow(tag: String) {
        SystemClock.setCurrentTimeMillis(System.currentTimeMillis())
        nm.notify(tag, PushManager.NOTIF_ID, n)
        Thread.sleep(20)   // the PC's clock can stand still for 16 ms
    }

    @Test fun aCardPushedDuringAReloadKeepsItsNotification() {
        val g = AppGraph(ctx)
        g.lifecycle.install()
        notifyNow("old")
        g.store.connection = Connection.RESYNCING
        notifyNow("new")
        g.store.connection = Connection.LIVE
        assertEquals(listOf("new"), nm.activeNotifications.map { it.tag })
    }

    @Test fun mutingUpdatesLeavesThePhoneOn() {
        nm.createNotificationChannel(NotificationChannel(PushManager.CHANNEL_UPDATES, "Updates", NotificationManager.IMPORTANCE_NONE))
        assertTrue(AppGraph(ctx).push.notificationsEnabled())
    }

    @Test fun tombstonesExpireAndCap() {
        Tombstones.add(Home(ctx), "a")
        assertTrue(Tombstones.contains(Home(ctx), "a"))
        assertFalse(Tombstones.contains(Home(ctx), "b"))
        for (i in 0 until 600) Tombstones.add(Home(ctx), "x$i")
        assertTrue(ctx.getSharedPreferences("tombstones", Context.MODE_PRIVATE).all.size <= 500)
    }

    /** The channel comes first: the list reads it once, when it is drawn. */
    private fun openList(approvals: Int, connection: Connection = Connection.LIVE, phone: (AppGraph) -> Unit = {}) {
        nm.createNotificationChannel(NotificationChannel(PushManager.CHANNEL_APPROVALS, "Approvals", approvals))
        val g = AppGraph(ctx)
        g.settings.baseUrl = "https://nous.invalid"
        g.settings.firebaseOptions = mapOf("project_id" to "p", "application_id" to "1:2:android:3", "api_key" to "A" + "b".repeat(38), "sender_id" to "123")
        g.store.connection = connection
        phone(g)
        rule.setContent { CompanionApp(g, Route.Inbox) { } }
        rule.onNodeWithContentDescription("Connection:", substring = true).assertExists()
    }
    private fun warning() = rule.onNodeWithText("won't alert you to approvals", substring = true)
    private fun wayToAndroid() = rule.onNodeWithText("Open notification settings")
    private fun promise() = rule.onNodeWithText("still arrive", substring = true)

    @Test fun approvalsThatAlertNeedNoWarning() {
        openList(NotificationManager.IMPORTANCE_HIGH)
        warning().assertDoesNotExist()
    }

    @Test fun theListWarnsWhenApprovalsAreSilent() {
        openList(NotificationManager.IMPORTANCE_LOW)
        warning().assertExists()
    }

    @Test fun theListWarnsWhenApprovalsAreOff() {
        openList(NotificationManager.IMPORTANCE_NONE)
        rule.onNodeWithText("This device won't alert you to approvals: notifications are off or silent.").assertExists()
        wayToAndroid().assertExists()
    }

    @Test fun theListWarnsWhenNousCannotSend() {
        openList(NotificationManager.IMPORTANCE_HIGH) { it.settings.firebaseOptions = null }
        rule.onNodeWithText("This device won't alert you to approvals: Nous cannot send notifications to it.").assertExists()
        wayToAndroid().assertDoesNotExist()   // nothing to change there
    }

    @Test fun theListWarnsWhenThePhoneIsNotPaired() {
        openList(NotificationManager.IMPORTANCE_HIGH) { it.push.answered(403, """{"error":{"code":"OWNER_PROOF_REQUIRED","message":"m"}}""") }
        rule.onNodeWithText("This device won't alert you to approvals: it is not paired.").assertExists()
        wayToAndroid().assertDoesNotExist()
    }

    @Test fun theListWarnsWhenNotificationsAreOff() {
        shadowOf(nm).setNotificationsEnabled(false)
        openList(NotificationManager.IMPORTANCE_HIGH)
        warning().assertExists()
    }

    @Test fun aLostConnectionPromisesNoAlertsWhenApprovalsAreOff() {
        openList(NotificationManager.IMPORTANCE_NONE, Connection.ERROR)
        rule.onNodeWithText("Can't reach Nous").assertExists()
        promise().assertDoesNotExist()
    }

    @Test fun aLostConnectionPromisesNoAlertsWhenNousCannotSend() {
        openList(NotificationManager.IMPORTANCE_HIGH, Connection.ERROR) { it.settings.firebaseOptions = null }
        rule.onNodeWithText("Can't reach Nous").assertExists()
        promise().assertDoesNotExist()
    }

    @Test fun aLostConnectionPromisesAlertsThatWillCome() {
        openList(NotificationManager.IMPORTANCE_HIGH, Connection.ERROR)
        promise().assertExists()
    }
}
