package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.wrapContentHeight
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.LocalPinnableContainer
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonObject
import us.fatykhov.nous.companion.core.ActionResult
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.FreshnessFormatter
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.appChildren
import us.fatykhov.nous.companion.core.encodeURIComponent
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.catalog.FIGURES
import us.fatykhov.nous.companion.ui.catalog.figuresFromNous
import us.fatykhov.nous.companion.ui.catalog.startsCard

/**
 * A card or an app at its place in the reply [messageId]: answered on this phone, closed, live in a newer reply
 * ([newerBelow]), live here, or not here yet, whichever comes first. [toNewest] goes to the reply where it is live,
 * [open] to the whole app. A place that gets another card starts anew, without the error or the question of the one before.
 */
@Composable
internal fun ChatCard(graph: AppGraph, part: ChatPart.Surface, messageId: Long, newerBelow: Boolean, toNewest: () -> Unit, open: (String) -> Unit) = key(part.surfaceId) {
    val id = part.surfaceId
    val title = part.title.ifBlank { "Card" }
    val answered = rememberShown(graph, id) { graph.store.answeredInChat[id] }
    val here = rememberShown(graph, id) { id in graph.store.surfaces }
    // A card can end, and the message say so, before the reply to its answer is here. That reply says more than "closed".
    val replyToCome = rememberShown(graph, id) { id in graph.sending }
    val kept = rememberSaveableStateHolder()   // a section opened here is still open when the pane beside closes
    when {
        answered != null -> AnsweredCard(answered, Modifier.semantics(mergeDescendants = true) {})   // one stop, as a [QuietCard]
        part.state == "closed" && !replyToCome -> QuietCard(title, part.message.orEmpty())
        newerBelow -> QuietCard(title, "Shown again further down", Modifier.clip(RoundedCornerShape(Dimens.card)).clickable(onClickLabel = "go there", role = Role.Button, onClick = toNewest))
        // At the lower end of the height that is kept for it: there the reader has just pressed "Open".
        here && id == LocalShownBeside.current -> QuietCard(title, "Shown beside this chat", Modifier.wrapContentHeight(Alignment.Bottom))
        here -> kept.SaveableStateProvider(id) {
            KeepRowUnderPopUp()
            CompositionLocalProvider(LocalSurfaceHost provides remember(graph, id) { SurfaceHost(graph, id) }) {
                // As in the list: a card that Nous replaces under its id starts afresh, an app stays as it was left.
                Box {
                    NousCard {
                        if (part.kind == "micro_app") ShortApp(title, open)
                        else key(rememberShown(graph, id) { graph.store.surfaces[id]?.nonce }) { Render("root", null, 0, emptyList()) }
                        CardBar(graph, id)
                    }
                    Box(Modifier.align(Alignment.BottomStart)) { SpokenWork(graph, listOf(id)) }   // near the buttons: what is off the screen stays silent
                }
            }
        }
        else -> MissingCard(graph, id, messageId, title, replyToCome)
    }
}

/** A pop-up ends with the row that opened it, and a growing reply can push that row out of sight. So the row stays while a window lies over the screen. */
@Composable
private fun KeepRowUnderPopUp() {
    val row = LocalPinnableContainer.current
    if (!LocalWindowInfo.current.isWindowFocused) DisposableEffect(row) {
        val pin = row?.pin()
        onDispose { pin?.release() }
    }
}

/** A place where nothing is left to do, or only the way to where it can be done: then [line] is in the colour of buttons. For a screen reader it is one stop. */
@Composable
internal fun QuietCard(title: String, line: String, modifier: Modifier = Modifier, leads: Boolean = false) {
    val t = LocalNousTheme.current
    NousCard(modifier.semantics(mergeDescendants = true) {}, quiet = true, gap = 0.dp) {
        Text(title, style = NousType.appRow, color = t.text)
        if (line.isNotEmpty()) Text(line, style = if (leads) NousType.label else NousType.small, color = if (leads) t.accent else t.muted)
    }
}

/** An open card that the stream has not brought, or has taken away: the message says why, or the card comes back. */
@Composable
private fun MissingCard(graph: AppGraph, id: String, messageId: Long, title: String, replyToCome: Boolean) {
    val t = LocalNousTheme.current
    val connection = rememberShown(graph) { graph.store.connection }
    val refused = rememberShown(graph) { graph.engine.refused != null }
    // When the last try ended. Saved, so a row that leaves the list and comes back does not ask again at once.
    var triedAt by rememberSaveable { mutableLongStateOf(0L) }
    // One try each time the card goes missing and each time the connection is back.
    if (connection != Connection.LIVE) LaunchedEffect(Unit) { triedAt = 0L }
    else LaunchedEffect(graph, id, messageId) {
        if (System.currentTimeMillis() - triedAt in 0..60_000) return@LaunchedEffect
        triedAt = 0L
        graph.chat.reread(messageId)
        delay(1_000)   // a card that is replaced comes back by itself
        if (!fetchCard(graph, id)) graph.chat.reread(messageId)
        delay(5_000)
        triedAt = System.currentTimeMillis()
    }
    NousCard(gap = 0.dp) {
        Text(title, style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() })
        val why = when {
            replyToCome -> null
            refused -> "Open cards are not shown on this device"
            connection == Connection.LIVE -> if (triedAt > 0) "This card couldn't load" else "Loading"
            connection == Connection.CONNECTING -> null
            else -> "Offline"
        }
        if (why != null) Text(why, style = NousType.small, color = t.muted)
    }
}

/**
 * Asks for this one card. False when the message has to say what became of it: Nous does not have the card, or the
 * stream brought something during each of three tries, which may have been the end of this card.
 */
private suspend fun fetchCard(graph: AppGraph, id: String): Boolean {
    try {
        repeat(3) {
            val before = graph.store.lastSeq
            val res = graph.http.get("/a2ui/surfaces/" + encodeURIComponent(id))
            if (res.status == 404) return false
            if (!res.ok || id in graph.store.surfaces || graph.store.connection != Connection.LIVE) return true
            if (graph.store.lastSeq == before) {
                graph.store.apply(null, Json.parseToJsonElement(res.body).jsonObject)
                graph.store.setSurfaceUpto(id, res.header("X-A2UI-Upto-Seq")?.toLongOrNull() ?: 0L)
                return true
            }
        }
        return false
    } catch (_: Exception) {
        currentCoroutineContext().ensureActive()
    }
    return true
}

/** The title of an app, its first two parts, and the way to the rest. An app that is not built as usual shows its title and the way to it. */
@Composable
private fun ShortApp(title: String, open: (String) -> Unit) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val ids = rememberShown(host) { host.surface?.let(::appChildren) }
    val name = rememberShown(host, title) { host.surface?.let { Shell.headerTitle(it, host.functions) }.orEmpty().ifEmpty { title } }
    Column {
        Text(name, style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() })
        WorkingOr(host.graph, host.surfaceId) { if (ids != null) Text(rememberShown(host, ids) { updated(host, ids.first()) }, style = NousType.small, color = t.muted) }
        if (ids != null && rememberShown(host) { figuresFromNous(host) }) Text(FIGURES, style = NousType.small, color = t.warn)
    }
    val parts = ids.orEmpty().drop(1).dropLast(1)
    for (part in parts.take(2)) key(part) {
        // A section has a line of its own, except the first when the app's header says nothing. Here the title stands above it.
        if (rememberShown(host, part) { host.surface?.components?.get(part)?.str("component") != "Section" || startsCard(host, part) }) Hairline()
        Render(part, null, 1, listOf("root"))
    }
    var failed by remember { mutableStateOf<ActionResult?>(null) }
    Hairline()
    // What does not fit into the line goes under it, as at 200% text.
    FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            NousButton({ open(host.surfaceId) }, Modifier.semantics { contentDescription = "Open, $name" }) { Text("Open") }
            val more = parts.size - 2
            if (more > 0) Text(if (more == 1) "1 more part" else "$more more parts", style = NousType.small, color = t.muted)
        }
        // With the room that is left, so that it stands at the right also in a line of its own.
        if (ids != null) Box(Modifier.weight(1f).width(IntrinsicSize.Max), Alignment.CenterEnd) { CloseForGood(name, ids.last()) { failed = it } }
    }
    failed?.let { ActionError(it.message, it.refusal) }
}

/** shortcut: the age moves on when the store next changes, not by a clock: give it one if a chat stays open for hours without any change */
private fun updated(host: SurfaceHost, header: String): String {
    val props = host.surface?.components?.get(header)
    val at = Functions.toDisplayString(host.resolve(props?.get("composedAt"), null, pressed = false))
    val staleAfterS = (props?.get("staleAfterS") as? JsonPrimitive)?.takeIf { !it.isString }?.doubleOrNull
    return FreshnessFormatter.format(at, System.currentTimeMillis(), staleAfterS ?: FreshnessFormatter.DEFAULT_STALE_AFTER_S).label
}

/** Asks first, then closes the app or the page, once. [failed] gets what went wrong, and null when it is tried again. */
@Composable
internal fun CloseForGood(name: String, footer: String, failed: (ActionResult?) -> Unit) {
    val host = LocalSurfaceHost.current; val graph = host.graph
    var asked by remember { mutableStateOf(false) }
    val ready = rememberShown(host) { host.surfaceId !in graph.sending && graph.store.connection == Connection.LIVE }
    // The words end where the line ends, the button's own room lies outside it.
    val atTheEnd = Modifier.layout { m, c -> val p = m.measure(c); layout(p.width - 12.dp.roundToPx(), p.height) { p.place(0, 0) } }
    NousButton(
        { asked = true }, atTheEnd.semantics { contentDescription = "Close for good, $name" }, enabled = ready,
        kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp, 10.dp),
    ) { Text("Close for good") }
    if (asked) AskFirst("Close $name for good?", "Nous would have to build it again.", "Close for good", "Keep it", onDismiss = { asked = false }, onConfirm = {
        asked = false
        if (host.surfaceId !in graph.sending && graph.store.connection == Connection.LIVE) {
            failed(null)
            graph.sending[host.surfaceId] = Unit
            // Not the screen's own scope: the call goes on when the chat is left.
            graph.mainScope.launch {
                try {
                    graph.engine.postAction(host.surfaceId, "app.close", footer, JsonObject(emptyMap())).let {
                        // Nous can take the press and still not close the app. Only `resolved` says that it is gone.
                        if (!it.ok || it.resolved != true) failed(it.copy(message = it.message.ifEmpty { "Nous did not close it. Press again to retry." }))
                    }
                } finally {
                    graph.sending.remove(host.surfaceId)
                }
            }
        }
    })
}
