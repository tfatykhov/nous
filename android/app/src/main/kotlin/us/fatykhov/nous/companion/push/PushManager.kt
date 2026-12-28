package us.fatykhov.nous.companion.push

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.core.app.NotificationManagerCompat
import androidx.work.ExistingWorkPolicy
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.workDataOf
import com.google.firebase.FirebaseApp
import com.google.firebase.FirebaseOptions
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.data.Settings

/** Why approvals do not alert: Android blocks or silences them, Nous does not know this phone, nothing is sent to it, or somebody else's Nous on this device uses another Google project. */
enum class NoAlerts { BLOCKED, NOT_PAIRED, NOT_SENT, OTHER_PROJECT }

/**
 * Push plumbing (spec §6.2, §6.6). Everything here is a no-op until the
 * server serves valid Firebase options AND the user allowed notifications;
 * the app works foreground-only without push.
 */
/** [another]: whether somebody else on this device has the Google project that runs. */
class PushManager(private val home: Home, private val settings: Settings, private val http: Http, private val another: () -> Boolean = { false }) {
    private val context = home.context
    val tokens = TokenState()
    private val work get() = if (home.id.isEmpty()) "push-token" else "push-token-${home.id}"
    companion object {
        const val CHANNEL_APPROVALS = "approvals_v1"
        const val CHANNEL_UPDATES = "updates_v1"
        const val CHANNEL_GENERAL = "general_v1"
        const val CHANNEL_REPORTS = "reports_v1"
        const val CHANNEL_RESULTS = "results_v1"
        const val CHANNEL_ANSWERS = "answers_v1"
        const val NOTIF_ID = 1
        private const val ANOTHER_PROJECT = "Another person here uses another Google project"
        fun channelFor(priority: Int) = when { priority >= 2 -> CHANNEL_APPROVALS; priority == 1 -> CHANNEL_UPDATES; else -> CHANNEL_GENERAL }
    }

    var status by mutableStateOf("Not set up yet"); private set

    fun initialiseIfConfigured() {
        ensureChannels()
        val o = settings.firebaseOptions ?: run { status = "Not set up yet"; return }
        if (running() != null) { status = if (runs()) "Ready" else otherProject(); return }
        try {
            FirebaseApp.initializeApp(
                context,
                FirebaseOptions.Builder()
                    .setProjectId(o["project_id"]).setApplicationId(o["application_id"]!!)
                    .setApiKey(o["api_key"]!!).setGcmSenderId(o["sender_id"]).build(),
            )
            status = "Ready"
        } catch (e: Exception) { status = "Could not start: ${e.message}" }
    }

    /** Google's service knows one project for the whole app, from its start to its end. */
    private fun running(): FirebaseOptions? = FirebaseApp.getApps(context).firstOrNull()?.options

    /** Alerts can come: the project that runs is the one of this person's Nous. */
    fun runs(): Boolean = running().let { on -> on != null && settings.firebaseOptions?.let { it["project_id"] == on.projectId && it["application_id"] == on.applicationId && it["sender_id"] == on.gcmSenderId } == true }

    /** Google's service runs, but not with the project of this person's Nous: its token would be of no use there. */
    fun otherRuns(): Boolean = running() != null && !runs()

    private fun otherProject() = if (another()) ANOTHER_PROJECT else "New settings from Nous. Close the app and open it again."

    /** Fetch `/a2ui/push/config` (404 == disabled) and cache validated options; then register. */
    suspend fun refreshConfig() {
        val asked = settings.baseUrl
        val res = try { http.get("/a2ui/push/config") } catch (_: Exception) { status = "Nous was not reached"; return }
        // Disconnected, or connected elsewhere, while the request waited: these options are not for this phone's server.
        if (!settings.configured || settings.baseUrl != asked) return
        if (res.status == 404) { status = "Nous does not offer notifications"; return }
        if (!res.ok) { status = "Nous answered HTTP ${res.status}"; return }
        val o = runCatching { Json.parseToJsonElement(res.body).jsonObject }.getOrNull()
        fun text(key: String) = (o?.get(key) as? JsonPrimitive)?.contentOrNull   // null also for a value of the wrong type
        val enabled = text("enabled") ?: run { status = "Nous sent settings that cannot be used"; return }
        if (enabled != "true") { status = "Switched off in Nous" + (text("reason")?.let { ": $it" } ?: ""); return }
        val opts = listOf("project_id", "application_id", "api_key", "sender_id").associateWith { text(it) ?: "" }
        if (!Settings.validFirebaseOptions(opts)) { status = "Nous sent settings that cannot be used"; return }
        settings.firebaseOptions = opts
        if (otherRuns()) { status = otherProject(); if (another()) settle(NoAlerts.OTHER_PROJECT); return }
        initialiseIfConfigured()
        registerIfPossible()
    }

    fun registerIfPossible() {
        if (settings.firebaseOptions == null || !settings.configured) return
        if (otherRuns()) return   // an address of that project is of no use to this Nous
        WorkManager.getInstance(context).enqueueUniqueWork(
            work, ExistingWorkPolicy.REPLACE, OneTimeWorkRequestBuilder<TokenWorker>().setInputData(workDataOf(Home.PERSON to home.id)).build(),
        )
    }

    /** Drop a registration that has not run yet (Disconnect). The same condition as [registerIfPossible] enqueued it under. */
    fun cancelRegistration() {
        if (settings.firebaseOptions == null) return
        WorkManager.getInstance(context).cancelUniqueWork(work)
    }

    /** What Nous is told. One channel that is off does not count: Nous would send nothing at all, and Android blocks that channel itself. */
    fun notificationsEnabled() = NotificationManagerCompat.from(context).areNotificationsEnabled()

    /** Whether a new approval alerts the owner: notifications are allowed and the Approvals channel is neither off nor silent. */
    fun approvalsRing(): Boolean {
        val ch = NotificationManagerCompat.from(context).getNotificationChannel(CHANNEL_APPROVALS)
        return notificationsEnabled() && (ch == null || ch.importance >= NotificationManager.IMPORTANCE_DEFAULT)
    }

    private var settled by mutableIntStateOf(0)

    /** A registration ended: Nous has it (null), or alerts cannot come because of [failed]. */
    fun settle(failed: NoAlerts?) { settings.registration = failed?.name ?: "DONE"; settled++ }

    /** Google gave no token. Nous still has the registration before, if there was one. */
    fun noToken() { if (settings.registration == null) settle(NoAlerts.NOT_SENT) }

    /** Takes Nous's answer to a registration. A try that will be repeated settles nothing, nor does a server without push. */
    fun answered(status: Int, body: String): Registration {
        val (outcome, error) = registrationOutcome(status, body)
        tokens.lastError = error
        if (outcome == Registration.DONE) tokens.registeredAt = System.currentTimeMillis()
        if (outcome == Registration.DONE && status != 404) settle(null)
        if (outcome == Registration.STOP) settle(if (Refusal.of(status, body) == null) NoAlerts.NOT_SENT else NoAlerts.NOT_PAIRED)
        return outcome
    }

    /**
     * Why a new approval does not alert the owner on this phone, as far as the phone knows; null when it does. [rings] is
     * [approvalsRing], asked again when the window gets the focus. The rest changes by itself: read it while drawing.
     */
    fun noAlerts(rings: Boolean): NoAlerts? {
        settled; status   // the settings are in a file, which Compose cannot watch
        return when {
            !rings -> NoAlerts.BLOCKED
            settings.firebaseOptions == null -> NoAlerts.NOT_SENT
            otherRuns() -> if (another()) NoAlerts.OTHER_PROJECT else NoAlerts.NOT_SENT   // whatever came of an earlier registration
            else -> NoAlerts.entries.find { it.name == settings.registration }
        }
    }

    private fun ensureChannels() {
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(NotificationChannel(CHANNEL_APPROVALS, "Approvals", NotificationManager.IMPORTANCE_HIGH).apply { description = "Cards that need you" })
        nm.createNotificationChannel(NotificationChannel(CHANNEL_UPDATES, "Cards", NotificationManager.IMPORTANCE_DEFAULT).apply { description = "Findings, failed runs, sweeps" })
        nm.createNotificationChannel(NotificationChannel(CHANNEL_GENERAL, "General", NotificationManager.IMPORTANCE_LOW).apply { description = "Everything else" })
        nm.createNotificationChannel(NotificationChannel(CHANNEL_RESULTS, "Warnings and results", NotificationManager.IMPORTANCE_DEFAULT).apply { description = "What went wrong, and what you asked for in the chat" })
        nm.createNotificationChannel(NotificationChannel(CHANNEL_ANSWERS, "Answers in the chat", NotificationManager.IMPORTANCE_DEFAULT).apply { description = "When Nous has answered what you asked in this app" })
        nm.createNotificationChannel(NotificationChannel(CHANNEL_REPORTS, "Reports", NotificationManager.IMPORTANCE_LOW).apply { description = "Reports from work in the background, without a sound" })
    }
}
