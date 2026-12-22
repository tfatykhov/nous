package us.fatykhov.nous.companion.ui

import android.content.Intent
import android.provider.Settings
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.data.AppGraph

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
