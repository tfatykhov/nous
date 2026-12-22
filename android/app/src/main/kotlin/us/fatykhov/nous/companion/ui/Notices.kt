package us.fatykhov.nous.companion.ui

import android.provider.Settings
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph

/** The server refused the reads for the device proof: retrying cannot help, pairing can. */
@Composable
internal fun NotPaired(refused: Refusal, openSettings: () -> Unit) {
    val t = LocalNousTheme.current
    Column(Modifier.fillMaxWidth().padding(28.dp), horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Spacer(Modifier.height(32.dp))
        Text(if (refused == Refusal.TOKEN_REJECTED) PairingWords.INBOX_UNPAIRED_TITLE else PairingWords.INBOX_NOT_PAIRED_TITLE, color = t.text, fontSize = 24.sp, fontWeight = FontWeight.Bold)
        Text(if (refused == Refusal.TOKEN_REJECTED) PairingWords.TOKEN_REJECTED else PairingWords.INBOX_NOT_PAIRED, color = t.soft, fontSize = 15.sp)
        NousButton(onClick = openSettings, kind = ButtonKind.Primary, modifier = Modifier.fillMaxWidth().height(54.dp), shape = RoundedCornerShape(14.dp)) { Text("Open Settings", color = t.onAccent, fontWeight = FontWeight.SemiBold) }
    }
}

@Composable
internal fun NotConnected(graph: AppGraph, rings: Boolean, openSettings: () -> Unit) {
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
