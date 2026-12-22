package us.fatykhov.nous.companion.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.data.AppGraph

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
