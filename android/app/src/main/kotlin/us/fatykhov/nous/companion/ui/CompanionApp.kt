package us.fatykhov.nous.companion.ui

import android.Manifest
import android.content.Intent
import android.os.Build
import android.provider.Settings
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Net
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.DeviceCredential
import us.fatykhov.nous.companion.push.TokenState

/** Android 16+ runtime permission for private / link-local / CGNAT addresses; a string so older compile targets need no constant. */
private const val LOCAL_NETWORK_PERMISSION = "android.permission.ACCESS_LOCAL_NETWORK"

/** Shown in the inbox and Settings when the address is plain http on a build that will not use clear text. */
const val NEEDS_HTTPS = "This app needs the https address of Nous. Disconnect, then connect again with the https address."

/** Opens Settings from anywhere in the tree (a refused tap offers it); a no-op where no shell provides it. */
val LocalOpenSettings = staticCompositionLocalOf<() -> Unit> { {} }

sealed interface Route {
    data object Inbox : Route
    data object Settings : Route
    data class Surface(val id: String) : Route
}

@Composable
fun CompanionApp(graph: AppGraph, route: Route, navigate: (Route) -> Unit) {
    val t = Themes.nousDefault
    // `settings.configured` is a plain file-backed property, invisible to Compose: after a
    // successful Connect the base URL was saved but nothing recomposed, so the Connect screen
    // stayed (on-device report). This state is what flips the shell.
    var configured by remember { mutableStateOf(graph.settings.configured) }
    // A Disconnect finishes on the app's scope, possibly after this screen was rebuilt
    // (a change to dark mode): read the settings again whenever that work changes state.
    val pairingWork = graph.pairing.state
    LaunchedEffect(pairingWork) { if (configured && !graph.settings.configured) { configured = false; navigate(Route.Inbox) } }
    NousThemed(t) {
        CompositionLocalProvider(LocalOpenSettings provides { navigate(Route.Settings) }) {
            // The emulator checks find a part by its test tag, which uiautomator sees only as a resource id. A dialog is a window of its own and sets this again.
            Box(Modifier.fillMaxSize().background(t.bg).safeDrawingPadding().semantics { testTagsAsResourceId = true }) {
                if (!configured) ConnectScreen(graph) { configured = true; navigate(Route.Inbox) }
                else when (route) {
                    Route.Inbox -> InboxScreen(graph, navigate)
                    Route.Settings -> SettingsScreen(graph, onDisconnect = { configured = false; navigate(Route.Inbox) }) { navigate(Route.Inbox) }
                    is Route.Surface -> key(route.id) { SurfaceScreen(graph, route.id) { navigate(Route.Inbox) } }
                }
            }
        }
    }
}

/** A refused action's sentence and, when pairing is the remedy, a way to Settings beside it. */
@Composable
fun ActionError(message: String, refusal: Refusal?) {
    val t = LocalNousTheme.current
    Text(message, color = t.crit, fontSize = 12.sp)
    if (refusal != null) TextButton(onClick = LocalOpenSettings.current, contentPadding = PaddingValues(0.dp)) { Text("Open Settings", color = t.accent, fontSize = 12.sp) }
}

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

// ------------------------------------------------------------- Connect

/** Material's default field colours are for ITS scheme; on the Nous ground the typed text was near-invisible. */
@Composable
fun fieldColors(): androidx.compose.material3.TextFieldColors {
    val t = LocalNousTheme.current
    return androidx.compose.material3.OutlinedTextFieldDefaults.colors(
        focusedTextColor = t.text, unfocusedTextColor = t.text, disabledTextColor = t.muted,
        cursorColor = t.accent,
        focusedBorderColor = t.accent, unfocusedBorderColor = t.border,
        focusedLabelColor = t.accent, unfocusedLabelColor = t.muted,
        focusedPlaceholderColor = t.muted, unfocusedPlaceholderColor = t.muted,
        focusedContainerColor = t.surface, unfocusedContainerColor = t.surface,
    )
}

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

// --------------------------------------------------------------- Inbox

@Composable
fun InboxScreen(graph: AppGraph, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    val feed = graph.store.ordered()
    val conn = graph.store.connection
    // Notification reconcile moved to ForegroundLifecycle (store-driven, every hydration).
    val closeAll = remember { Shell.CloseAll { System.currentTimeMillis() } }
    var closeAllArmed by remember { mutableStateOf(false) }
    // Disarm on a timer; the getter alone never recomposed, so "sure?" could stay up indefinitely (codex P2).
    LaunchedEffect(closeAllArmed) { if (closeAllArmed) { delay(Shell.CLOSE_ALL_ARM_MS); closeAllArmed = false; closeAll.disarm() } }
    Column(Modifier.fillMaxSize()) {
        Row(Modifier.fillMaxWidth().padding(horizontal = 20.dp, vertical = 12.dp), verticalAlignment = Alignment.CenterVertically) {
            Text("Nous", color = t.text, fontSize = 22.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
            ConnectionPill(conn, graph.engine.refused)
            Spacer(Modifier.width(8.dp))
            TextButton(onClick = { navigate(Route.Settings) }) { Text("Settings", color = t.accent) }
        }
        // Read again whenever the window gets the focus back: the owner may come from the system's notification settings.
        val focused = LocalWindowInfo.current.isWindowFocused
        val rings = remember(focused) { graph.push.approvalsRing() }
        if (!rings) {
            val context = LocalContext.current
            Column(Modifier.fillMaxWidth().padding(horizontal = 20.dp)) {
                Text("This phone won't alert you to approvals: notifications are off or silent.", color = t.warn, fontSize = 13.sp)
                TextButton(onClick = { context.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)) }, contentPadding = PaddingValues(0.dp)) { Text("Open notification settings", color = t.accent, fontSize = 13.sp) }
            }
        }
        if (conn == Connection.ERROR) NotConnected(graph, rings) { navigate(Route.Settings) } else Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            if (feed.isEmpty()) Text(if (conn == Connection.LIVE) "Nothing needs you right now. Surfaces Nous pushes — escalations, action reviews, triage — appear here." else "Connecting…", color = t.muted, fontSize = 15.sp, modifier = Modifier.padding(top = 24.dp))
            val micro = feed.filter { Shell.kindOf(it.surfaceId) == "micro_app" }
            for (s in feed) SurfaceRow(graph, s) { navigate(Route.Surface(s.surfaceId)) }
            if (micro.size >= 2) NousButton(onClick = {
                val ids = closeAll.tap(micro.map { it.surfaceId })
                closeAllArmed = ids == null
                // One launch per app, on the app's scope: every request is made in this tap, and leaving the list stops none of them.
                ids?.forEach { id -> if (graph.store.surfaces.containsKey(id)) graph.mainScope.launch { graph.engine.postAction(id, "app.close", "footer", JsonObject(emptyMap())) } }
            }, enabled = conn == Connection.LIVE, modifier = Modifier.fillMaxWidth()) {
                Text(if (closeAllArmed && closeAll.armed) "sure? close ${closeAll.armedIds.size} apps" else "close all apps (${micro.size})", color = t.accent)
            }
            Spacer(Modifier.height(24.dp))
        }
    }
}

@Composable
private fun ConnectionPill(conn: Connection, refused: Refusal?) {
    val t = LocalNousTheme.current
    val (label, color) = if (conn == Connection.ERROR && refused != null) "Not paired" to t.warn else when (conn) {
        Connection.LIVE -> "Live" to t.ok; Connection.CONNECTING -> "Connecting" to t.muted
        Connection.RESYNCING -> "Resyncing" to t.warn; Connection.ERROR -> "Not connected" to t.crit
    }
    Text(label, color = color, fontSize = 13.sp, fontWeight = FontWeight.SemiBold,
        modifier = Modifier.border(1.dp, color, RoundedCornerShape(999.dp)).padding(horizontal = 10.dp, vertical = 4.dp))
}

@Composable
private fun SurfaceRow(graph: AppGraph, s: SurfaceState, onOpen: () -> Unit) {
    val t = LocalNousTheme.current
    val kind = Shell.kindOf(s.surfaceId)
    val label = Shell.chipLabel(s, graph.functions)
    val title = s.title.ifEmpty { Shell.chipTooltip(s, graph.functions) }
    Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(14.dp)).background(t.surface, RoundedCornerShape(14.dp)).border(1.dp, if (s.priority >= 2) t.warn.copy(alpha = 0.6f) else t.border, RoundedCornerShape(14.dp)).clickable(onClickLabel = "open", role = androidx.compose.ui.semantics.Role.Button, onClick = onOpen).padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, color = if (s.priority >= 2) t.warn else t.soft, fontSize = 12.sp, fontWeight = FontWeight.SemiBold,
                modifier = Modifier.background(t.surfaceHover, RoundedCornerShape(6.dp)).padding(horizontal = 8.dp, vertical = 3.dp))
            if (s.priority >= 2) Text("needs you", color = t.warn, fontSize = 12.sp)
            Spacer(Modifier.weight(1f))
            Text("›", color = t.muted, fontSize = 18.sp)
        }
        Text(title, color = t.text, fontSize = 16.sp, fontWeight = FontWeight.SemiBold)
        Text(kind, color = t.muted, fontSize = 12.sp)
    }
}

/** The server refused the reads for the device proof: retrying cannot help, pairing can. */
@Composable
private fun NotPaired(refused: Refusal, openSettings: () -> Unit) {
    val t = LocalNousTheme.current
    Column(Modifier.fillMaxWidth().padding(28.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Spacer(Modifier.height(32.dp))
        Text(if (refused == Refusal.TOKEN_REJECTED) PairingWords.INBOX_UNPAIRED_TITLE else PairingWords.INBOX_NOT_PAIRED_TITLE, color = t.text, fontSize = 24.sp, fontWeight = FontWeight.Bold)
        Text(if (refused == Refusal.TOKEN_REJECTED) PairingWords.TOKEN_REJECTED else PairingWords.INBOX_NOT_PAIRED, color = t.soft, fontSize = 15.sp)
        NousButton(onClick = openSettings, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth().height(54.dp), shape = RoundedCornerShape(14.dp)) { Text("Open Settings", color = t.onAccent, fontWeight = FontWeight.SemiBold) }
    }
}

@Composable
private fun NotConnected(graph: AppGraph, rings: Boolean, openSettings: () -> Unit) {
    val t = LocalNousTheme.current
    graph.engine.refused?.let { NotPaired(it, openSettings); return }
    if (graph.needsHttps()) {
        // Not a network problem: this build will never send plain http, so retrying cannot help.
        Column(Modifier.fillMaxWidth().padding(28.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp)) {
            Spacer(Modifier.height(32.dp))
            Text("Use the https address", color = t.text, fontSize = 24.sp, fontWeight = FontWeight.Bold)
            Text(NEEDS_HTTPS, color = t.soft, fontSize = 15.sp)
            NousButton(onClick = openSettings, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth().height(54.dp), shape = RoundedCornerShape(14.dp)) { Text("Open Settings", color = t.onAccent, fontWeight = FontWeight.SemiBold) }
        }
        return
    }
    Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(28.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Spacer(Modifier.height(32.dp))
        Text("Can't reach Nous", color = t.text, fontSize = 24.sp, fontWeight = FontWeight.Bold)
        Text("This phone isn't on your tailnet. Turn on Tailscale, then try again." + (if (rings) " Notifications still arrive while you're away." else ""), color = t.soft, fontSize = 15.sp)
        NousButton(onClick = { graph.engine.connect() }, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth().height(54.dp), shape = RoundedCornerShape(14.dp)) { Text("Retry", color = t.onAccent, fontWeight = FontWeight.SemiBold) }
        graph.engine.lastError?.let { Text(it, color = t.muted, fontSize = 12.sp) }
        Text("Cards aren't shown while disconnected, so nothing here is ever out of date.", color = t.muted, fontSize = 13.sp)
    }
}

// ------------------------------------------------------------- Surface

@Composable
fun SurfaceScreen(graph: AppGraph, id: String, onBack: () -> Unit) {
    BackHandler(onBack = onBack)
    val s = graph.store.surfaces[id]
    val theme = Themes.byId(s?.theme)
    NousThemed(theme) {
        val t = LocalNousTheme.current
        Column(Modifier.fillMaxSize().background(t.bg)) {
            Row(Modifier.fillMaxWidth().padding(4.dp), verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = onBack) { Text("← Inbox", color = t.text) }
                Spacer(Modifier.weight(1f))
                Text(s?.let { Shell.chipLabel(it, graph.functions) } ?: "", color = t.muted, fontSize = 13.sp)
                Spacer(Modifier.width(12.dp))
            }
            val refused = graph.engine.refused
            if (refused != null) {
                // Refused for the device proof: no stale card, and not "no longer live" either.
                NotPaired(refused, LocalOpenSettings.current)
            } else if (s == null && graph.store.connection == Connection.ERROR) {
                val focused = LocalWindowInfo.current.isWindowFocused
                NotConnected(graph, remember(focused) { graph.push.approvalsRing() }, LocalOpenSettings.current)
            } else if (s == null || graph.store.connection == Connection.RESYNCING) {
                // R16/R17: absent after hydration → not-found; resyncing → nothing presented as current.
                Column(Modifier.fillMaxWidth().padding(28.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Spacer(Modifier.height(48.dp))
                    if (graph.store.connection == Connection.RESYNCING || graph.store.connection == Connection.CONNECTING) Text("Connecting…", color = t.muted)
                    else {
                        Text("This card is no longer live", color = t.text, fontSize = 22.sp, fontWeight = FontWeight.Bold)
                        Text("Surface not found — it may have resolved or expired.", color = t.soft, fontSize = 15.sp)
                    }
                }
            } else {
                val host = remember(id) { SurfaceHost(graph, id) }
                androidx.compose.runtime.CompositionLocalProvider(LocalSurfaceHost provides host) {
                    Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(16.dp)) {
                        // ERROR keeps the last snapshot visible (the web does too) but says
                        // so, and ButtonView pauses actions until the stream is back.
                        if (graph.store.connection == Connection.ERROR) Text("Not connected — this card may be out of date. Actions resume when the connection is back.", color = t.warn, fontSize = 13.sp, modifier = Modifier.padding(bottom = 12.dp))
                        Render("root", null, 0, emptyList())
                        Spacer(Modifier.height(32.dp))
                    }
                }
            }
        }
    }
}

// ------------------------------------------------------------ Settings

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
