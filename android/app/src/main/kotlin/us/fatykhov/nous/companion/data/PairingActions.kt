package us.fatykhov.nous.companion.data

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import us.fatykhov.nous.companion.core.Pairing
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.RedeemOutcome
import us.fatykhov.nous.companion.lastCrash
import us.fatykhov.nous.companion.push.Notifications

/**
 * Pair, Unpair and Disconnect, run on the app's scope rather than a screen's,
 * and one at a time.
 *
 * The app's scope: leaving Settings or a change to dark mode while the server
 * answers would otherwise cancel the work halfway. A code the server already
 * redeemed would leave a live device whose token the phone never stored, and
 * an unpair stopped after the push row was deleted would leave the phone
 * paired without it.
 *
 * One at a time, in the order asked: a Disconnect asked for while a pairing
 * waits for the server runs after it, and so also revokes the device that
 * pairing produced; a Pair or an Unpair that comes after a Disconnect finds
 * nothing configured and does nothing. Settings disables the three buttons
 * while any of them runs or waits ([State.busy]).
 *
 * The sync engine is started again after a change only while the app is in
 * the foreground; otherwise the next foreground starts it.
 */
class PairingActions(private val graph: AppGraph) {
    enum class Op { PAIR, UNPAIR, DISCONNECT }

    /** What Settings shows: whether work is running or waiting, which one runs now, and the last result's sentence. */
    class State(val busy: Boolean = false, val note: String = "", val isError: Boolean = false, val running: Op? = null)

    var state by mutableStateOf(State())
        private set

    private val oneAtATime = Mutex()
    private var queued = 0   // main thread only

    /** Redeem [code] at the configured address and keep the token; first make sure a token can be kept. [name] is what the link called the person, for a server that does not say it. */
    fun pair(code: String, name: String? = null) = enqueue(Op.PAIR) {
        if (!graph.settings.configured) return@enqueue null
        if (!graph.credential.ready()) return@enqueue State(note = PairingWords.NO_KEY, isError = true)
        val base = graph.settings.baseUrl
        when (val out = Pairing.redeem(graph.http, Endpoints.of(base), code, graph.settings.installationId, graph.settings.deviceName, graph.debuggable)) {
            is RedeemOutcome.Done -> if (graph.credential.save(out.paired, base)) {
                if (graph.settings.personName == null) graph.settings.personName = out.paired.person ?: name
                graph.people?.joined(graph)
                reconnectIfForeground()
                graph.push.registerIfPossible()
                State(note = PairingWords.paired(out.paired.name))
            } else State(note = PairingWords.NOT_STORED, isError = true)
            is RedeemOutcome.Refused -> State(note = PairingWords.of(out.error), isError = true)
        }
    }

    /** Delete the chat and the push row, revoke the device, forget the token (see [Pairing.unpair]). Nothing when not paired here. */
    fun unpair() = enqueue(Op.UNPAIR) {
        if (!graph.settings.configured || graph.credential.pairedFor(graph.settings.baseUrl) == null) return@enqueue null
        graph.chat.forget()   // first, so that nothing goes out while the server is asked
        val report = Pairing.unpair(graph.http, graph.settings.installationId, paired = true, forget = { graph.credential.clear() })
        graph.push.tokens.registeredAt = null
        graph.settings.registration = null   // the next registration decides
        reconnectIfForeground()
        if (report.revoked) State(note = PairingWords.UNPAIRED) else State(note = PairingWords.UNPAIRED_UNCONFIRMED, isError = true)
    }

    /**
     * Delete the chat, stop syncing, delete this installation's push row while the token still
     * works, revoke the device (when paired here), then clear the pairing and
     * every setting. Each step is bounded and best effort: a dead server must
     * not trap the owner on this phone. [onDone] runs at the end. The sentence that
     * is left when Nous did not confirm the revoke is shown by the Connect screen.
     */
    fun disconnect(onDone: () -> Unit) = enqueue(Op.DISCONNECT) {
        if (!graph.settings.configured) { onDone(); if (graph.people?.adding !== graph) graph.people?.removed(graph); return@enqueue null }   // asked twice: the first one's sentence stays
        graph.chat.forget()   // first, as in [unpair]
        graph.engine.stop()
        graph.store.reset()
        graph.push.cancelRegistration()   // a registration still waiting must not put the row back
        val paired = graph.credential.pairedFor(graph.settings.baseUrl) != null
        val report = Pairing.unpair(graph.http, graph.settings.installationId, paired, forget = { graph.credential.clear() })
        graph.push.tokens.registeredAt = null
        Notifications.cancelAll(graph.home)
        graph.credential.clear()
        lastCrash(graph.appContext).delete()
        graph.settings.clear()
        onDone()
        graph.people?.removed(graph, PairingWords.UNPAIRED_UNCONFIRMED.takeIf { paired && !report.revoked })
        if (paired && !report.revoked) State(note = PairingWords.UNPAIRED_UNCONFIRMED, isError = true) else State()
    }

    /** For a new try: the sentence of the one before goes. Work that still runs keeps its state. */
    fun clearNote() { if (!state.busy) state = State() }

    private fun reconnectIfForeground() { if (graph.lifecycle.inForeground) graph.engine.connect() }

    /** Run [work] after everything asked for before it. A null result keeps the last sentence. */
    private fun enqueue(op: Op, work: suspend () -> State?) {
        queued += 1
        state = State(busy = true, running = state.running)
        graph.mainScope.launch {
            var result: State? = null
            try {
                oneAtATime.withLock {
                    state = State(busy = true, note = state.note, isError = state.isError, running = op)
                    result = work()
                }
            } finally {
                queued -= 1
                val r = result
                state = State(busy = queued > 0, note = r?.note ?: state.note, isError = r?.isError ?: state.isError)
            }
        }
    }
}
