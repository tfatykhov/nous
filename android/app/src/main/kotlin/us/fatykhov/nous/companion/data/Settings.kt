package us.fatykhov.nous.companion.data

import android.app.UiModeManager
import android.content.Context
import android.os.Build
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import java.io.File
import java.util.Properties
import java.util.UUID

/** What the person chose in Settings. [dark] is null where the device decides. */
enum class Appearance(val label: String, val dark: Boolean?) { DEVICE("Same as device", null), LIGHT("Light", false), DARK("Dark", true) }

/**
 * App state that must survive process death but NEVER a backup or device
 * transfer (spec §7.4): a small properties file in `noBackupFilesDir`,
 * read synchronously (it is needed in Application.onCreate).
 */
class Settings(private val context: Context) {
    private val file = File(context.noBackupFilesDir, "companion.properties")
    private val props = Properties().apply { if (file.isFile) file.inputStream().use { load(it) } }

    var baseUrl: String
        get() = props.getProperty("baseUrl", "")
        set(v) { props.setProperty("baseUrl", v.trimEnd('/')); save() }
    var deviceName: String
        get() = props.getProperty("deviceName", android.os.Build.MODEL ?: "Android")
        set(v) { props.setProperty("deviceName", v); save() }
    val installationId: String
        get() = props.getProperty("installationId") ?: UUID.randomUUID().toString().also { props.setProperty("installationId", it); save() }

    /** Cached Firebase options, validated before storage (spec §6.2). */
    var firebaseOptions: Map<String, String>?
        get() {
            val keys = listOf("project_id", "application_id", "api_key", "sender_id")
            val m = keys.associateWith { props.getProperty("fb.$it") ?: return null }
            return if (validFirebaseOptions(m)) m else null
        }
        set(v) { listOf("project_id", "application_id", "api_key", "sender_id").forEach { k -> if (v == null) props.remove("fb.$k") else props.setProperty("fb.$k", v[k]) }; save() }

    /** How the last registration for notifications ended (PushManager.settle); null when none has. Kept, because without a connection no new answer comes. */
    var registration: String?
        get() = props.getProperty("registration")
        set(v) { if (v == null) props.remove("registration") else props.setProperty("registration", v); save() }

    // What a screen reads while it stands there is state too, so that a change shows at once.
    private var beside by mutableStateOf(props.getProperty("sideBySide") != "false")
    private var aloud by mutableStateOf(props.getProperty("readReplies") == "true")
    private var share by mutableStateOf(props.getProperty("chatShare")?.toFloatOrNull())
    private var look by mutableStateOf(Appearance.entries.find { it.name == props.getProperty("appearance") } ?: Appearance.DEVICE)

    /** Whether the chat and what is open stand side by side where the window has room for both. */
    var sideBySide: Boolean
        get() = beside
        set(v) { beside = v; props.setProperty("sideBySide", "$v"); save() }

    /** Whether the reply to what is sent from this device is read aloud by itself. */
    var readReplies: Boolean
        get() = aloud
        set(v) { aloud = v; props.setProperty("readReplies", "$v"); save() }

    /** How much of the room beside the rail the chat gets, as the owner dragged it; null: the usual width. A share, because the window can change. */
    var chatShare: Float?
        get() = share
        set(v) { share = v; if (v == null) props.remove("chatShare") else props.setProperty("chatShare", "$v"); save() }

    var appearance: Appearance
        get() = look
        set(v) {
            look = v; props.setProperty("appearance", v.name); save()
            // Android keeps this too, and draws the start screen by it. Before Android 12 that follows the device.
            if (Build.VERSION.SDK_INT >= 31) context.getSystemService(UiModeManager::class.java).setApplicationNightMode(
                when (v) { Appearance.DEVICE -> UiModeManager.MODE_NIGHT_AUTO; Appearance.LIGHT -> UiModeManager.MODE_NIGHT_NO; Appearance.DARK -> UiModeManager.MODE_NIGHT_YES },
            )
        }

    val configured: Boolean get() = baseUrl.isNotEmpty()

    /** All that belongs to the pairing. The look is the person's own and stays. */
    fun clear() { props.clear(); beside = true; aloud = false; share = null; props.setProperty("appearance", look.name); save() }

    @Synchronized private fun save() { file.outputStream().use { props.store(it, null) } }

    companion object {
        /** The same checks the server runs (spec §6.2): malformed options crash FCM's sync thread. */
        fun validFirebaseOptions(m: Map<String, String>): Boolean =
            m["project_id"]?.isNotEmpty() == true &&
                m["application_id"]?.contains(':') == true &&
                Regex("^A[\\w-]{38}$").matches(m["api_key"] ?: "") &&
                m["sender_id"]?.all { it.isDigit() } == true && m["sender_id"]!!.isNotEmpty()
    }
}
