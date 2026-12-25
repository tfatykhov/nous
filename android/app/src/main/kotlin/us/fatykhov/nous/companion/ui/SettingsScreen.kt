package us.fatykhov.nous.companion.ui

import android.content.Intent
import android.provider.Settings
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import us.fatykhov.nous.companion.appVersion
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Appearance
import us.fatykhov.nous.companion.data.PairingActions
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.lastCrash
import us.fatykhov.nous.companion.push.NoAlerts
import us.fatykhov.nous.companion.push.TokenState
import us.fatykhov.nous.companion.ui.catalog.Choice

/** This phone, what it may do, and its notifications. What only helps to find a fault is behind "Connection details". */
@Composable
fun SettingsScreen(graph: AppGraph, onDisconnect: () -> Unit = {}, onBack: () -> Unit) {
    var details by rememberSaveable { mutableStateOf(false) }
    var licences by rememberSaveable { mutableStateOf(false) }
    if (details) ConnectionDetails(graph) { details = false } else if (licences) Licences(graph) { licences = false } else {
        BackHandler(onBack = onBack)
        Column(Modifier.fillMaxSize()) {
            TopBar("Settings", graph.store.connection, graph.engine.refused)
            Page {
                ThisPhone(graph)
                MayDo(graph)
                Notifications(graph)
                Look(graph)
                if (roomFor() == WindowLayout.TWO_PANES) SideBySide(graph)
                val large = largeText()
                val padding = PaddingValues(horizontal = 8.dp, vertical = 14.dp)
                FlowRow(Modifier.fillMaxWidth().padding(top = 12.dp), Arrangement.spacedBy(8.dp), Arrangement.spacedBy(8.dp)) {
                    NousButton(onClick = { details = true }, modifier = if (large) Modifier.fillMaxWidth() else Modifier.weight(0.9f), contentPadding = padding) { Text("Connection details") }
                    // The pairing's public base URL when it gave one, else the configured address.
                    NousButton(onClick = { UrlOpener.open(graph.appContext, "${graph.webBaseUrl()}/companion") }, modifier = if (large) Modifier.fillMaxWidth() else Modifier.weight(1.1f), contentPadding = padding) { Text("Open web companion") }
                }
                NousButton(onClick = { licences = true }, modifier = Modifier.fillMaxWidth(), kind = ButtonKind.Borderless) { Text("Licences") }
                Text(
                    "Version " + graph.appContext.appVersion(),
                    style = NousType.small, color = LocalNousTheme.current.muted, textAlign = TextAlign.Center, modifier = Modifier.fillMaxWidth(),
                )
                RemoveThisDevice(graph, onDisconnect)
            }
        }
    }
}

/** From here on a button is as wide as its card, so that buttons stand one under another. */
@Composable
private fun largeText() = LocalDensity.current.fontScale >= 1.5f

@Composable
private fun ThisPhone(graph: AppGraph) {
    GroupHeading("This device")
    NousCard(padding = PaddingValues(horizontal = 16.dp, vertical = 4.dp), gap = 0.dp) {
        ValueRow("Name", rememberPaired(graph)?.name ?: graph.settings.deviceName)
        Hairline()
        ValueRow("Address of Nous", graph.settings.baseUrl.removePrefix("https://"))
        if (graph.needsHttps()) { Hairline(); Text(NEEDS_HTTPS, style = NousType.small, color = LocalNousTheme.current.crit, modifier = Modifier.padding(vertical = 12.dp)) }
    }
}

/** The last thing on the page, and quiet: red words without a fill. */
@Composable
private fun RemoveThisDevice(graph: AppGraph, onDisconnect: () -> Unit) {
    val work = graph.pairing.state
    var asking by remember { mutableStateOf(false) }
    val unsent = rememberShown(graph) { graph.chat.run { draft.isNotBlank() || entries.any { !it.accepted } } }
    NousCard(Modifier.padding(top = 12.dp), padding = PaddingValues(4.dp), gap = 0.dp) {
        NousButton(onClick = { asking = true }, modifier = Modifier.fillMaxWidth(), enabled = !work.busy, kind = ButtonKind.Borderless, busy = work.running == PairingActions.Op.DISCONNECT) {
            Text(if (work.running == PairingActions.Op.DISCONNECT) "Removing…" else "Remove this device", color = LocalNousTheme.current.crit)
        }
    }
    // The work is on the app's scope and after any pairing still running (PairingActions). The push
    // row goes FIRST, while the installation id exists and the token still works: after
    // clear() nothing could name the orphaned row, and the server would keep pushing to
    // a phone that shows the setup screen (codex P1).
    if (asking) AskFirst(
        "Remove this device from Nous?", "Cards and chat stop here, and the device forgets the address." + (if (unsent) " What you have not sent is deleted." else "") + " To come back, you need the address and a new code from the dashboard.",
        confirm = "Remove", keep = "Keep it", onConfirm = { asking = false; graph.pairing.disconnect(onDisconnect) }, onDismiss = { asking = false },
    )
}

/** A token is held for the origin of the configured address, and Nous has not refused it. */
@Composable
private fun mayAnswer(graph: AppGraph) = rememberPaired(graph) != null && graph.engine.refused == null

@Composable
private fun MayDo(graph: AppGraph) {
    val refused = graph.engine.refused
    val allowed = mayAnswer(graph)
    GroupHeading("What this device may do", Modifier.padding(top = 12.dp))
    NousCard(padding = PaddingValues(start = 16.dp, top = 4.dp, end = 16.dp, bottom = if (allowed) 4.dp else 16.dp), gap = 0.dp) {
        ValueRow("Answer cards") { Pill(if (allowed) "Allowed" else "Not allowed", if (allowed) PillTone.Ok else PillTone.Warn) }
        Hairline()
        val chat = rememberShown(graph) { graph.chat.state }   // what its last answer said
        ValueRow("Chat with Nous") {
            when {
                !allowed || chat == ChatState.NOT_ALLOWED -> Pill("Not allowed", PillTone.Warn)
                chat == ChatState.LIVE -> Pill("Allowed", PillTone.Ok)
                chat == ChatState.OFF || chat == ChatState.NO_CHAT -> Pill("Off")
                else -> Pill("Not known yet")
            }
        }
        Hairline()
        if (allowed) Text("You switch chat on or off in the dashboard: open Integrations, scroll to Devices.", style = NousType.small, color = LocalNousTheme.current.muted, modifier = Modifier.padding(vertical = 12.dp))
        else {
            Text(if (refused == Refusal.TOKEN_REJECTED) PairingWords.TOKEN_REJECTED else PairingWords.NOT_PAIRED, style = NousType.small, color = LocalNousTheme.current.text, modifier = Modifier.padding(vertical = 12.dp))
            NousButton(onClick = LocalOpenPairing.current, modifier = Modifier.fillMaxWidth(), kind = ButtonKind.Primary) { Text("Pair this device") }
        }
    }
}

@Composable
private fun Notifications(graph: AppGraph) {
    val t = LocalNousTheme.current
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    // Asked again when the window gets the focus back: the answer changes in the system's settings.
    val focused = LocalWindowInfo.current.isWindowFocused
    val allowed = remember(focused) { graph.push.notificationsEnabled() }
    val rings = remember(focused) { graph.push.approvalsRing() }
    val why = if (rings && !mayAnswer(graph)) NoAlerts.NOT_PAIRED else graph.push.noAlerts(rings)
    var sending by remember { mutableStateOf(false) }
    var result by remember { mutableStateOf("") }
    val openAndroids = { context.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)) }
    val large = largeText()
    val wide = if (large) Modifier.fillMaxWidth() else Modifier
    val edge = if (large) 16.dp else 12.dp   // nearer to a button that stands at the right
    GroupHeading("Notifications", Modifier.padding(top = 12.dp))
    NousCard(padding = PaddingValues(start = 16.dp, top = 12.dp, end = edge, bottom = edge), gap = 0.dp) {
        FlowRow(Modifier.fillMaxWidth(), Arrangement.SpaceBetween, Arrangement.spacedBy(8.dp), itemVerticalAlignment = Alignment.CenterVertically) {
            Text(
                when (why) {
                    NoAlerts.BLOCKED ->
                        if (allowed) "Approvals are off or silent in Android's settings." else "Off, because Android blocks them. Allow notifications for Nous in Android's settings."
                    NoAlerts.NOT_PAIRED -> "Off, because this device is not paired."   // the way to pair stands right above
                    NoAlerts.NOT_SENT -> "Off, because Nous cannot send them right now."
                    null -> "On when Nous needs you"
                },
                style = NousType.row, color = t.text, modifier = Modifier.padding(end = 12.dp),
            )
            if (why == null || why == NoAlerts.NOT_SENT) NousButton(onClick = { sending = true; result = ""; scope.launch { result = sendTest(graph); sending = false } }, modifier = wide, busy = sending) {
                if (why == null) Text("Send a test", Modifier.semantics { contentDescription = "Send a test notification" }) else Text("Check again")
            }
            if (!rings) NousButton(onClick = openAndroids, modifier = wide) { Text("Open notification settings") }
        }
        if (rings) FlowRow(Modifier.fillMaxWidth(), Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
            Text("Android decides what makes a sound and what the locked screen shows.", style = NousType.small, color = t.muted, modifier = Modifier.padding(end = 12.dp))
            NousButton(onClick = openAndroids, kind = ButtonKind.Borderless, contentPadding = PaddingValues(0.dp)) { Text("Open notification settings") }
        }
        Outcome(if (why == null && result == STILL_OFF) "" else result, t.muted, PaddingValues(top = 12.dp))
    }
}

@Composable
private fun Look(graph: AppGraph) {
    GroupHeading("Appearance", Modifier.padding(top = 12.dp))
    NousCard(Modifier.selectableGroup(), padding = PaddingValues(horizontal = 16.dp, vertical = 4.dp), gap = 0.dp) {
        for (look in Appearance.entries) Choice(look.label, graph.settings.appearance == look, single = true) { graph.settings.appearance = look }
    }
}

/** The whole row is pressed, and is one stop for a screen reader. */
@Composable
private fun SideBySide(graph: AppGraph) {
    val t = LocalNousTheme.current
    val on = graph.settings.sideBySide
    GroupHeading("Screen", Modifier.padding(top = 12.dp))
    NousCard(padding = PaddingValues(0.dp), gap = 0.dp) {
        Row(
            Modifier.fillMaxWidth().toggleable(on, role = Role.Switch) { graph.settings.sideBySide = it }.padding(horizontal = 16.dp, vertical = 12.dp),
            Arrangement.spacedBy(16.dp), Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f)) {
                Text("Chat and cards side by side", style = NousType.row, color = t.text)
                Text("The chat stays at the left and cards open beside it.", style = NousType.small, color = t.muted)
            }
            Switch(on, onCheckedChange = null)
        }
    }
}

private const val STILL_OFF = "Nous still cannot send them."

/** Asks Nous for its settings anew and then for a test notification; the sentence says what came of it. */
private suspend fun sendTest(graph: AppGraph): String {
    graph.push.refreshConfig()
    // When alerts did not come, the new registration has to end before a test can arrive.
    if (graph.settings.firebaseOptions != null) withTimeoutOrNull(5_000) { snapshotFlow { graph.push.noAlerts(rings = true) }.first { it == null } }
    val r = runCatching { graph.http.postJson("/a2ui/push/test", """{"installation_id":"${graph.settings.installationId}"}""") }.getOrNull()
    return when {
        r == null -> "Not sent: no connection to Nous."
        r.ok -> "Test sent ${Words.time(System.currentTimeMillis())}."
        Refusal.of(r.status, r.body) != null -> "Not sent: this device is not paired."
        graph.push.noAlerts(rings = true) != null -> STILL_OFF
        else -> "Not sent: Nous could not send it. Try again later."
    }
}

/** The licence of the letters has to come with them. */
@Composable
private fun Licences(graph: AppGraph, onBack: () -> Unit) {
    BackHandler(onBack = onBack)
    val text = remember { graph.appContext.assets.open("licenses/OFL.txt").bufferedReader().use { it.readText() } }
    Column(Modifier.fillMaxSize()) {
        TopBar("Licences", graph.store.connection, graph.engine.refused, onBack)
        Page { Text(text, style = NousType.small, color = LocalNousTheme.current.text) }
    }
}

@Composable
private fun ConnectionDetails(graph: AppGraph, onBack: () -> Unit) {
    BackHandler(onBack = onBack)
    val focused = LocalWindowInfo.current.isWindowFocused
    Column(Modifier.fillMaxSize()) {
        TopBar("Connection details", graph.store.connection, graph.engine.refused, onBack)
        Page {
            GroupHeading("Connection")
            Rows(
                "Last problem" to (graph.engine.lastError?.let(::withoutClassName) ?: "None"),
                "Reconnects since the app started" to "${graph.engine.reconnects}",
                "Number of the newest update" to "${graph.store.lastSeq}",
                "Installation" to graph.settings.installationId.take(8),
            )
            GroupHeading("Notifications", Modifier.padding(top = 12.dp))
            Rows(
                "Allowed by Android" to yesNo(remember(focused) { graph.push.notificationsEnabled() }),
                "Approvals make a sound" to yesNo(remember(focused) { graph.push.approvalsRing() }),
                "Service" to graph.push.status,
                "Registered" to (TokenState.registeredAt?.let(Words::time) ?: "Not since the app started"),
                "Last problem" to (TokenState.lastError ?: "None"),
            )
            LastCrash()
        }
    }
}

/** Nothing sends a crash by itself: the person does, to whom they choose. */
@Composable
private fun LastCrash() {
    val t = LocalNousTheme.current
    val context = LocalContext.current
    val report = remember { runCatching { lastCrash(context).readText() }.getOrNull() } ?: return
    GroupHeading("Last crash", Modifier.padding(top = 12.dp))
    NousCard(gap = 8.dp) {
        Text(report, style = NousType.small, color = t.text, modifier = Modifier.heightIn(max = 240.dp).verticalScroll(rememberScrollState()))
        Text("The report can quote text from a card or the chat. You choose who gets it.", style = NousType.small, color = t.muted)
        NousButton(
            onClick = { context.startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, report), null)) },
            modifier = if (largeText()) Modifier.fillMaxWidth() else Modifier,
        ) { Text("Send", Modifier.semantics { contentDescription = "Send the last crash" }) }
    }
}

private fun yesNo(value: Boolean) = if (value) "Yes" else "No"

@Composable
private fun Rows(vararg rows: Pair<String, String>) = NousCard(padding = PaddingValues(horizontal = 16.dp, vertical = 4.dp), gap = 0.dp) {
    rows.forEachIndexed { i, (name, value) -> if (i > 0) Hairline(); ValueRow(name, value) }
}
