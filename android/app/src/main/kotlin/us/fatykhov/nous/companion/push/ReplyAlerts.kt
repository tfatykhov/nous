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
import us.fatykhov.nous.companion.ui.plain

/**
 * The one notification of the chat: Nous has answered what was asked in this app, and the app is not in front. The push names
 * only the reply and how it ended; the words come from our own server. A newer reply takes its place, opening the chat takes it away.
 */
object ReplyAlerts {
    private const val ID = 4
    private const val FILE = "reply_alerts"
    /** As long as the server's push lives. */
    private const val PUSH_LIVES = 3600_000L

    /** Counts how often it was taken away: what was asked for before that is not shown after it. */
    private var ended = 0

    /** Blocks the thread it is called on, like [UpdateAlerts.received]. */
    fun received(graph: AppGraph, data: Map<String, String>) {
        val id = data["id"]?.toLongOrNull()?.takeIf { it > 0 } ?: return
        if (!graph.tokenSent() || Announced.already(data) || id <= last(graph.appContext) || seen(graph.appContext, id)) return
        val of = synchronized(this) { ended }
        val got = runBlocking { withTimeoutOrNull(8_000) { UpdateAlerts.ask(graph, replyPath(id)) } }
        // An answer without a code is a proxy's, which says nothing about it.
        if (got != null && got.status in listOf(401, 403, 404) && got.body.contains("\"code\"")) {
            if (got.status != 404) forget(graph.appContext)
            return
        }
        val reply = if (got?.ok != true) null else try { replyIn(got.body, id) ?: return } catch (_: Exception) { null }
        if (reply?.status == "stopped" || !graph.tokenSent() || seen(graph.appContext, id)) return
        val (title, text) = words(data["status"], reply)
        synchronized(this) { if (of == ended) post(graph.appContext, id, title, text) }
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

    private fun post(ctx: Context, id: Long, title: String, text: String?) {
        if (id <= last(ctx)) return   // pushes can overtake each other
        // On the locked screen Android shows the title alone, if the owner has it hide what is private.
        fun builder() = Notification.Builder(ctx, PushManager.CHANNEL_ANSWERS).setSmallIcon(R.drawable.ic_notification).setContentTitle(title)
        val one = builder().setVisibility(Notification.VISIBILITY_PRIVATE).setPublicVersion(builder().build())
            .setAutoCancel(true).setContentIntent(UpdateAlerts.open(ctx, "nouscompanion://c/$id"))
        if (text != null) one.setContentText(text).setStyle(Notification.BigTextStyle().bigText(text))
        note(ctx, id)
        manager(ctx).notify(ID, one.build())
    }

    /** The newest reply that an alert was shown for, or that came while the app was in front. A second try of its push says nothing, also when Android has ended the app in between. */
    private fun last(ctx: Context): Long = ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE).run {
        if (System.currentTimeMillis() - getLong("at", 0) in 0..PUSH_LIVES) getLong("id", 0) else 0
    }
    @Synchronized private fun note(ctx: Context, id: Long) {
        if (id > last(ctx)) ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE).edit().putLong("id", id).putLong("at", System.currentTimeMillis()).apply()
    }
    private fun seen(ctx: Context, id: Long) = inFront().also { if (it) note(ctx, id) }

    /** The chat was opened, a new one has begun, the pairing has ended, or this device may not chat. */
    @Synchronized fun forget(ctx: Context) { ended++; manager(ctx).cancel(ID) }

    /** RESUMED, not STARTED: Android can take seconds to stop an app that was left, and what is not said then is not said at all. */
    private fun inFront() = ProcessLifecycleOwner.get().lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)

    private fun manager(ctx: Context) = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
}
