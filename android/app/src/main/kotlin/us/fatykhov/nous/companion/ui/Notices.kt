package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.text
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph

/**
 * What came of the person's own press. A screen reader says it when it appears; for that this part is always on the screen,
 * with a size of its own even while there is nothing to say. [around] is kept free only while there is.
 */
@Composable
internal fun Outcome(text: String, color: Color, around: PaddingValues) {
    val shown = if (text.isEmpty()) Modifier.height(1.dp) else Modifier.padding(around)
    Text(text, style = NousType.small, color = color, modifier = Modifier.fillMaxWidth().then(shown).clearAndSetSemantics {
        liveRegion = LiveRegionMode.Polite
        if (text.isNotEmpty()) this.text = AnnotatedString(text)   // an empty text would be a stop for the screen reader
    })
}

/** The server refused the reads for the device proof: retrying cannot help, pairing can. */
@Composable
internal fun NotPaired(refused: Refusal, openSettings: () -> Unit) {
    val unpaired = refused == Refusal.TOKEN_REJECTED
    Notice(
        if (unpaired) PairingWords.INBOX_UNPAIRED_TITLE else PairingWords.INBOX_NOT_PAIRED_TITLE,
        if (unpaired) PairingWords.INBOX_UNPAIRED else PairingWords.INBOX_NOT_PAIRED,
        "Pair this device", LocalOpenPairing.current,
    )
}

@Composable
internal fun NotConnected(graph: AppGraph, alerts: Boolean, openSettings: () -> Unit) {
    val refused = graph.engine.refused
    if (refused != null) NotPaired(refused, openSettings)
    // Not a network problem: this build will never send plain http, so retrying cannot help.
    else if (graph.needsHttps()) Notice("Use the https address", NEEDS_HTTPS, "Open Settings", openSettings)
    else if (graph.engine.lastError == PairingWords.NOT_CHECKED) Notice(PairingWords.UNCHECKED_TITLE, PairingWords.UNCHECKED, "Try again", { graph.engine.connect() })
    else Notice(
        "Can't reach Nous",
        if (graph.engine.reached) "Nous is not answering right now. The app tries again by itself."
        else "Check that Tailscale is on, then try again." + (if (alerts) " Notifications still arrive while you're away." else ""),
        "Try again", { graph.engine.connect() },
    ) {
        val t = LocalNousTheme.current
        graph.engine.lastError?.let { Text(withoutClassName(it), style = NousType.small, color = t.muted) }
        Text("Cards aren't shown while disconnected, so nothing here is ever out of date.", style = NousType.small, color = t.muted)
    }
}

/** The name of the Java class often stands in front of what went wrong; a person has no use for it. */
internal fun withoutClassName(error: String) = error.replace(Regex("^([\\w.$]+(Exception|Error): )+"), "")
