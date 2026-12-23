package us.fatykhov.nous.companion.ui

import android.provider.Settings
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import java.time.ZoneId

/** Shown in the inbox and Settings when the address is plain http on a build that will not use clear text. */
const val NEEDS_HTTPS = "This app needs the https address of Nous. Remove this phone, then connect again with the https address."

/** Opens Settings from anywhere in the tree (a refused tap offers it); a no-op where no shell provides it. */
val LocalOpenSettings = staticCompositionLocalOf<() -> Unit> { {} }

/** Opens the Pair screen from wherever Nous refused this phone; a no-op where no shell provides it. */
val LocalOpenPairing = staticCompositionLocalOf<() -> Unit> { {} }

sealed interface Route {
    data object Inbox : Route
    data object Settings : Route
    data class Surface(val id: String) : Route
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun CompanionApp(graph: AppGraph, route: Route, navigate: (Route) -> Unit) {
    val t = if (isSystemInDarkTheme()) Themes.night else Themes.day
    // `settings.configured` is a plain file-backed property, invisible to Compose: after a
    // successful Connect the base URL was saved but nothing recomposed, so the Connect screen
    // stayed (on-device report). This state is what flips the shell. True once the first
    // connection is over, pairing included; saved, so that a rebuilt screen skips neither.
    var configured by rememberSaveable { mutableStateOf(graph.settings.configured) }
    // The Pair screen covers whatever opened it, and Back uncovers that: Connect the first time.
    var pairing by rememberSaveable { mutableStateOf(false) }
    val openPairing = { graph.pairing.clearNote(); pairing = true }
    // A Disconnect finishes on the app's scope, possibly after this screen was rebuilt
    // (a change to dark mode): read the settings again whenever that work changes state.
    val pairingWork = graph.pairing.state
    LaunchedEffect(pairingWork) { if ((configured || pairing) && !graph.settings.configured) { configured = false; pairing = false; navigate(Route.Inbox) } }
    // A phone travels while the app's process lives on: read on every return and twice a minute, like the age of an open app.
    val life = LocalLifecycleOwner.current
    val zone by produceState(ZoneId.systemDefault(), life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { while (true) { value = ZoneId.systemDefault(); delay(30_000) } } }
    NousThemed(t) {
        CompositionLocalProvider(LocalOpenSettings provides { navigate(Route.Settings) }, LocalOpenPairing provides openPairing, LocalZone provides zone) {
            // The emulator checks find a part by its test tag, which uiautomator sees only as a resource id. A dialog is a window of its own and sets this again.
            Column(Modifier.fillMaxSize().background(t.bg).semantics { testTagsAsResourceId = true }) {
                val bar = configured && !pairing && route !is Route.Surface && !WindowInsets.isImeVisible   // the keyboard needs the room more
                Box(Modifier.weight(1f).then(if (bar) Modifier.consumeWindowInsets(WindowInsets.navigationBars.only(WindowInsetsSides.Bottom)) else Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom)))) {
                    if (pairing) PairScreen(graph, onBack = { pairing = false }) { pairing = false; configured = true }
                    else if (!configured) ConnectScreen(graph) { navigate(Route.Inbox); openPairing() }
                    else when (route) {
                        Route.Inbox -> InboxScreen(graph, navigate)
                        Route.Settings -> SettingsScreen(graph, onDisconnect = { configured = false; navigate(Route.Inbox) }) { navigate(Route.Inbox) }
                        is Route.Surface -> key(route.id) { SurfaceScreen(graph, route.id) { navigate(Route.Inbox) } }
                    }
                }
                if (bar) BottomBar(route, graph.store.ordered().count(::needsYou), navigate)
            }
        }
    }
}

/** A refused action's sentence and, when pairing is the remedy, the way to it. */
@Composable
fun ActionError(message: String, refusal: Refusal?) {
    val t = LocalNousTheme.current
    Text(message, style = NousType.small, color = t.crit)
    if (refusal != null) NousButton(onClick = LocalOpenPairing.current) { Text("Pair this phone") }
}

/** Material's default field colours are for ITS scheme; on the Nous ground the typed text was near-invisible. */
@Composable
fun fieldColors(): androidx.compose.material3.TextFieldColors {
    val t = LocalNousTheme.current
    return androidx.compose.material3.OutlinedTextFieldDefaults.colors(
        focusedTextColor = t.text, unfocusedTextColor = t.text, disabledTextColor = t.muted,
        cursorColor = t.accent,
        focusedBorderColor = t.accent, unfocusedBorderColor = t.field,
        focusedLabelColor = t.accent, unfocusedLabelColor = t.muted,
        focusedPlaceholderColor = t.muted, unfocusedPlaceholderColor = t.muted,
        focusedContainerColor = t.surface, unfocusedContainerColor = t.surface,
    )
}
