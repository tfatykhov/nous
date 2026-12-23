package us.fatykhov.nous.companion.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.DeviceCredential
import us.fatykhov.nous.companion.data.PairingActions

/**
 * The code from the dashboard. Every phone needs one, so no button goes past this screen; Back goes to where the person
 * came from, the first time to Connect. The work runs on the app's scope (PairingActions) and finishes if this screen goes away.
 */
@Composable
fun PairScreen(graph: AppGraph, onBack: () -> Unit, onPaired: () -> Unit) {
    BackHandler(onBack = onBack)
    val paired = rememberPaired(graph) != null
    LaunchedEffect(paired) { if (paired) onPaired() }
    var code by rememberSaveable { mutableStateOf("") }
    val work = graph.pairing.state
    Column(Modifier.fillMaxSize()) {
        TopBar("Nous", onBack = onBack)
        Page(gap = 20.dp) {
            Opening("Pair this device", "The device reached Nous. Now it needs a code.", "In the dashboard, open Integrations, scroll to Devices and choose Show a code.")
            LabelledField(
                "Code from the dashboard", code, { code = it.take(20); graph.pairing.clearNote() },
                hint = "8 letters and digits, with or without the dash. The code works once, and only for 5 minutes.",
                error = if (work.isError) work.note else "", style = NousType.codeField,
                keyboard = KeyboardOptions(capitalization = KeyboardCapitalization.Characters, autoCorrectEnabled = false, keyboardType = KeyboardType.Ascii),
            )
            NousButton(onClick = { graph.pairing.pair(code) }, modifier = Modifier.fillMaxWidth(), enabled = code.isNotBlank(), kind = ButtonKind.Primary, busy = work.busy) {
                Text(if (work.running == PairingActions.Op.PAIR) "Pairing…" else "Pair this device")
            }
            Text("After that, this device shows your cards and apps, and you can answer here. To chat as well, switch on Chat with Nous for this device, also under Devices.", style = NousType.small, color = LocalNousTheme.current.muted, modifier = Modifier.padding(top = 4.dp))
        }
    }
}

/** How Connect and Pair begin: what the screen is for, then what the person needs. */
@Composable
internal fun Opening(title: String, vararg lines: String) {
    val t = LocalNousTheme.current
    Column(Modifier.padding(top = 12.dp, bottom = 4.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(title, style = NousType.headline, color = t.text, modifier = Modifier.semantics { heading() })
        for (line in lines) Text(line, style = NousType.body, color = t.text)
    }
}

/** This phone's pairing at the configured address, or null. It is a plain object Compose cannot see; every change has it read again. */
@Composable
internal fun rememberPaired(graph: AppGraph): DeviceCredential.PairedDevice? {
    val changes = remember(graph) { mutableIntStateOf(0) }
    DisposableEffect(graph) {
        val l = { changes.intValue += 1 }
        graph.credential.onChange(l)
        onDispose { graph.credential.removeListener(l) }
    }
    return remember(graph, changes.intValue) { graph.credential.pairedFor(graph.settings.baseUrl) }
}
