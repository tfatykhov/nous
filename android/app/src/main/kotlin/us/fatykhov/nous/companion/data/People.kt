package us.fatykhov.nous.companion.data

import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.Network
import android.os.SystemClock
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import us.fatykhov.nous.companion.core.PairingLink
import us.fatykhov.nous.companion.takeShared

/**
 * The people of this device. Each has an [AppGraph] of their own, so nothing of one is within reach of another: own address and
 * pairing, own files, own key, own connection. Only the one on the screen is connected; for the others the app answers alerts.
 * Used on the main thread; alerts and the background worker only read.
 *
 * The first graph is always there. While nobody is connected it shows the way in, and once its person has been removed it stays empty.
 */
class People(
    private val context: Context,
    private val make: (Home, Settings?) -> AppGraph = { home, device -> AppGraph(context, KeystoreSecretBox(home.key), home = home, device = device) },
) : DefaultLifecycleObserver {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val first = make(Home(context), null)
    /** What belongs to the device: the look, and who was on the screen last. */
    private val device = first.settings
    private var all by mutableStateOf(listOf(first))
    /** Everybody who is connected, also one whose pairing Nous has ended. */
    val connected: List<AppGraph> get() = all.filter { it.settings.configured }
    /** The person on the screen, or the one that is being added. */
    var shown by mutableStateOf(first); private set
    /** Not one of the people before the pairing is done. */
    var adding by mutableStateOf<AppGraph?>(null); private set
    /** A link that was pressed: whether to connect is still to be answered. */
    var link by mutableStateOf<PairingLink?>(null); private set
    /** What the person has to do in the dashboard after a removal that Nous did not confirm, while somebody else is on the screen by now. */
    var parting by mutableStateOf<String?>(null); private set
    fun partingRead() { parting = null }
    /** What another app shares, until it is known for whom and that person has unlocked. It begins to go to a Nous at once, before Send. */
    private var shared: Intent? = null
    /** For whom it is has to be asked. */
    var sharing by mutableStateOf(false); private set
    private var receiver: AppGraph? = null
    private var left = 0L
    private var inFront = false

    init {
        // One that was not finished, or whose removal the app did not live to end, is nobody.
        val (kept, unfinished) = Home.others(context).map { it to Settings(context, it, device) }.partition { it.second.kept }
        if (unfinished.isNotEmpty()) scope.launch(Dispatchers.IO) { unfinished.forEach { it.first.delete() } }
        all = listOf(first) + kept.map { make(it.first, device) }
        all.forEach(::join)
        shown = connected.find { it.home.id == device.current } ?: connected.firstOrNull() ?: first
        for (one in all) one.shown = one === shown
    }

    private fun join(graph: AppGraph) { graph.people = this }

    /** The process begins. */
    fun install() {
        // The first one with options starts Google's service, which knows one project for the whole app.
        for (one in listOf(shown) + all) one.push.initialiseIfConfigured()
        for (one in all) one.lifecycle.install()
        ProcessLifecycleOwner.get().lifecycle.addObserver(this)
        (context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager)?.registerDefaultNetworkCallback(object : ConnectivityManager.NetworkCallback() {
            override fun onLost(network: Network) = switched()
            override fun onAvailable(network: Network) = switched()
            private fun switched() { shown.lifecycle.switched() }
        })
    }

    override fun onStart(owner: LifecycleOwner) {
        lockIfAway()
        inFront = true
        shown.lifecycle.onStart(owner)
    }

    /** Long enough to pick a file in another app and come back. */
    private fun lockIfAway() { if (!inFront && left != 0L && SystemClock.elapsedRealtime() - left > AWAY_MS) shown.lock() }

    override fun onStop(owner: LifecycleOwner) {
        inFront = false
        left = SystemClock.elapsedRealtime()
        shown.lifecycle.onStop(owner)
    }

    fun find(id: String?) = all.find { it.home.id == id.orEmpty() }

    /** Whom an alert is for. One that does not say so, from a server that does not know better, counts only while there is no doubt. */
    fun addressed(installation: String?): AppGraph? =
        if (installation == null) connected.singleOrNull() else connected.find { it.settings.installationId == installation }

    /** As the person is called here. Without a name: their place among the people. */
    fun nameOf(graph: AppGraph): String = graph.settings.personName ?: "Person ${connected.indexOf(graph).let { if (it < 0) connected.size else it } + 1}"

    /** Somebody else who has the same address: likely the same person a second time. */
    fun sameAddress(graph: AppGraph, address: String): AppGraph? {
        val origin = Endpoints.of(address)?.origin ?: return null
        return connected.find { it !== graph && Endpoints.of(it.settings.baseUrl)?.origin == origin }
    }

    fun share(intent: Intent) {
        shared = intent; receiver = null
        lockIfAway()   // a share can come before [onStart]
        sharing = connected.size > 1 || adding != null
        if (!sharing) shareWith(connected.singleOrNull() ?: shown)
    }

    fun shareWith(graph: AppGraph) { receiver = graph; sharing = false; show(graph); deliver() }

    fun shareNot() { shared = null; receiver = null; sharing = false }

    /** Asked again when the person has unlocked. */
    internal fun deliver() {
        val what = shared ?: return
        if (receiver !== shown || shown.locked) return
        shareNot()
        takeShared(shown, what)
    }

    /** Changes to [graph]. What the one before heard, saw and sent ends; what they typed stays with them. */
    fun show(graph: AppGraph) {
        if (graph !== adding) cancelAdding()
        link = null   // it was asked of the one who was here
        put(graph)
        if (graph in all) device.current = graph.home.id
    }

    private fun put(graph: AppGraph) {
        val before = shown
        if (graph === before) return
        before.leave()
        before.shown = false; graph.shown = true
        shown = graph
        if (inFront) graph.lifecycle.onStart(ProcessLifecycleOwner.get())
    }

    /** One more person: an own place first, which becomes one of the people with the pairing. */
    fun add() {
        if (adding != null) return
        val new = make(Home.new(context), device)
        join(new); new.lifecycle.install()
        adding = new
        put(new)
    }

    /** Back to who was there. A pairing under way is ended behind its answer, so that Nous keeps no device that nobody has. */
    fun cancelAdding() {
        val given = adding ?: return
        adding = null; link = null
        put(connected.find { it.home.id == device.current } ?: connected.firstOrNull() ?: first)
        given.pairing.disconnect { }   // calls [removed] at its end
    }

    /** The pairing is done. */
    fun joined(graph: AppGraph) {
        if (graph === adding) {
            graph.settings.kept = true
            all = all + graph
            adding = null
            device.current = graph.home.id
        }
    }

    /** Nous and this device have parted. [sentence]: what is left to do. */
    fun removed(graph: AppGraph, sentence: String? = null) {
        if (graph === adding) { adding = null; link = null }
        if (graph !== first) all = all - graph
        if (graph === shown) put(connected.firstOrNull() ?: first)
        device.current = shown.home.id
        if (graph === first) KeystoreSecretBox(graph.home.key).reset()   // at once: the next pairing here makes a new one
        if (connected.isNotEmpty() || graph !== first) parting = sentence ?: parting   // of the first with nobody left, Connect says it
        scope.launch {
            if (graph !== first) graph.mainScope.coroutineContext[Job]?.cancelAndJoin()   // the removal runs on it, and ends with this
            withContext(Dispatchers.IO) { graph.home.delete() }
        }
    }

    /** A link with an address and a code was pressed. It never takes the place of a pairing: beside one it adds a person. */
    fun asked(pressed: PairingLink) {
        val here = shown
        val free = !here.settings.configured || here.credential.pairedFor(here.settings.baseUrl) == null && Endpoints.of(here.settings.baseUrl)?.origin == Endpoints.of(pressed.address)?.origin
        if (!free) { cancelAdding(); add() }
        fresh = !shown.settings.configured || link != null && fresh   // a second link while the first is still asked
        link = pressed
    }

    /** There was no address before the link. */
    private var fresh = false

    /** Asked and answered with yes. The screen of the question goes. */
    fun linkDone() { link = null }

    fun linkRefused() {
        link = null
        if (adding != null) cancelAdding() else if (fresh && shown.settings.configured) shown.pairing.disconnect { }   // the address was only the link's
    }

    /** Another person here has the Google project that runs. */
    fun runsForAnother(graph: AppGraph): Boolean = connected.any { it !== graph && it.push.runs() }

    private companion object { const val AWAY_MS = 60_000L }
}
