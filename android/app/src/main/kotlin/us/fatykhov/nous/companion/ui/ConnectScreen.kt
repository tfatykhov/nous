package us.fatykhov.nous.companion.ui

import android.Manifest
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusDirection
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.isShiftPressed
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.semantics.paneTitle
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.Net
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Endpoints
import javax.net.ssl.SSLException

/** An address that was pasted behind the "https://" that is there already. */
private val PASTED_BEHIND = Regex("^https?://(?=https?://)")

/** Android 16+ runtime permission for private / link-local / CGNAT addresses; a string so older compile targets need no constant. */
private const val LOCAL_NETWORK_PERMISSION = "android.permission.ACCESS_LOCAL_NETWORK"

internal fun noAnswer(failure: Throwable?) =
    if (failure is SSLException) "The certificate of this address was not accepted."
    else "Nous did not answer at this address. Check that Tailscale is on and that the address is right, then try again."

@Composable
fun ConnectScreen(graph: AppGraph, onConnected: () -> Unit) {
    val t = LocalNousTheme.current
    var url by rememberSaveable { mutableStateOf(graph.settings.baseUrl.ifEmpty { "https://" }) }
    var name by rememberSaveable { mutableStateOf(graph.settings.deviceName) }
    var error by remember { mutableStateOf("") }
    var reason by remember { mutableStateOf("") }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    // Granting notifications after the token Worker already ran would leave the
    // server holding notifications_enabled=false for the rest of the session.
    // `MainActivity.onResume` registers again when the dialog closes; a callback
    // here may never run, because this screen can be gone by then.
    val askNotif = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { }
    // Android 16+ (API 36) gates private / link-local / CGNAT addresses behind a
    // runtime permission — and a Tailscale host IS one (100.64/10 or *.ts.net).
    // Ask before the probe, and continue the probe from the result either way:
    // a denial makes the probe fail with a message that names the cause.
    var afterLocalNet by remember { mutableStateOf<(() -> Unit)?>(null) }
    val askLocalNet = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { afterLocalNet?.invoke(); afterLocalNet = null }
    fun needsLocalNetworkPermission(base: String): Boolean =
        Build.VERSION.SDK_INT >= 36 && Net.isLocalNetworkHost(Net.hostOf(base)) &&
            androidx.core.content.ContextCompat.checkSelfPermission(graph.appContext, LOCAL_NETWORK_PERMISSION) != android.content.pm.PackageManager.PERMISSION_GRANTED
    Column(Modifier.fillMaxSize()) {
    TopBar("Nous")
    Page(gap = 20.dp) {
        // The phone was removed on another screen: as a pane this is said when it appears.
        val removed = graph.pairing.state.note
        if (removed == PairingWords.UNPAIRED_UNCONFIRMED) Text(removed, style = NousType.body, color = t.warn, modifier = Modifier.padding(top = 12.dp).semantics { paneTitle = removed })
        Opening("Connect this device", "The device reaches Nous through Tailscale. Keep Tailscale on while you use the app.")
        // Said while it is typed, as soon as the beginning cannot become right any more.
        val begun = "https://".startsWith(url, ignoreCase = true) || "http://".startsWith(url, ignoreCase = true)
        val wrong = when {
            begun -> ""
            Endpoints.of(url) == null && url.startsWith("https://", ignoreCase = true) -> "This is not an address. It looks like https://nous.example."
            Endpoints.of(url) == null || graph.needsHttps(url) -> "The address has to start with https://."
            else -> ""
        }
        // Several lines, so that all of a long address can be read, also in large text. Such a field keeps Tab and Enter for
        // itself; a hardware keyboard would never leave it.
        val focus = LocalFocusManager.current
        Box(Modifier.onPreviewKeyEvent {
            val leaves = it.key == Key.Tab || it.key == Key.Enter
            if (leaves && it.type == KeyEventType.KeyDown) focus.moveFocus(if (it.isShiftPressed) FocusDirection.Previous else FocusDirection.Next)
            leaves
        }) { LabelledField(
            "Address of Nous", url, { url = it.filterNot(Char::isWhitespace).replace(PASTED_BEHIND, ""); error = ""; reason = "" },
            hint = "Tailscale shows it. It ends in ts.net.", error = wrong,
            keyboard = KeyboardOptions(keyboardType = KeyboardType.Uri, imeAction = ImeAction.Next), singleLine = false,
        ) }
        LabelledField("Name of this device", name, { name = it }, hint = "The dashboard shows this name, unless you type another one there.")
        val runProbe: () -> Unit = {
                error = ""; reason = ""; busy = true
                scope.launch {
                    try {
                        val base = Endpoints.address(url)
                        graph.settings.baseUrl = base
                        val probe = runCatching { graph.http.get("/health") }
                        val res = probe.getOrNull()
                        if (res == null || !res.ok) {
                            error = noAnswer(probe.exceptionOrNull()) +
                                (if (needsLocalNetworkPermission(base)) " Android also does not let the app use your local network yet: allow it in Android's settings for Nous." else "")
                            reason = res?.let { "HTTP ${it.status}" } ?: withoutClassName(probe.exceptionOrNull()?.message.orEmpty())
                            graph.settings.baseUrl = ""
                        } else {
                            graph.settings.deviceName = name.trim().ifEmpty { "Android" }
                            // Everything after the probe is best-effort: a failure here must never block the navigation.
                            runCatching { if (Build.VERSION.SDK_INT >= 33) askNotif.launch(Manifest.permission.POST_NOTIFICATIONS) }
                            runCatching { graph.push.refreshConfig() }
                            runCatching { graph.lifecycle.onStart(androidx.lifecycle.ProcessLifecycleOwner.get()) }
                            onConnected()
                        }
                    } catch (e: Exception) {
                        error = "Connecting did not work. Try again."
                        reason = withoutClassName(e.message.orEmpty())
                    } finally { busy = false }
                }
        }
        Column {
            Outcome(error, t.crit, PaddingValues(bottom = if (reason.isEmpty()) 12.dp else 4.dp))
            if (reason.isNotEmpty()) Text(reason, style = NousType.small, color = t.muted, modifier = Modifier.padding(bottom = 12.dp))
            NousButton(
                onClick = {
                    val base = Endpoints.address(url)
                    if (needsLocalNetworkPermission(base)) { afterLocalNet = runProbe; askLocalNet.launch(LOCAL_NETWORK_PERMISSION) } else runProbe()
                },
                enabled = wrong.isEmpty() && Endpoints.of(url) != null, busy = busy, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth(),
            ) { Text(if (busy) "Connecting…" else "Connect") }
        }
        Text("Next, you pair the device with a code from the dashboard. After that, you can answer cards on it.", style = NousType.small, color = t.muted, modifier = Modifier.padding(top = 4.dp))
    }
    }
}
