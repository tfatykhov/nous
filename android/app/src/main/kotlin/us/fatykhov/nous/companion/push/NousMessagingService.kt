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

/**
 * Spec §6.6. Data-only messages: `surface` (post, unless tombstoned, or the
 * app is in front and the priority is below 2), `dismiss` (cancel by tag +
 * tombstone), `test`. Beside them `update` and `reply`, whose words the app fetches itself.
 * The SSE `deleteSurface` event NEVER cancels a notification. A dismiss, the
 * reconcile, its timeout or a Disconnect does; below priority 2 a tap does too.
 */
class NousMessagingService : FirebaseMessagingService() {
    override fun onNewToken(token: String) { (application as NousApp).graph.push.registerIfPossible() }

    override fun onMessageReceived(message: RemoteMessage) {
        val d = message.data
        val graph = (application as NousApp).graph
        if (d["type"] == "update") { UpdateAlerts.received(graph, d); return }   // it has no version
        if (d["type"] == "reply") { ReplyAlerts.received(graph, d); return }   // nor has this
        if (d["v"] != "1") return
        // A disconnected phone still has an initialised FirebaseApp until the
        // process dies; a push that races the deregistration must not post.
        if (!graph.settings.configured) return
        when (d["type"]) {
            "surface" -> {
                val id = d["surface_id"] ?: return
                if (Tombstones.contains(this, id)) return
                val priority = d["priority"]?.toIntOrNull() ?: 0
                if (!announces(priority, ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED))) return
                if (Announced.already(d)) return
                Notifications.post(this, id, d["title"] ?: "Nous", d["body"] ?: "", priority, d["expires_at"])
            }
            "dismiss" -> {
                val id = d["surface_id"] ?: return
                Notifications.cancel(this, id)
                Tombstones.add(this, id)
            }
            "test" -> Notifications.post(this, "test", d["title"] ?: "Nous", d["body"] ?: "Test notification", 1, null)
        }
        graph.push.registerIfPossible()
    }

    override fun onDeletedMessages() { ReconcileFlag.pending = true }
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
    fun post(ctx: Context, surfaceId: String, title: String, body: String, priority: Int, expiresAt: String?) {
        val remaining = expiresAt?.let { runCatching { java.time.OffsetDateTime.parse(it).toInstant().toEpochMilli() - System.currentTimeMillis() }.getOrNull() }
        // A delayed push for a card that has already expired: posting it would
        // show stale content with NO timeout, until a dismiss or hydration
        // happened to clear it (codex P2).
        if (remaining != null && remaining <= 0) return
        val intent = Intent(ctx, MainActivity::class.java).apply {
            // The data URI only makes each PendingIntent distinct; there is no exported scheme.
            data = Uri.parse("nouscompanion://s/${Uri.encode(surfaceId)}")
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(ctx, surfaceId.hashCode(), intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val n = Notification.Builder(ctx, PushManager.channelFor(priority))
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(title).setContentText(body)
            .setStyle(Notification.BigTextStyle().bigText(body))
            // A tap leaves an approval's notification: opening the card does not answer it.
            .setContentIntent(pi).setAutoCancel(priority < 2)
            .apply { remaining?.let { setTimeoutAfter(it) } }
            .build()
        (ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).notify(surfaceId, PushManager.NOTIF_ID, n)
    }
    fun cancel(ctx: Context, surfaceId: String) {
        (ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(surfaceId, PushManager.NOTIF_ID)
    }
    /** Disconnect: nothing this phone shows may outlive its registration. */
    fun cancelAll(ctx: Context) {
        (ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancelAll()
    }
    /**
     * Spec §6.6 reconcile: cancel every active notification whose tag is not live
     * and that was posted before that reload began: a card pushed during the
     * reload can be missing from [liveIds].
     */
    fun reconcile(ctx: Context, liveIds: Set<String>, postedBefore: Long = Long.MAX_VALUE) {
        val nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        for (sbn in nm.activeNotifications) {
            val tag = sbn.tag ?: continue
            if (sbn.id == PushManager.NOTIF_ID && tag != "test" && tag !in liveIds && sbn.postTime < postedBefore) nm.cancel(tag, PushManager.NOTIF_ID)
        }
    }
}

/** 48 h / 500-id tombstone set so a late `surface` message never resurrects a dismissed card. */
object Tombstones {
    private const val FILE = "tombstones"
    private const val TTL = 48L * 3600 * 1000
    private const val MAX = 500
    fun add(ctx: Context, id: String) {
        val p = ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val e = p.edit().putLong(id, now)
        val all = p.all.entries.filter { (it.value as? Long ?: 0L) > now - TTL }.sortedBy { it.value as Long }
        if (all.size >= MAX) all.take(all.size - MAX + 1).forEach { e.remove(it.key) }
        p.all.keys.filter { (p.getLong(it, 0L)) <= now - TTL }.forEach { e.remove(it) }
        e.apply()
    }
    fun contains(ctx: Context, id: String): Boolean {
        val t = ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE).getLong(id, 0L)
        return t > System.currentTimeMillis() - TTL
    }
}

object ReconcileFlag { @Volatile var pending = false }
