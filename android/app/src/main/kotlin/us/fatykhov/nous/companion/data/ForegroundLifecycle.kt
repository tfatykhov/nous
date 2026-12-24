package us.fatykhov.nous.companion.data

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.ReconcileFlag

/**
 * Spec §7.3: the SSE stream runs only while the app is in the foreground.
 * ON_START marks the store RESYNCING (R17: never present old state as
 * current) and connects; ON_STOP disconnects with no extra grace (the
 * cached-apps freezer would race a longer timer). A network switch cancels
 * the stream so R2 reconnects immediately, and the chat reads anew.
 */
class ForegroundLifecycle(private val graph: AppGraph) : DefaultLifecycleObserver {
    private var lastConnection: Connection? = null
    /** When the last reload began; the reconcile after it leaves alone what was posted since. */
    private var reloadStarted = 0L

    /**
     * Between ON_START and ON_STOP. Work that finishes later on the app's scope
     * (a pairing) starts the engine only while this is true; otherwise the next
     * ON_START does.
     */
    @Volatile var inForeground = false
        internal set

    fun install() {
        ProcessLifecycleOwner.get().lifecycle.addObserver(this)
        val cm = graph.appContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        cm?.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
            override fun onLost(network: Network) = switched()
            override fun onAvailable(network: Network) = switched()
            private fun switched() {
                graph.http.cancelStream()
                graph.mainScope.launch { graph.chat.restart() }   // Android calls this on a thread of its own
            }
        })
        // Spec §6.6 reconcile runs on EVERY completed hydration, from the store
        // — not from a screen. It used to live in the Inbox composable, so a
        // cold start from a notification (which opens the Surface route) or a
        // foreground on Settings never reconciled, and `onDeletedMessages`'s
        // pending flag had no consumer until the user happened to visit the
        // inbox (codex P2).
        graph.store.onChange {
            val now = graph.store.connection
            val becameLive = now == Connection.LIVE && lastConnection != Connection.LIVE
            if (now != Connection.LIVE && now != lastConnection) reloadStarted = System.currentTimeMillis()
            lastConnection = now
            if (becameLive) graph.withoutPreview.clear()
            if (becameLive && graph.chat.state == ChatState.NOT_CONNECTED) graph.chat.restart()   // Nous is back: the chat need not wait for the end of its pause
            if (now == Connection.LIVE && (becameLive || ReconcileFlag.pending)) {
                Notifications.reconcile(graph.appContext, graph.store.surfaces.keys.toSet(), reloadStarted)
                ReconcileFlag.pending = false
            }
        }
    }

    override fun onStart(owner: LifecycleOwner) {
        inForeground = true
        graph.copies.expire()
        if (!graph.settings.configured) return
        reloadStarted = System.currentTimeMillis()   // left during a retry, the store is RESYNCING already and the listener sees no change
        graph.store.connection = Connection.RESYNCING
        graph.engine.connect()
        // A config fetch that failed at first run (transient outage) left no
        // Firebase options, and registerIfPossible() is a no-op without them —
        // push would stay off for the life of the install. Fetch again when
        // missing; otherwise just re-register (codex P2).
        if (graph.settings.firebaseOptions == null) graph.mainScope.launch { graph.push.refreshConfig() }
        else graph.push.registerIfPossible()
    }

    override fun onStop(owner: LifecycleOwner) {
        inForeground = false
        graph.sounds.stop()   // to play on without the app takes a service of its own
        graph.engine.stop()
        graph.http.cancelStream()
    }
}
