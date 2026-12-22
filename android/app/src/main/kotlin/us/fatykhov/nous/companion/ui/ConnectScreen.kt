package us.fatykhov.nous.companion.ui

import android.Manifest
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.Net
import us.fatykhov.nous.companion.data.AppGraph

/** Android 16+ runtime permission for private / link-local / CGNAT addresses; a string so older compile targets need no constant. */
private const val LOCAL_NETWORK_PERMISSION = "android.permission.ACCESS_LOCAL_NETWORK"

@Composable
fun ConnectScreen(graph: AppGraph, onConnected: () -> Unit) {
    val t = LocalNousTheme.current
    var url by rememberSaveable { mutableStateOf(graph.settings.baseUrl.ifEmpty { "https://" }) }
    var name by rememberSaveable { mutableStateOf(graph.settings.deviceName) }
    var error by remember { mutableStateOf("") }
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
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(24.dp), verticalArrangement = Arrangement.spacedBy(18.dp)) {
        Spacer(Modifier.height(24.dp))
        Text("Nous Companion", color = t.text, fontSize = 18.sp, fontWeight = FontWeight.Bold)
        Text("Android beta", color = t.accent, fontSize = 13.sp, fontWeight = FontWeight.SemiBold)
        Text("Connect to your Nous", color = t.text, fontSize = 30.sp, fontWeight = FontWeight.Bold, lineHeight = 34.sp)
        Text("The app reaches Nous over your tailnet. Keep Tailscale on while you use it.", color = t.soft, fontSize = 15.sp)
        OutlinedTextField(value = url, onValueChange = { url = it }, label = { Text("Nous address") }, modifier = Modifier.fillMaxWidth(), singleLine = true, colors = fieldColors())
        Text("The HTTPS address from `tailscale serve` on the Nous host.", color = t.muted, fontSize = 13.sp)
        OutlinedTextField(value = name, onValueChange = { name = it }, label = { Text("Device name") }, modifier = Modifier.fillMaxWidth(), singleLine = true, colors = fieldColors())
        val runProbe: () -> Unit = {
                error = ""; busy = true
                scope.launch {
                    try {
                        val base = url.trim().trimEnd('/')
                        graph.settings.baseUrl = base
                        val probe = runCatching { graph.http.get("/health") }
                        val res = probe.getOrNull()
                        if (res == null || !res.ok) {
                            val localHint = if (Build.VERSION.SDK_INT >= 36 && Net.isLocalNetworkHost(Net.hostOf(base))) "\nThis address is on your local network or tailnet, which also needs Android's local-network permission." else ""
                            error = "Couldn't reach Nous at $base" + (res?.let { " (HTTP ${it.status})" } ?: "") + " — check Tailscale and the address." +
                                (probe.exceptionOrNull()?.let { "\n${it.javaClass.simpleName}: ${it.message}" } ?: "") + localHint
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
                        error = "Connect failed: ${e.javaClass.simpleName}: ${e.message}"
                    } finally { busy = false }
                }
        }
        NousButton(
            onClick = {
                val base = url.trim().trimEnd('/')
                if (needsLocalNetworkPermission(base)) { afterLocalNet = runProbe; askLocalNet.launch(LOCAL_NETWORK_PERMISSION) } else runProbe()
            },
            enabled = url.startsWith("http"), busy = busy, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth().height(54.dp), shape = RoundedCornerShape(14.dp),
        ) { Text(if (busy) "Connecting…" else "Connect", fontSize = 16.sp, fontWeight = FontWeight.SemiBold) }
        if (error.isNotEmpty()) Text(error, color = t.crit, fontSize = 14.sp)
        Text("Nothing is exposed publicly. The web companion keeps working as before.", color = t.muted, fontSize = 13.sp)
    }
}
