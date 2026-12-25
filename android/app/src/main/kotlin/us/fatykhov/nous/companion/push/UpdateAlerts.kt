package us.fatykhov.nous.companion.push

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import us.fatykhov.nous.companion.MainActivity
import us.fatykhov.nous.companion.R
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Update
import us.fatykhov.nous.companion.core.Updates
import us.fatykhov.nous.companion.data.AppGraph

/**
 * The notifications of the updates. The push names only the id and the kind; the words come from our own server. They stand
 * in one group, apart from the cards, and go when the update was read on any device, at the next contact with the server.
 */
object UpdateAlerts {
    private const val ID = 2
    private const val GROUP_ID = 3
    private const val GROUP = "updates"
    private const val NEUTRAL = "Nous has an update"

    /** Counts how often this device lost the right to them: what was asked for before that is not shown after it. */
    private var ended = 0

    /** Blocks the thread it is called on: Android lets the app work for a push only while this runs, and for some ten seconds. */
    fun received(graph: AppGraph, data: Map<String, String>) {
        val id = data["id"]?.toLongOrNull()?.takeIf { it > 0 } ?: return
        if (!graph.tokenSent()) return
        // The list and its count change by themselves then.
        val inFront = ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)
        if (inFront && graph.chat.visible && graph.chat.state == ChatState.LIVE) return
        if (Announced.already(data)) return
        val of = synchronized(this) { ended }
        runBlocking {
            val got = withTimeoutOrNull(8_000) { ask(graph, "/updates/$id") }
            // An answer without a code is a proxy's, which says nothing about it.
            if (got != null && got.body.contains("\"code\"")) {
                if (got.status == 401 || got.status == 403) { forget(graph.appContext); return@runBlocking }
                if (got.status == 404) return@runBlocking
            }
            val update = got?.takeIf { it.ok }?.let { try { Updates.report(it.body).update } catch (_: Exception) { null } }
            if (update?.unread == false || !graph.tokenSent()) return@runBlocking
            val others = ids(graph.appContext) - id
            synchronized(this@UpdateAlerts) { if (of == ended) post(graph.appContext, id, update?.kind ?: data["kind"], update) }
            if (others.isEmpty() || update == null) return@runBlocking
            val read = withTimeoutOrNull(1_000) { ask(graph, "/updates?limit=30") }?.takeIf { it.ok }?.let { try { Updates.page(it.body) } catch (_: Exception) { null } }.orEmpty()
            read(graph.appContext) { one -> read.any { it.id == one && !it.unread } }
        }
    }

    internal suspend fun ask(graph: AppGraph, path: String) = try { graph.http.get(path) } catch (_: Exception) { currentCoroutineContext().ensureActive(); null }

    /** Without [update] nothing is known but that there is one. */
    internal fun post(ctx: Context, id: Long, kind: String?, update: Update?) {
        val channel = if (kind == "report") PushManager.CHANNEL_REPORTS else PushManager.CHANNEL_RESULTS
        // On the locked screen Android shows the neutral line, if the owner has it hide what is private.
        fun builder() = Notification.Builder(ctx, channel).setSmallIcon(R.drawable.ic_notification).setVisibility(Notification.VISIBILITY_PRIVATE)
            .setPublicVersion(Notification.Builder(ctx, channel).setSmallIcon(R.drawable.ic_notification).setContentTitle(NEUTRAL).build())
            .setAutoCancel(true).setOnlyAlertOnce(true).setGroup(GROUP).setGroupAlertBehavior(Notification.GROUP_ALERT_CHILDREN)
        val one = builder().setContentTitle(update?.title ?: NEUTRAL).setContentIntent(open(ctx, "nouscompanion://u/$id"))
        if (update != null) {
            one.setContentText(update.preview).setStyle(Notification.BigTextStyle().bigText(update.preview))
            one.setSubText(when (kind) { "warning" -> "Warning"; "result" -> "Result"; else -> "Report" })
            ActivityRules.parseIsoMs(update.createdAt)?.let { one.setWhen(it).setShowWhen(true) }
        }
        val nm = manager(ctx)
        nm.notify("$id", ID, one.build())
        nm.notify(GROUP_ID, builder().setContentTitle("Updates").setGroupSummary(true).setContentIntent(open(ctx, "nouscompanion://u")).build())
    }

    /** Whether any update stands among the notifications. */
    fun shown(ctx: Context) = ids(ctx).isNotEmpty()

    /** Takes away those that [isRead] knows as read, and the head of the group with the last one. */
    fun read(ctx: Context, isRead: (Long) -> Boolean) {
        val shown = ids(ctx); val read = shown.filter(isRead)
        val nm = manager(ctx)
        read.forEach { nm.cancel("$it", ID) }
        if (read.isNotEmpty() && read.size == shown.size) nm.cancel(GROUP_ID)
    }

    /** The pairing has ended, or this device may not chat. */
    @Synchronized fun forget(ctx: Context) { ended++; read(ctx) { true } }

    private fun ids(ctx: Context) = manager(ctx).activeNotifications.filter { it.id == ID }.mapNotNull { it.tag?.toLongOrNull() }

    private fun manager(ctx: Context) = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

    internal fun open(ctx: Context, address: String) = PendingIntent.getActivity(
        ctx, address.hashCode(),
        Intent(ctx, MainActivity::class.java).setData(Uri.parse(address)).setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    )
}
