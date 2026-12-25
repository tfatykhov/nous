package us.fatykhov.nous.companion.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.key
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.layoutBounds
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.catalog.AppStamp
import us.fatykhov.nous.companion.ui.catalog.LocalRoom
import us.fatykhov.nous.companion.ui.catalog.appTitle
import us.fatykhov.nous.companion.ui.catalog.holdsGroups
import us.fatykhov.nous.companion.ui.catalog.pageRoom

private const val GONE = "This card is no longer live"

@Composable
fun SurfaceScreen(graph: AppGraph, id: String, onBack: () -> Unit) {
    val leave = { graph.store.forgetAnswered(); onBack() }
    BackHandler(onBack = leave)
    DisposableEffect(Unit) { onDispose { graph.store.forgetAnswered() } }   // a notification can open another card without "Back", which forgets first so that the list never draws the answer
    val s = graph.store.surfaces[id]
    val t = LocalNousTheme.current
    val host = remember(id) { SurfaceHost(graph, id) }
    val connection = graph.store.connection
    val refused = graph.engine.refused
    val answered = if (s == null) graph.store.answered[id] else null
    val news = when {
        refused != null -> "Not paired"
        answered != null -> "You answered: ${answered.answer}"
        connection == Connection.ERROR || connection == Connection.RESYNCING -> "Not connected"   // the same words while the app tries again and again: they are read out once
        s == null && connection == Connection.LIVE -> GONE
        else -> ""
    }
    WidePage(rememberShown(host) { holdsGroups(host) }) { Column(Modifier.fillMaxSize()) {
        // A card that is no app has its title inside.
        TopBar(appTitle(host).ifEmpty { "Card" }, connection, refused, leave) { AppStamp(host, news) }
        if (refused != null) {
            // Refused for the device proof: no stale card, and not "no longer live" either.
            NotPaired(refused, LocalOpenSettings.current)
        } else if (answered != null) {
            Page { AnsweredCard(answered) }
        } else if (s == null && connection == Connection.ERROR) {
            val focused = LocalWindowInfo.current.isWindowFocused
            NotConnected(graph, graph.push.noAlerts(remember(focused) { graph.push.approvalsRing() }) == null, LocalOpenSettings.current)
        } else if (s == null || connection == Connection.RESYNCING) {
            // R16/R17: absent after hydration → not-found; resyncing → nothing presented as current.
            if (connection == Connection.LIVE) Notice(GONE, "It was answered or closed, or it has expired.")
            else Page { Text("Connecting…", color = t.muted) }
        } else {
            val scroll = rememberScrollState()
            val list = rememberCardList(connection, scroll)
            Spoken(list.news)
            CompositionLocalProvider(LocalSurfaceHost provides host, LocalCardList provides list) {
                Page(Modifier.layoutBounds(list.view), gap = 12.dp, scroll = scroll) {
                    // ERROR keeps the last snapshot visible (the web does too) but says
                    // so, and ButtonView pauses actions until the stream is back.
                    if (connection == Connection.ERROR) Text("Not connected. This card may be out of date. Its buttons work again when the connection is back.", style = NousType.small, color = t.warn)
                    // A card that Nous replaces under its id starts afresh, as in the list. An app gets new data the same way and stays as it was left.
                    // It has the page to itself, so it needs no frame. Its tiles lie on the ground of the page and get the colour of a card.
                    CompositionLocalProvider(LocalNousTheme provides t.copy(surfaceHover = t.surface), LocalRoom provides pageRoom()) {
                        key(if (Shell.kindOf(id) == "micro_app") "" else s.nonce) { Render("root", null, 0, emptyList()) }
                    }
                    CardBar(graph, id, Modifier.staysInView(scroll))
                }
            }
        }
    } }
}
