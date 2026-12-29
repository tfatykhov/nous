package us.fatykhov.nous.companion.ui

import android.content.Intent
import android.os.SystemClock
import android.provider.Settings
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.clickable
import androidx.compose.foundation.focusable
import androidx.compose.foundation.gestures.ScrollableState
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
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.input.InputMode
import androidx.compose.ui.layout.LayoutBoundsHolder
import androidx.compose.ui.layout.layoutBounds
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
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonObject
import androidx.lifecycle.compose.LifecycleStartEffect
import us.fatykhov.nous.companion.core.ActionResult
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Pointer
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.NoAlerts

/** What the buttons of a card know about the list they stand in, or about the page of an open card. */
internal class CardList(val scroll: ScrollableState) {
    /** What the last press did. The list says it in one place, because a place inside a card can be off the screen, and then it stays silent. */
    var news by mutableStateOf("")
    /** When the screen last moved by itself, which moves every button. A finger that scrolls does not count. */
    var movedAt = 0L
    /** Where rows can be seen. */
    val view = LayoutBoundsHolder()
    /** A row gets longer by the reader's own press: what they read stays where it is. */
    var opens: () -> Unit = {}
    /** The card that has just been answered while the person was still there. */
    var follow: String? = null
}

/** Brings [view] onto the screen. */
internal suspend fun CardList?.scrollTo(view: BringIntoViewRequester) = try { view.bringIntoView() } finally { this?.movedAt = SystemClock.uptimeMillis() }

internal val LocalCardList = staticCompositionLocalOf<CardList?> { null }

@Composable
internal fun rememberCardList(conn: Connection, scroll: ScrollableState): CardList {
    val list = remember(scroll) { CardList(scroll) }
    // A page also moves when it gets shorter than it was scrolled, and when the keyboard comes or goes.
    if (scroll is ScrollState) LaunchedEffect(list) {
        var shown = 0; var height = 0
        snapshotFlow { Triple(scroll.value, scroll.maxValue, scroll.viewportSize) }.collect { (value, most, room) ->
            if (shown > most || height != room) list.movedAt = SystemClock.uptimeMillis()
            shown = value; height = room
        }
    }
    LaunchedEffect(conn) { list.movedAt = SystemClock.uptimeMillis() }   // the buttons come alive again
    return list
}

/** Speaks when its words come. For that it is on the screen from the start, with a size, and it is no stop while it has nothing to say. */
@Composable
internal fun Spoken(words: String) = Box(Modifier.size(1.dp).clearAndSetSemantics { liveRegion = LiveRegionMode.Polite; if (words.isNotEmpty()) contentDescription = words })

/** A card that asks for an answer: it stands whole under "Needs you" and counts in the bar. A notification alerts only from 2 on.
 * An app with a deadline has 1 too, but its title and its time stand in the bar of the open app: it stays a row under "Apps".
 * A page of Nous has 1 as well and asks nothing. */
internal fun needsYou(card: SurfaceState) = card.priority >= 2 || card.priority == 1 && Shell.kindOf(card.surfaceId) !in setOf("micro_app", "page")

@Composable
fun InboxScreen(graph: AppGraph, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    val conn = graph.store.connection
    val (whole, rest) = graph.store.ordered().partition(::needsYou)
    val (apps, noApps) = rest.partition { Shell.kindOf(it.surfaceId) == "micro_app" }
    val (pages, others) = noApps.partition { Shell.kindOf(it.surfaceId) == "page" }
    val answered = graph.store.answered
    LifecycleStartEffect(graph) { onStopOrDispose { graph.store.forgetAnswered() } }   // on a tablet the list can stay on the screen for days
    val scroll = rememberScrollState()
    val list = rememberCardList(conn, scroll)
    // While this screen is open a card keeps its place and a new one comes last, so that nothing slides under a finger.
    val places = remember { LinkedHashSet<String>() }
    places += answered.keys   // also one whose reply came after the person had left
    places += whole.map { it.surfaceId }
    // Notification reconcile moved to ForegroundLifecycle (store-driven, every hydration).
    // The apps the question is about: those the person saw, not one that comes while it is asked. A lost connection takes it back.
    var closing by remember(conn) { mutableStateOf(emptyList<SurfaceState>()) }
    var notClosed by remember { mutableStateOf<ActionResult?>(null) }
    // One launch per app, on the app's scope: every request is made in this tap, and leaving the list stops none of them.
    // Not an app that Nous has made anew since the question, nor one that has a request on its way.
    fun close(asked: List<SurfaceState>) = asked.filter { graph.store.surfaces[it.surfaceId]?.nonce == it.nonce && it.surfaceId !in graph.sending }.forEach { app ->
        graph.sending[app.surfaceId] = Unit
        graph.mainScope.launch {
            try {
                val r = graph.engine.postAction(app.surfaceId, "app.close", "footer", JsonObject(emptyMap()))
                if (!r.ok || r.resolved != true) notClosed = r.copy(message = r.message.ifEmpty { "Nous did not close every app. Press again to retry." }).also { list.news = it.message }
            } finally { graph.sending.remove(app.surfaceId) }
        }
    }
    Column(Modifier.fillMaxSize()) {
        TopBar("Cards", conn, graph.engine.refused)
        SpokenWork(graph, whole.map { it.surfaceId }, list.news)
        // Read again whenever the window gets the focus back: the owner may come from the system's notification settings.
        val focused = LocalWindowInfo.current.isWindowFocused
        val rings = remember(focused) { graph.push.approvalsRing() }
        val why = graph.push.noAlerts(rings)
        if (conn == Connection.ERROR) {
            val told = why == NoAlerts.NOT_PAIRED && graph.engine.refused != null   // by the notice below
            if (why != null && !told) WontRing(why, Modifier.padding(start = Dimens.edge, end = Dimens.edge, top = Dimens.edge))
            NotConnected(graph, why == null) { navigate(Route.Settings) }
        } else Page(Modifier.layoutBounds(list.view), gap = 16.dp, scroll = scroll) {
            if (why != null) WontRing(why)
            if (whole.isNotEmpty() || answered.isNotEmpty()) Group("Needs you") {
                CompositionLocalProvider(LocalCardList provides list) {
                    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                        for (id in places) key(id) {
                            val answer = answered[id]
                            if (answer != null) AnsweredHere(id, answer) else whole.firstOrNull { it.surfaceId == id }?.let { NousCard { WholeCard(graph, id, it.nonce); CardBar(graph, id) } }
                        }
                    }
                }
            }
            if (others.isNotEmpty()) Group("Also from Nous") { Rows(graph, others) { navigate(Route.Surface(it)) } }
            if (pages.isNotEmpty()) Group("Pages") { Column(verticalArrangement = Arrangement.spacedBy(12.dp)) { for (page in pages) key(page.surfaceId) { NousCard { WholeCard(graph, page.surfaceId, page.nonce); CardBar(graph, page.surfaceId) } } } }
            if (apps.isNotEmpty()) Group("Apps", action = {
                if (apps.size >= 2) NousButton(
                    onClick = { notClosed = null; closing = apps }, Modifier.semantics { contentDescription = "Close all apps" }, enabled = conn == Connection.LIVE,
                    kind = ButtonKind.Borderless, contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp),
                ) { Text("Close all") }
            }) {
                Rows(graph, apps) { navigate(Route.Surface(it)) }
                notClosed?.let { ActionError(it.message, it.refusal) }
            }
            if (whole.isEmpty() && rest.isEmpty() && answered.isEmpty()) Text(
                if (conn == Connection.LIVE) "Nothing needs you right now. When Nous has a question, a decision for you or an app, it appears here." else "Connecting…",
                style = NousType.body, color = t.muted,
            )
        }
    }
    if (closing.isNotEmpty()) AskFirst(
        "Close all ${closing.size} apps for good?", closing.joinToString { nameOf(graph, it) } + ". Nous would have to build them again.", confirm = "Close all", keep = "Keep them",
        onConfirm = { val asked = closing; closing = emptyList(); close(asked) }, onDismiss = { closing = emptyList() },
    )
}

@Composable
private fun WontRing(why: NoAlerts, modifier: Modifier = Modifier) = Column(modifier) {
    val context = LocalContext.current
    val reason = when (why) {
        NoAlerts.BLOCKED -> "notifications are off or silent"
        NoAlerts.NOT_SENT -> "Nous cannot send notifications to it"
        NoAlerts.NOT_PAIRED -> "it is not paired"
        NoAlerts.OTHER_PROJECT -> "its Nous sends through another Google project than the other one on this device"
    }
    Text("This device won't alert you to approvals: $reason.", style = NousType.small, color = LocalNousTheme.current.warn)
    if (why == NoAlerts.BLOCKED) NousButton(
        onClick = { context.startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)) },
        kind = ButtonKind.Borderless, contentPadding = PaddingValues(0.dp),
    ) { Text("Open notification settings") }
}

@Composable
private fun Group(name: String, action: @Composable () -> Unit = {}, cards: @Composable ColumnScope.() -> Unit) =
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) { GroupHeading(name, action = action); cards() }

private fun nameOf(graph: AppGraph, s: SurfaceState) = Shell.chipName(s, graph.functions).ifEmpty { s.title }.ifEmpty { Shell.chipLabel(s, graph.functions) }

/** A card that needs an answer, as on its own screen. One that Nous replaces under its id starts afresh. */
@Composable
private fun WholeCard(graph: AppGraph, id: String, nonce: String) {
    val host = remember(id) { SurfaceHost(graph, id) }
    CompositionLocalProvider(LocalSurfaceHost provides host) { key(nonce) { Render("root", null, 0, emptyList()) } }
}

/** The answered card is much shorter, so its place may have left the screen. The button that had the keyboard is gone, so the card takes it. */
@Composable
private fun AnsweredHere(id: String, a: Answered) {
    val view = remember { BringIntoViewRequester() }
    val focus = remember { FocusRequester() }
    val input = LocalInputModeManager.current; val list = LocalCardList.current
    AnsweredCard(a, Modifier.bringIntoViewRequester(view).focusRequester(focus).focusable())
    LaunchedEffect(Unit) {
        if (list?.follow != id) return@LaunchedEffect   // the person has gone on
        if (input.inputMode == InputMode.Keyboard) focus.requestFocus()
        list.scrollTo(view)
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
                Text(nameOf(graph, s), style = NousType.appRow, color = LocalNousTheme.current.text, modifier = Modifier.padding(end = 12.dp))
                // An app says itself when it was made: a tap in it changes the card, not what it shows.
                val updated = Pointer.get(s.dataModel, "/meta/composedAt")?.stringOrNull ?: graph.store.updatedAt[s.surfaceId]
                WorkingOr(graph, s.surfaceId) { Text(Words.updated(updated), style = NousType.small, color = LocalNousTheme.current.muted) }
            }
        }
    }
}
