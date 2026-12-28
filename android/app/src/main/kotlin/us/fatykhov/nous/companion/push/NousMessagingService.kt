package us.fatykhov.nous.companion.push

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.SystemClock
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ProcessLifecycleOwner
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import us.fatykhov.nous.companion.MainActivity
import us.fatykhov.nous.companion.NousApp
import us.fatykhov.nous.companion.R
import us.fatykhov.nous.companion.data.Home

/**
 * Spec §6.6. Data-only messages: `surface` (post, unless tombstoned, or the
 * app is in front and the priority is below 2), `dismiss` (cancel by tag +
 * tombstone), `test`. Beside them `update` and `reply`, whose words the app fetches itself.
 * The SSE `deleteSurface` event NEVER cancels a notification. A dismiss, the
 * reconcile, its timeout or a Disconnect does; below priority 2 a tap does too.
 */
class NousMessagingService : FirebaseMessagingService() {
    override fun onNewToken(token: String) { for (one in (application as NousApp).people.connected) one.push.registerIfPossible() }

    override fun onMessageReceived(message: RemoteMessage) {
        val d = message.data
        // Each installation is one person's. An alert for one that is not here any more is for nobody.
        val graph = (application as NousApp).people.addressed(d["installation"]) ?: return
        val home = graph.home
        if (d["type"] == "update") { UpdateAlerts.received(graph, d); return }   // it has no version
        if (d["type"] == "reply") { ReplyAlerts.received(graph, d); return }   // nor has this
        if (d["v"] != "1") return
        when (d["type"]) {
            "surface" -> {
                val id = d["surface_id"] ?: return
                if (Tombstones.contains(home, id)) return
                val priority = d["priority"]?.toIntOrNull() ?: 0
                if (!announces(priority, graph.seen && ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED))) return
                if (Announced.already(d)) return
                // Behind the screen lock an alert says no more than that there is something.
                if (graph.settings.askLock) Notifications.post(home, id, if (priority >= 2) "Nous needs you" else "Nous has a card", "", priority, d["expires_at"])
                else Notifications.post(home, id, d["title"] ?: "Nous", d["body"] ?: "", priority, d["expires_at"], graph.alertName)
            }
            "dismiss" -> {
                val id = d["surface_id"] ?: return
                Notifications.cancel(home, id)
                Tombstones.add(home, id)
            }
            "test" -> Notifications.post(home, "test", d["title"] ?: "Nous", d["body"] ?: "Test notification", 1, null, graph.alertName)
        }
        graph.push.registerIfPossible()
    }

    override fun onDeletedMessages() { for (one in (application as NousApp).people.connected) one.lifecycle.reconcile = true }
}

/** An approval (priority 2) always gets a notification: an app in front may have no connection, or have just been left. */
internal fun announces(priority: Int, inFront: Boolean) = priority >= 2 || !inFront

/**
 * Nous sends an alert once more after 10 seconds when it did not hear that the first one was taken. The same message within a
 * minute is that one: it neither sounds twice nor brings back what was swiped away. Other words for the same card are news.
 */
internal object Announced {
    private val at = HashMap<Map<String, String>, Long>()
    @Synchronized fun already(message: Map<String, String>): Boolean {
        val now = SystemClock.elapsedRealtime()
        at.values.removeAll { now - it > 60_000 }
        return at.putIfAbsent(message, now) != null
    }
}

object Notifications {
    /** [who]: the name of the person, where there are several. */
    fun post(home: Home, surfaceId: String, title: String, body: String, priority: Int, expiresAt: String?, who: String? = null) {
        val ctx = home.context
        val remaining = expiresAt?.let { runCatching { java.time.OffsetDateTime.parse(it).toInstant().toEpochMilli() - System.currentTimeMillis() }.getOrNull() }
        // A delayed push for a card that has already expired: posting it would
        // show stale content with NO timeout, until a dismiss or hydration
        // happened to clear it (codex P2).
        if (remaining != null && remaining <= 0) return
        val intent = Intent(ctx, MainActivity::class.java).apply {
            // The data URI also makes each PendingIntent distinct.
            data = home.address("s/${Uri.encode(surfaceId)}")
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(ctx, home.tag(surfaceId).hashCode(), intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val n = Notification.Builder(ctx, PushManager.channelFor(priority))
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(title).setContentText(body).setSubText(who)
            .setStyle(Notification.BigTextStyle().bigText(body))
            // A tap leaves an approval's notification: opening the card does not answer it.
            .setContentIntent(pi).setAutoCancel(priority < 2)
            .apply { remaining?.let { setTimeoutAfter(it) } }
            .build()
        (ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).notify(home.tag(surfaceId), PushManager.NOTIF_ID, n)
    }
    fun cancel(home: Home, surfaceId: String) {
        (home.context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(home.tag(surfaceId), PushManager.NOTIF_ID)
    }
    /** Takes the name off those that are there. The words of a card's notification are the same for every card. */
    fun nameless(home: Home) {
        val nm = home.context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        for (sbn in nm.activeNotifications) if (home.tagged(sbn.tag) != null && sbn.id == PushManager.NOTIF_ID) {
            val one = Notification.Builder.recoverBuilder(home.context, sbn.notification).setSubText(null).setOnlyAlertOnce(true)
            // Android counts its time from the start again.
            val rest = sbn.notification.timeoutAfter - (System.currentTimeMillis() - sbn.postTime)
            if (sbn.notification.timeoutAfter > 0 && rest <= 0) { nm.cancel(sbn.tag, sbn.id); continue }
            if (sbn.notification.timeoutAfter > 0) one.setTimeoutAfter(rest)
            nm.notify(sbn.tag, sbn.id, one.build())
        }
    }
    /** Disconnect: nothing this phone shows for a person may outlive their registration. */
    fun cancelAll(home: Home) {
        val nm = home.context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        for (sbn in nm.activeNotifications) if (home.tagged(sbn.tag) != null) nm.cancel(sbn.tag, sbn.id)
    }
    /**
     * Spec §6.6 reconcile: cancel every active notification whose tag is not live
     * and that was posted before that reload began: a card pushed during the
     * reload can be missing from [liveIds].
     */
    fun reconcile(home: Home, liveIds: Set<String>, postedBefore: Long = Long.MAX_VALUE) {
        val nm = home.context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        for (sbn in nm.activeNotifications) {
            val tag = home.tagged(sbn.tag) ?: continue
            if (sbn.id == PushManager.NOTIF_ID && tag != "test" && tag !in liveIds && sbn.postTime < postedBefore) nm.cancel(sbn.tag, PushManager.NOTIF_ID)
        }
    }
}

/** 48 h / 500-id tombstone set so a late `surface` message never resurrects a dismissed card. */
object Tombstones {
    private const val TTL = 48L * 3600 * 1000
    private const val MAX = 500
    fun add(home: Home, id: String) {
        val p = home.preferences(Home.TOMBSTONES)
        val now = System.currentTimeMillis()
        val e = p.edit().putLong(id, now)
        val all = p.all.entries.filter { (it.value as? Long ?: 0L) > now - TTL }.sortedBy { it.value as Long }
        if (all.size >= MAX) all.take(all.size - MAX + 1).forEach { e.remove(it.key) }
        p.all.keys.filter { (p.getLong(it, 0L)) <= now - TTL }.forEach { e.remove(it) }
        e.apply()
    }
    fun contains(home: Home, id: String): Boolean {
        val t = home.preferences(Home.TOMBSTONES).getLong(id, 0L)
        return t > System.currentTimeMillis() - TTL
    }
}
