package us.fatykhov.nous.companion.data

import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.Looper
import android.os.SystemClock
import android.security.NetworkSecurityPolicy
import android.view.accessibility.AccessibilityManager
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.mutableStateSetOf
import androidx.compose.runtime.setValue
import androidx.lifecycle.ProcessLifecycleOwner
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.Update
import us.fatykhov.nous.companion.core.Updates
import us.fatykhov.nous.companion.lastCrash
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.Earlier
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.PageAsk
import us.fatykhov.nous.companion.core.ReadReplies
import us.fatykhov.nous.companion.core.SecretBox
import us.fatykhov.nous.companion.core.FileView
import us.fatykhov.nous.companion.core.SurfaceStore
import us.fatykhov.nous.companion.core.SyncEngine
import us.fatykhov.nous.companion.core.TokenPolicy
import java.io.File
import us.fatykhov.nous.companion.push.ReplyAlerts
import us.fatykhov.nous.companion.push.UpdateAlerts
import us.fatykhov.nous.companion.ui.open

/**
 * Hand-wired object graph (no DI framework for a beta). One per person, see [People]: all that is theirs hangs on [home]. [box] and
 * [cleartextPermitted] (the build's network security config) are replaceable for tests only.
 */
class AppGraph(
    context: Context,
    box: SecretBox = KeystoreSecretBox(),
    private val cleartextPermitted: (host: String) -> Boolean = { NetworkSecurityPolicy.getInstance().isCleartextTrafficPermitted(it) },
    val home: Home = Home(context),
    device: Settings? = null,
) {
    val appContext: Context = context.applicationContext
    val settings = Settings(appContext, home, device)
    /** Everybody on this device; null only in a test of one person. */
    var people: People? = null
        internal set
    /** This is the person on the screen. */
    @Volatile var shown = true
        internal set
    /** The app asks for the screen lock before it shows anything of theirs. */
    var locked by mutableStateOf(settings.askLock); private set
    /** What happens now is seen by the person, so no alert has to say it. */
    val seen get() = shown && !locked
    fun lock() { if (settings.askLock && !locked) { hush(); locked = true } }
    fun unlock() { locked = false; people?.deliver() }
    /** The switch for the screen lock. What already stands in Android's notifications says no more than a new one would. */
    fun askLock(on: Boolean) {
        settings.askLock = on
        if (on) { UpdateAlerts.forget(home); ReplyAlerts.forget(home); Notifications.nameless(home) }
    }
    /** Their name for an alert, where it helps: somebody else could be meant, and the person does not hide behind the screen lock. */
    val alertName: String? get() = people?.takeIf { it.connected.size > 1 && !settings.askLock }?.nameOf(this)
    /** Read at run time: the project generates no BuildConfig. A release build is not debuggable. */
    val debuggable = (appContext.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE) != 0
    private val pairingFile = File(home.files, "device.properties")
    val credential = DeviceCredential(pairingFile, box)
    private val storeChanges = mutableIntStateOf(0)
    /** Compose cannot watch the store. Reading it here also reads a count of its changes, so whatever shows it is drawn again. */
    val store: SurfaceStore = SurfaceStore().apply { onChange { storeChanges.intValue++ } }
        get() = field.also { storeChanges.intValue }
    val mainScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    /** The cards with an answer on its way. Kept here because a card that is left and opened again starts with a new screen. */
    val sending = mutableStateMapOf<String, Unit>()
    val http = OkHttpTransport(settings, credential, debuggable)
    /** Read like the store: each time the engine changes a value that a screen shows, it changes the store right after. */
    val engine: SyncEngine = SyncEngine(store, http, mainScope, tokenSent = ::tokenSent)
        get() = field.also { storeChanges.intValue }
    /** What Nous attached to its replies and what cards show, as far as it was looked at. */
    val copies = FileCopies(home.copies, { settings.baseUrl }, http.files, http.elsewhere, mainScope)
    val downloads = Downloads(home, copies, mainScope)
    val sounds: Sounds = Sounds(appContext, copies, http, mainScope, heard = { chat.heard(it) }) { id -> (chat.messages + earlier.reader.rows).find { it.id == id && !it.running }?.spoken() }
    /** With a screen reader two voices would speak. */
    val replies = ReadReplies({ chat }, mainScope, sounds, on = { settings.readReplies && !screenReader }) { awaited = it }
    /** A screen reader is on. */
    var screenReader by mutableStateOf(false); private set
    /** A reply that is to be read by itself is waited for. */
    var awaited by mutableStateOf(false); private set
    val pictures = Pictures()
    /** What the person attaches, on its way to Nous. */
    val uploads: Uploads = Uploads(home, http, copies, mainScope) { chat }
    /** The picture or video that covers the screen. Kept here, so that a video goes on when the screen is built again. */
    var viewing by mutableStateOf<Viewing?>(null); private set
    /** What Nous saw, over the screen. */
    var seeing by mutableStateOf<Seeing?>(null)
    var watching by mutableStateOf<Watching?>(null)
    /** The card whose page lies over the screen. */
    var page by mutableStateOf<String?>(null)
    /** What pages say to this person's Nous. */
    val pageAsk = PageAsk(http, mainScope, ::tokenSent, SystemClock::elapsedRealtime) { chat.heard(it) }
    /** The file that is read beside the chat or over it. */
    var reading by mutableStateOf<Reading?>(null)
    /** The steps that stand beside the chat or over it, in the place of the file: what was asked for last is shown. */
    var details: Details? get() = steps
        set(value) { steps = value; if (value != null) reading = null }
    private var steps by mutableStateOf<Details?>(null)
    /** The reply whose alert was tapped, until the chat has gone to it. */
    var answer by mutableStateOf<Long?>(null)
    /** The same answer once more, until Nous has said that it is in the current conversation, or else until the earlier one named here has gone to it. */
    var past by mutableStateOf<Pair<String?, Long>?>(null)
    fun tapped(id: Long?) { answer = id; past = id?.let { null to it } }
    /** The card and the other address that the person let it show something from. Asked again when the app starts anew. */
    val allowed = mutableStateSetOf<Pair<String, String>>()
    /** The previews that did not come, by their keys. Asked for again once Nous is connected anew. */
    val withoutPreview = mutableStateSetOf<String>()
    private val chatChanges = mutableIntStateOf(0)
    /** Read like the store, with a count of its own: a typed character draws no card again. */
    val chat: Chat = Chat(http, File(home.files, "chat.json"), mainScope, hasDeviceToken = ::tokenSent, steadyMs = SystemClock::elapsedRealtime, onCleared = ::forgetShown, onUpdates = { unread, rev -> updates.news(unread, rev) }, onPressed = { replies.pressed(it) })
        .apply { onChange { chatChanges.intValue++ } }
        get() = field.also { chatChanges.intValue }
    private val updateChanges = mutableIntStateOf(0)
    /** Read like the chat. In memory only: a report stays off the disk. */
    val updates: Updates = Updates(http, mainScope, refused = ::refused, wanted = { UpdateAlerts.shown(home) })
        .apply { onChange { updateChanges.intValue++ } }
        get() = field.also { updateChanges.intValue }
    private val earlierChanges = mutableIntStateOf(0)
    /** Read like the chat. In memory only. */
    val earlier: Earlier = Earlier(http, mainScope, steadyMs = SystemClock::elapsedRealtime) { refused(it) }
        .apply { onChange { earlierChanges.intValue++ } }
        get() = field.also { earlierChanges.intValue }

    /** The chat finds out why, unless the answer says it. */
    private suspend fun refused(answer: Http.Response) { chat.heard(answer); if (chat.state.open) chat.retry() }

    init {
        appContext.getSystemService(AccessibilityManager::class.java).run {
            screenReader = isTouchExplorationEnabled
            addTouchExplorationStateChangeListener { screenReader = it; if (it) replies.off() }
        }
        var told: Pair<Int?, List<Update>>? = null
        updates.onChange {
            val now = updates.unread to updates.rows
            if (now != told) { told = now; UpdateAlerts.read(home) { id -> now.first == 0 || now.second.any { it.id == id && !it.unread } } }
        }
        // Of a chat that is closed nothing earlier is kept, also not for when the connection is lost next, and it leads nowhere. Without a connection both stay.
        chat.onChange { if (!chat.state.open) { earlier.clear(); past = null; replies.off(); sounds.closed() } }
        // Another conversation: what plays has no button on the screen any more.
        var talk: Long? = null
        chat.onChange { chat.start?.let { if (talk != null && talk != it) { sounds.stop(); ReplyAlerts.forget(home) }; talk = it } }
        chat.onChange { replies.look() }   // after what another conversation ends
        // A refused token is dropped on a network thread, what goes with it belongs to the main one; whether a pairing is left is asked
        // here, so that one made before the main thread gets to it does not keep the old chat. On the main thread it is done at once,
        // because Unpair starts the card loop again right after.
        credential.onChange {
            if (credential.pairedFor(settings.baseUrl) == null) {
                if (Looper.getMainLooper().isCurrentThread) pairingEnded() else mainScope.launch { pairingEnded() }
            }
        }
        // The app may have ended in between. A pairing that is there but cannot be read has not been removed.
        if (!pairingFile.exists()) chat.forget()
    }

    /** Shows [file] here when the app can, else asks which other app shall. */
    fun open(file: Saveable, description: String = file.name) = when (file.view) {
        FileView.PICTURE -> view(Viewing(file, description))
        FileView.VIDEO -> view(Viewing(file, description, VideoPlayer(appContext)))
        FileView.SOUND, FileView.OUTSIDE -> downloads.openWith(file)
        else -> { details = null; reading = Reading(file) }
    }

    fun view(what: Viewing?) {
        viewing?.player?.close()
        if (what?.player != null) sounds.pause()   // also one that still loads: it would begin over the video
        viewing = what
    }

    /** Nothing of theirs is heard or lies over the screen any more. */
    private fun hush() {
        replies.off()
        sounds.stop()
        view(null)
        seeing = null; watching = null; reading = null; details = null; page = null
    }

    /** Another person comes to the screen. */
    internal fun leave() {
        hush()
        uploads.pause()
        downloads.leave()
        pictures.clear()   // many megabytes for each person; they are read anew from their copies
        lifecycle.onStop(ProcessLifecycleOwner.get())
        if (settings.askLock) locked = true
    }

    /** With the messages. What was saved to Downloads is the person's own and stays. */
    private fun forgetShown() {
        updates.clear()
        earlier.clear()
        UpdateAlerts.forget(home)
        ReplyAlerts.forget(home)
        answer = null; past = null
        uploads.clear()
        downloads.clear()
        sounds.clear()
        pageAsk.clear()
        view(null)
        seeing = null
        watching = null
        page = null
        reading = null
        details = null
        pictures.clear()
        copies.clear()
        allowed.clear()
        withoutPreview.clear()
    }

    /** What Nous showed on this phone goes with the pairing. */
    private fun pairingEnded() {
        chat.forget()
        if (credential.pairedFor(settings.baseUrl) != null) return   // paired again by now: the loop and the cards are the new one's
        engine.tokenRejected()   // whichever call learned of it; before the store, or the loop fills that again
        http.cancelStream()
        store.reset()   // its place in the events too: the next server counts them from its own start
        Notifications.cancelAll(home)
        lastCrash(home).delete()   // the record of the last crash can quote what was shown
    }

    /**
     * Whether [address] (the configured one, or one that is being typed) is plain http on a build that will
     * not use clear text (the release build): nothing can reach it, and the screens say to use the https address.
     */
    fun needsHttps(address: String = settings.baseUrl): Boolean {
        val e = Endpoints.of(address) ?: return false
        return e.scheme == "http" && !cleartextPermitted(e.host)
    }

    /** Whether calls to the configured address carry the device token (paired there, and the policy allows it). */
    fun tokenSent(): Boolean {
        val e = Endpoints.of(settings.baseUrl) ?: return false
        return credential.pairedFor(settings.baseUrl) != null && TokenPolicy.mayCarry(e.scheme, e.host, debuggable)
    }

    /**
     * Where the web links open: the public base URL the pairing returned, when this
     * phone is paired with the configured address and the server gave one; else the
     * configured address, as before pairing existed.
     */
    fun webBaseUrl(): String = credential.pairedFor(settings.baseUrl)?.publicBaseUrl ?: settings.baseUrl
    // The device zone, not the :core default of UTC: the web formatter uses LOCAL
    // date getters, so an offset-bearing timestamp shows the user's wall clock.
    val functions = Functions(fmt = AndroidFormatter, opener = { url -> UrlOpener.open(appContext, url) }, zone = java.time.ZoneId::systemDefault)
    val push: PushManager = PushManager(home, settings, http) { people?.runsForAnother(this) == true }
    val lifecycle = ForegroundLifecycle(this)
    /** Pair and Unpair, on [mainScope] so they finish whatever the screen does. */
    val pairing = PairingActions(this)
}
