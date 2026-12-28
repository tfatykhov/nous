package us.fatykhov.nous.companion.push

import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull
import us.fatykhov.nous.companion.R
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.replyIn
import us.fatykhov.nous.companion.core.replyPath
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.ui.plain

/**
 * The one notification of the chat: Nous has answered what was asked in this app, and the app is not in front. The push names
 * only the reply and how it ended; the words come from our own server. A newer reply takes its place, opening the chat takes it away.
 */
object ReplyAlerts {
    private const val ID = 4
    private const val TAG = "reply"
    /** As long as the server's push lives. */
    private const val PUSH_LIVES = 3600_000L

    /** Counts for each person how often it was taken away: what was asked for before that is not shown after it. */
    private val ended = HashMap<String, Int>()

    /** Blocks the thread it is called on, like [UpdateAlerts.received]. */
    fun received(graph: AppGraph, data: Map<String, String>) {
        val id = data["id"]?.toLongOrNull()?.takeIf { it > 0 } ?: return
        if (!graph.tokenSent() || Announced.already(data) || id <= last(graph.home) || seen(graph, id)) return
        val of = synchronized(this) { ended[graph.home.id] }
        val got = runBlocking { withTimeoutOrNull(8_000) { UpdateAlerts.ask(graph, replyPath(id)) } }
        // An answer without a code is a proxy's, which says nothing about it.
        if (got != null && got.status in listOf(401, 403, 404) && got.body.contains("\"code\"")) {
            if (got.status != 404) forget(graph.home)
            return
        }
        val reply = if (got?.ok != true) null else try { replyIn(got.body, id) ?: return } catch (_: Exception) { null }
        if (reply?.status == "stopped" || !graph.tokenSent() || seen(graph, id)) return
        // Behind the screen lock nothing of the answer.
        val (title, text) = words(data["status"], reply.takeIf { !graph.settings.askLock })
        synchronized(this) { if (of == ended[graph.home.id]) post(graph.home, id, title, text, graph.alertName) }
    }

    /** Without [reply] nothing is known but how it ended. */
    internal fun words(status: String?, reply: ChatMessage?): Pair<String, String?> {
        if (status == "failed") return "Nous could not finish the answer" to null
        val line = reply?.parts.orEmpty().filterIsInstance<ChatPart.Text>().flatMap { it.blocks }
            .firstNotNullOfOrNull { block -> block.plain().lineSequence().firstOrNull(String::isNotBlank)?.trim() }
        if (line != null) return "Nous answered" to line
        return when (reply?.parts?.firstOrNull { it is ChatPart.File || it is ChatPart.Chart }) {
            is ChatPart.File -> "Nous sent a file"
            is ChatPart.Chart -> "Nous sent a chart"
            else -> "Nous answered"
        } to null
    }

    private fun post(home: Home, id: Long, title: String, text: String?, who: String?) {
        val ctx = home.context
        if (id <= last(home)) return   // pushes can overtake each other
        // On the locked screen Android shows the title alone, if the owner has it hide what is private.
        fun builder() = Notification.Builder(ctx, PushManager.CHANNEL_ANSWERS).setSmallIcon(R.drawable.ic_notification).setContentTitle(title).setSubText(who)
        val one = builder().setVisibility(Notification.VISIBILITY_PRIVATE).setPublicVersion(builder().build())
            .setAutoCancel(true).setContentIntent(UpdateAlerts.open(home, "c/$id"))
        if (text != null) one.setContentText(text).setStyle(Notification.BigTextStyle().bigText(text))
        note(home, id)
        manager(ctx).notify(home.tag(TAG).takeIf { home.id.isNotEmpty() }, ID, one.build())
    }

    /** The newest reply that an alert was shown for, or that came while the app was in front. A second try of its push says nothing, also when Android has ended the app in between. */
    private fun last(home: Home): Long = home.preferences(Home.REPLIES).run {
        if (System.currentTimeMillis() - getLong("at", 0) in 0..PUSH_LIVES) getLong("id", 0) else 0
    }
    @Synchronized private fun note(home: Home, id: Long) {
        if (id > last(home)) home.preferences(Home.REPLIES).edit().putLong("id", id).putLong("at", System.currentTimeMillis()).apply()
    }
    private fun seen(graph: AppGraph, id: Long) = (graph.seen && inFront()).also { if (it) note(graph.home, id) }

    /** The chat was opened, a new one has begun, the pairing has ended, or this device may not chat. */
    @Synchronized fun forget(home: Home) { ended.merge(home.id, 1, Int::plus); manager(home.context).cancel(home.tag(TAG).takeIf { home.id.isNotEmpty() }, ID) }

    /** RESUMED, not STARTED: Android can take seconds to stop an app that was left, and what is not said then is not said at all. */
    private fun inFront() = ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)

    private fun manager(ctx: Context) = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
}
