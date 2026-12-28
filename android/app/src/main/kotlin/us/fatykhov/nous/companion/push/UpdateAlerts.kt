package us.fatykhov.nous.companion.push

import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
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
import us.fatykhov.nous.companion.data.Home

/**
 * The notifications of the updates. The push names only the id and the kind; the words come from our own server. They stand
 * in one group, apart from the cards, and go when the update was read on any device, at the next contact with the server.
 */
object UpdateAlerts {
    private const val ID = 2
    private const val GROUP_ID = 3
    private const val GROUP = "updates"
    private const val NEUTRAL = "Nous has an update"

    /** Counts for each person how often this device lost the right to them: what was asked for before that is not shown after it. */
    private val ended = HashMap<String, Int>()

    /** Blocks the thread it is called on: Android lets the app work for a push only while this runs, and for some ten seconds. */
    fun received(graph: AppGraph, data: Map<String, String>) {
        val id = data["id"]?.toLongOrNull()?.takeIf { it > 0 } ?: return
        if (!graph.tokenSent()) return
        // The list and its count change by themselves then.
        val inFront = ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)
        if (inFront && graph.seen && graph.chat.visible && graph.chat.state == ChatState.LIVE) return
        if (Announced.already(data)) return
        val of = synchronized(this) { ended[graph.home.id] }
        runBlocking {
            val got = withTimeoutOrNull(8_000) { ask(graph, "/updates/$id") }
            // An answer without a code is a proxy's, which says nothing about it.
            if (got != null && got.body.contains("\"code\"")) {
                if (got.status == 401 || got.status == 403) { forget(graph.home); return@runBlocking }
                if (got.status == 404) return@runBlocking
            }
            val update = got?.takeIf { it.ok }?.let { try { Updates.report(it.body).update } catch (_: Exception) { null } }
            if (update?.unread == false || !graph.tokenSent()) return@runBlocking
            val others = ids(graph.home) - id
            synchronized(this@UpdateAlerts) { if (of == ended[graph.home.id]) post(graph.home, id, update?.kind ?: data["kind"], update.takeIf { !graph.settings.askLock }, graph.alertName) }
            if (others.isEmpty() || update == null) return@runBlocking
            val read = withTimeoutOrNull(1_000) { ask(graph, "/updates?limit=30") }?.takeIf { it.ok }?.let { try { Updates.page(it.body) } catch (_: Exception) { null } }.orEmpty()
            read(graph.home) { one -> read.any { it.id == one && !it.unread } }
        }
    }

    internal suspend fun ask(graph: AppGraph, path: String) = try { graph.http.get(path) } catch (_: Exception) { currentCoroutineContext().ensureActive(); null }

    /** Without [update] nothing is said but that there is one. */
    internal fun post(home: Home, id: Long, kind: String?, update: Update?, who: String? = null) {
        val ctx = home.context
        val channel = if (kind == "report") PushManager.CHANNEL_REPORTS else PushManager.CHANNEL_RESULTS
        // On the locked screen Android shows the neutral line, if the owner has it hide what is private.
        fun builder() = Notification.Builder(ctx, channel).setSmallIcon(R.drawable.ic_notification).setVisibility(Notification.VISIBILITY_PRIVATE)
            .setPublicVersion(Notification.Builder(ctx, channel).setSmallIcon(R.drawable.ic_notification).setContentTitle(NEUTRAL).build())
            .setAutoCancel(true).setOnlyAlertOnce(true).setGroup(home.tag(GROUP)).setGroupAlertBehavior(Notification.GROUP_ALERT_CHILDREN)
        val one = builder().setContentTitle(update?.title ?: NEUTRAL).setSubText(who).setContentIntent(open(home, "u/$id"))
        if (update != null) {
            one.setContentText(update.preview).setStyle(Notification.BigTextStyle().bigText(update.preview))
            one.setSubText(listOfNotNull(who, when (kind) { "warning" -> "Warning"; "result" -> "Result"; else -> "Report" }).joinToString(", "))
            ActivityRules.parseIsoMs(update.createdAt)?.let { one.setWhen(it).setShowWhen(true) }
        }
        val nm = manager(ctx)
        nm.notify(home.tag("$id"), ID, one.build())
        nm.notify(head(home), GROUP_ID, builder().setContentTitle("Updates").setSubText(who).setGroupSummary(true).setContentIntent(open(home, "u")).build())
    }

    /** Whether any update stands among the notifications. */
    fun shown(home: Home) = ids(home).isNotEmpty()

    /** The tag of the group's head: the first person's has none. */
    private fun head(home: Home) = if (home.id.isEmpty()) null else home.tag(GROUP)

    /** Takes away those that [isRead] knows as read, and the head of the group with the last one. */
    fun read(home: Home, isRead: (Long) -> Boolean) {
        val shown = ids(home); val read = shown.filter(isRead)
        val nm = manager(home.context)
        read.forEach { nm.cancel(home.tag("$it"), ID) }
        if (read.isNotEmpty() && read.size == shown.size) nm.cancel(head(home), GROUP_ID)
    }

    /** The pairing has ended, or this device may not chat. */
    @Synchronized fun forget(home: Home) { ended.merge(home.id, 1, Int::plus); read(home) { true } }

    private fun ids(home: Home) = manager(home.context).activeNotifications.filter { it.id == ID }.mapNotNull { home.tagged(it.tag)?.toLongOrNull() }

    private fun manager(ctx: Context) = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

    internal fun open(home: Home, path: String): PendingIntent = home.address(path).let { address -> PendingIntent.getActivity(
        home.context, address.hashCode(),
        Intent(home.context, MainActivity::class.java).setData(address).setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
    ) }
}
