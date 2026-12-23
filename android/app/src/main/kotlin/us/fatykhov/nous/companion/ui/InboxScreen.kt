package us.fatykhov.nous.companion.ui

import android.content.Intent
import android.provider.Settings
import androidx.compose.foundation.clickable
import androidx.compose.foundation.focusable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.input.InputMode
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalInputModeManager
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Pointer
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.data.AppGraph

/** What the buttons of a card know about the list they stand in. An open card stands alone and has none. */
internal class CardList {
    /** What the last press did. The list says it in one place, because a place inside a card can be off the screen, and then it stays silent. */
    var news by mutableStateOf("")
}

internal val LocalCardList = staticCompositionLocalOf<CardList?> { null }

/** Speaks when its words come. For that it is on the screen from the start, with a size, and it is no stop while it has nothing to say. */
@Composable
internal fun Spoken(words: String) = Box(Modifier.size(1.dp).clearAndSetSemantics { liveRegion = LiveRegionMode.Polite; if (words.isNotEmpty()) contentDescription = words })

@Composable
fun InboxScreen(graph: AppGraph, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    val conn = graph.store.connection
    val (whole, rest) = graph.store.ordered().partition { it.priority >= 2 }
    val (apps, others) = rest.partition { Shell.kindOf(it.surfaceId) == "micro_app" }
    val answered = graph.store.answered
    DisposableEffect(Unit) { onDispose { graph.store.forgetAnswered() } }
    val list = remember { CardList() }
    // While this screen is open a card keeps its place and a new one comes last, so that nothing slides under a finger.
    val places = remember { LinkedHashSet<String>() }
    places += answered.keys   // also one whose reply came after the person had left
    places += whole.map { it.surfaceId }
    // Notification reconcile moved to ForegroundLifecycle (store-driven, every hydration).
    val closeAll = remember { Shell.CloseAll { System.currentTimeMillis() } }
    var closeAllArmed by remember { mutableStateOf(false) }
    // Disarm on a timer; the getter alone never recomposed, so "sure?" could stay up indefinitely (codex P2).
    LaunchedEffect(closeAllArmed) { if (closeAllArmed) { delay(Shell.CLOSE_ALL_ARM_MS); closeAllArmed = false; closeAll.disarm() } }
    Column(Modifier.fillMaxSize()) {
        TopBar("Cards", conn, graph.engine.refused)
        Spoken(list.news)
        // Read again whenever the window gets the focus back: the owner may come from the system's notification settings.
        val focused = LocalWindowInfo.current.isWindowFocused
        val rings = remember(focused) { graph.push.approvalsRing() }
        if (conn == Connection.ERROR) {
            if (!rings) WontRing(Modifier.padding(start = Dimens.edge, end = Dimens.edge, top = Dimens.edge))
            NotConnected(graph, rings) { navigate(Route.Settings) }
        } else Page(gap = 16.dp) {
            if (!rings) WontRing()
            if (whole.isNotEmpty() || answered.isNotEmpty()) Group("Needs you") {
                CompositionLocalProvider(LocalCardList provides list) {
                    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                        for (id in places) key(id) {
                            val answer = answered[id]
                            if (answer != null) AnsweredHere(answer) else whole.firstOrNull { it.surfaceId == id }?.let { NousCard { WholeCard(graph, id, it.nonce) } }
                        }
                    }
                }
            }
            if (others.isNotEmpty()) Group("Also from Nous") { Rows(graph, others) { navigate(Route.Surface(it)) } }
            if (apps.isNotEmpty()) Group("Apps") {
                Rows(graph, apps) { navigate(Route.Surface(it)) }
                if (apps.size >= 2) NousButton(onClick = {
                    val ids = closeAll.tap(apps.map { it.surfaceId })
                    closeAllArmed = ids == null
                    // One launch per app, on the app's scope: every request is made in this tap, and leaving the list stops none of them.
                    ids?.forEach { id -> if (graph.store.surfaces.containsKey(id)) graph.mainScope.launch { graph.engine.postAction(id, "app.close", "footer", JsonObject(emptyMap())) } }
                }, enabled = conn == Connection.LIVE, modifier = Modifier.fillMaxWidth()) {
                    Text(if (closeAllArmed && closeAll.armed) "sure? close ${closeAll.armedIds.size} apps" else "close all apps (${apps.size})")
                }
            }
            if (whole.isEmpty() && rest.isEmpty() && answered.isEmpty()) Text(
                if (conn == Connection.LIVE) "Nothing needs you right now. When Nous has a question, a decision for you or an app, it appears here." else "Connecting…",
                style = NousType.body, color = t.muted,
            )
        }
    }
}

@Composable
private fun WontRing(modifier: Modifier = Modifier) = Column(modifier) {
    val context = LocalContext.current
    Text("This phone won't alert you to approvals: notifications are off or silent.", style = NousType.small, color = LocalNousTheme.current.warn)
    NousButton(
        onClick = { context.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)) },
        kind = ButtonKind.Borderless, contentPadding = PaddingValues(0.dp),
    ) { Text("Open notification settings") }
}

@Composable
private fun Group(name: String, cards: @Composable ColumnScope.() -> Unit) = Column(verticalArrangement = Arrangement.spacedBy(8.dp)) { GroupHeading(name); cards() }

/** A card that needs an answer, as on its own screen. One that Nous replaces under its id starts afresh. */
@Composable
private fun WholeCard(graph: AppGraph, id: String, nonce: String) {
    val host = remember(id) { SurfaceHost(graph, id) }
    CompositionLocalProvider(LocalSurfaceHost provides host) { key(nonce) { Render("root", null, 0, emptyList()) } }
}

/** The answered card is much shorter, so its place may have left the screen. The button that had the keyboard is gone, so the card takes it. */
@Composable
private fun AnsweredHere(a: Answered) {
    val view = remember { BringIntoViewRequester() }
    val focus = remember { FocusRequester() }
    val input = LocalInputModeManager.current
    Box(Modifier.bringIntoViewRequester(view).focusRequester(focus).focusable().semantics(mergeDescendants = true) {}) { AnsweredCard(a) }
    LaunchedEffect(Unit) {
        if (input.inputMode == InputMode.Keyboard) focus.requestFocus()
        view.bringIntoView()
    }
}

/** Every other card is a row that opens it. */
@Composable
private fun Rows(graph: AppGraph, cards: List<SurfaceState>, open: (String) -> Unit) = NousCard(padding = PaddingValues(0.dp), gap = 0.dp) {
    cards.forEachIndexed { i, s ->
        key(s.surfaceId) {
            if (i > 0) Hairline(Modifier.padding(horizontal = 16.dp))
            FlowRow(
                Modifier.fillMaxWidth().clickable(onClickLabel = "open", role = Role.Button) { open(s.surfaceId) }.heightIn(min = Dimens.touch).padding(horizontal = 16.dp, vertical = 4.dp),
                horizontalArrangement = Arrangement.SpaceBetween, verticalArrangement = Arrangement.Center, itemVerticalAlignment = Alignment.CenterVertically,
            ) {
                val name = Shell.chipName(s, graph.functions).ifEmpty { s.title }.ifEmpty { Shell.chipLabel(s, graph.functions) }
                Text(name, style = NousType.appRow, color = LocalNousTheme.current.text, modifier = Modifier.padding(end = 12.dp))
                // An app says itself when it was made: a tap in it changes the card, not what it shows.
                val updated = Pointer.get(s.dataModel, "/meta/composedAt")?.stringOrNull ?: graph.store.updatedAt[s.surfaceId]
                Text(Words.updated(updated), style = NousType.small, color = LocalNousTheme.current.muted)
            }
        }
    }
}
