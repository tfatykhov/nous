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
import com.google.firebase.FirebaseApp
import com.google.firebase.FirebaseOptions
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.Settings

/** Why approvals do not alert: Android blocks or silences them, Nous does not know this phone, or nothing is sent to it. */
enum class NoAlerts { BLOCKED, NOT_PAIRED, NOT_SENT }

/**
 * Push plumbing (spec §6.2, §6.6). Everything here is a no-op until the
 * server serves valid Firebase options AND the user allowed notifications;
 * the app works foreground-only without push.
 */
class PushManager(private val context: Context, private val settings: Settings, private val http: Http) {
    companion object {
        const val CHANNEL_APPROVALS = "approvals_v1"
        const val CHANNEL_UPDATES = "updates_v1"
        const val CHANNEL_GENERAL = "general_v1"
        const val CHANNEL_REPORTS = "reports_v1"
        const val CHANNEL_RESULTS = "results_v1"
        const val CHANNEL_ANSWERS = "answers_v1"
        const val NOTIF_ID = 1
        fun channelFor(priority: Int) = when { priority >= 2 -> CHANNEL_APPROVALS; priority == 1 -> CHANNEL_UPDATES; else -> CHANNEL_GENERAL }
    }

    var status by mutableStateOf("Not set up yet"); private set

    fun initialiseIfConfigured() {
        ensureChannels()
        val o = settings.firebaseOptions ?: run { status = "Not set up yet"; return }
        if (FirebaseApp.getApps(context).isNotEmpty()) return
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
        val changed = settings.firebaseOptions != opts
        settings.firebaseOptions = opts
        if (changed && FirebaseApp.getApps(context).isNotEmpty()) { status = "New settings from Nous. Close the app and open it again."; return }
        initialiseIfConfigured()
        registerIfPossible()
    }

    fun registerIfPossible() {
        if (settings.firebaseOptions == null || !settings.configured) return
        WorkManager.getInstance(context).enqueueUniqueWork(
            "push-token", ExistingWorkPolicy.REPLACE, OneTimeWorkRequestBuilder<TokenWorker>().build(),
        )
    }

    /** Drop a registration that has not run yet (Disconnect). The same condition as [registerIfPossible] enqueued it under. */
    fun cancelRegistration() {
        if (settings.firebaseOptions == null) return
        WorkManager.getInstance(context).cancelUniqueWork("push-token")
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
        TokenState.lastError = error
        if (outcome == Registration.DONE) TokenState.registeredAt = System.currentTimeMillis()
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
