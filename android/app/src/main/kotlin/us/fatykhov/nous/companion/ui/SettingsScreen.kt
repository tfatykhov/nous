package us.fatykhov.nous.companion.ui

import android.provider.Settings
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.DeviceCredential
import us.fatykhov.nous.companion.push.TokenState

/** The pairing is a plain object Compose cannot see; this counter, bumped on every change, recomposes its readers. */
@Composable
private fun rememberCredentialVersion(credential: DeviceCredential): State<Int> {
    val v = remember(credential) { mutableIntStateOf(0) }
    DisposableEffect(credential) {
        val l = { v.intValue = v.intValue + 1 }
        credential.onChange(l)
        onDispose { credential.removeListener(l) }
    }
    return v
}

@Composable
fun SettingsScreen(graph: AppGraph, onDisconnect: () -> Unit = {}, onBack: () -> Unit) {
    BackHandler(onBack = onBack)
    val t = LocalNousTheme.current
    val scope = rememberCoroutineScope()
    var testMsg by remember { mutableStateOf("") }
    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) { TextButton(onClick = onBack) { Text("← Inbox", color = t.text) }; Text("Settings", color = t.text, fontSize = 18.sp, fontWeight = FontWeight.SemiBold) }
        Section("Connection") {
            KV("Nous address", graph.settings.baseUrl); KV("Status", graph.store.connection.name.lowercase()); KV("Device name", graph.settings.deviceName)
            if (graph.needsHttps()) Text(NEEDS_HTTPS, color = t.crit, fontSize = 13.sp)
        }
        PairingSection(graph)
        Section("Notifications") {
            // Asked again when the window gets the focus back: the answer changes in the system's settings.
            val focused = LocalWindowInfo.current.isWindowFocused
            val allowed = remember(focused) { graph.push.notificationsEnabled() }
            KV("Push", graph.push.status); KV("Registered", TokenState.registeredAt?.let { java.text.DateFormat.getTimeInstance().format(it) } ?: "—")
            KV("System permission", if (allowed) "Allowed" else "Blocked")
            TokenState.lastError?.let { KV("Last error", it) }
            NousButton(onClick = { scope.launch { graph.push.refreshConfig(); val r = runCatching { graph.http.postJson("/a2ui/push/test", """{"installation_id":"${graph.settings.installationId}"}""") }.getOrNull()
                testMsg = when {
                    r?.ok == true -> "Test notification sent"
                    r != null && Refusal.of(r.status, r.body) == Refusal.TOKEN_REJECTED -> PairingWords.TOKEN_REJECTED
                    r != null && Refusal.of(r.status, r.body) == Refusal.NOT_PAIRED -> "Pair this device to send a test notification."
                    else -> "Not available (${r?.status ?: "offline"})"
                } } }, modifier = Modifier.fillMaxWidth()) { Text("Send test notification", color = t.text) }
            if (testMsg.isNotEmpty()) Text(testMsg, color = t.muted, fontSize = 13.sp)
        }
        Section("Diagnostics") {
            KV("last seq", graph.store.lastSeq.toString()); KV("reconnects", graph.engine.reconnects.toString()); KV("last error", graph.engine.lastError ?: "none")
            KV("installation", graph.settings.installationId.take(8))
        }
        // The pairing's public base URL when it gave one, else the configured address.
        val credVersion by rememberCredentialVersion(graph.credential)
        val web = remember(credVersion) { graph.webBaseUrl() }
        TextButton(onClick = { us.fatykhov.nous.companion.data.UrlOpener.open(graph.appContext, "$web/companion") }) { Text("Open web companion", color = t.accent) }
        // On the app's scope and after any pairing still running (PairingActions). The push
        // row goes FIRST, while the installation id exists and the token still works: after
        // clear() nothing could name the orphaned row, and the server would keep pushing to
        // a phone that shows the setup screen (codex P1).
        val busy = graph.pairing.state.busy
        TextButton(onClick = { graph.pairing.disconnect(onDisconnect) }, enabled = !busy) { Text("Disconnect this phone", color = if (busy) t.muted else t.crit) }
        Text("Nous Companion " + runCatching { graph.appContext.packageManager.getPackageInfo(graph.appContext.packageName, 0).versionName }.getOrNull(), color = t.muted, fontSize = 12.sp)
    }
}

/**
 * Pair this phone with a code the owner opens in the dashboard, or unpair it.
 * Paired means a token is held for the origin of the configured address.
 */
@Composable
private fun PairingSection(graph: AppGraph) {
    val t = LocalNousTheme.current
    val credVersion by rememberCredentialVersion(graph.credential)
    val paired = remember(credVersion) { graph.credential.pairedFor(graph.settings.baseUrl) }
    var code by rememberSaveable { mutableStateOf("") }
    // The work runs on the app's scope (PairingActions), so it finishes if this screen goes away.
    val work = graph.pairing.state
    val busy = work.busy
    LaunchedEffect(paired != null) { if (paired != null) code = "" }
    Section("Pairing") {
        if (paired != null) {
            KV("Status", "Paired"); KV("Paired as", paired.name)
            NousButton(onClick = { graph.pairing.unpair() }, enabled = !busy, busy = busy, modifier = Modifier.fillMaxWidth()) { Text(if (work.running == us.fatykhov.nous.companion.data.PairingActions.Op.UNPAIR) "Unpairing…" else "Unpair", color = t.crit) }
        } else {
            KV("Status", "Not paired")
            Text(PairingWords.NOT_PAIRED_HINT, color = t.muted, fontSize = 13.sp)
            OutlinedTextField(
                value = code, onValueChange = { code = it.take(20) }, label = { Text("Code from the dashboard") },
                modifier = Modifier.fillMaxWidth(), singleLine = true, colors = fieldColors(),
                keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters, autoCorrectEnabled = false, keyboardType = KeyboardType.Ascii),
            )
            NousButton(onClick = { graph.pairing.pair(code) }, enabled = !busy && code.isNotBlank(), busy = busy, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth()) {
                Text(if (work.running == us.fatykhov.nous.companion.data.PairingActions.Op.PAIR) "Pairing…" else "Pair this device", color = t.onAccent, fontWeight = FontWeight.SemiBold)
            }
        }
        if (work.note.isNotEmpty()) Text(work.note, color = if (work.isError) t.crit else t.muted, fontSize = 13.sp)
    }
}

@Composable
private fun Section(title: String, content: @Composable () -> Unit) {
    val t = LocalNousTheme.current
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(title.uppercase(), color = t.muted, fontSize = 12.sp, letterSpacing = 1.sp)
        Column(Modifier.fillMaxWidth().background(t.surface, RoundedCornerShape(12.dp)).border(1.dp, t.border, RoundedCornerShape(12.dp)).padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) { content() }
    }
}

@Composable
private fun KV(k: String, v: String) {
    val t = LocalNousTheme.current
    Row(Modifier.fillMaxWidth()) { Text(k, color = t.muted, fontSize = 14.sp, modifier = Modifier.weight(1f)); Text(v, color = t.text, fontSize = 14.sp, fontFamily = t.mono) }
}
