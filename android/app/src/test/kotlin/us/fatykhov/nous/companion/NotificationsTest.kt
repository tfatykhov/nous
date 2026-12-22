package us.fatykhov.nous.companion

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.os.SystemClock
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.Tombstones
import us.fatykhov.nous.companion.push.announces

/** Spec §10.4: post/cancel by tag, channel mapping, tombstones, reconcile. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
class NotificationsTest {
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
        Notifications.post(ctx, "approval", "t", "b", priority = 2, expiresAt = null)
        Notifications.post(ctx, "update", "t", "b", priority = 1, expiresAt = null)
        fun goesOnTap(id: String) = (shadowOf(nm).getNotification(id, PushManager.NOTIF_ID).flags and Notification.FLAG_AUTO_CANCEL) != 0
        assertFalse(goesOnTap("approval"))
        assertTrue(goesOnTap("update"))
    }

    @Test fun cancelByTagAndReconcile() {
        nm.notify("s1", PushManager.NOTIF_ID, n); nm.notify("s2", PushManager.NOTIF_ID, n)
        assertEquals(2, shadowOf(nm).size())
        Notifications.cancel(ctx, "s1")
        assertEquals(1, shadowOf(nm).size())
        Notifications.reconcile(ctx, liveIds = emptySet(), postedBefore = 0)
        assertEquals("posted after the reload began", 1, shadowOf(nm).size())
        Notifications.reconcile(ctx, liveIds = emptySet())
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
        Tombstones.add(ctx, "a")
        assertTrue(Tombstones.contains(ctx, "a"))
        assertFalse(Tombstones.contains(ctx, "b"))
        for (i in 0 until 600) Tombstones.add(ctx, "x$i")
        assertTrue(ctx.getSharedPreferences("tombstones", Context.MODE_PRIVATE).all.size <= 500)
    }
}
