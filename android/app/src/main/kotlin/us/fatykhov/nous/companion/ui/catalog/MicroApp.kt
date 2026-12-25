package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import us.fatykhov.nous.companion.core.ActivityKind
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.FreshnessFormatter
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.ui.AskFirst
import us.fatykhov.nous.companion.ui.ButtonKind
import us.fatykhov.nous.companion.ui.Children
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalOpenPairing
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.arr
import us.fatykhov.nous.companion.ui.rememberShown
import us.fatykhov.nous.companion.ui.rememberWorkTime
import us.fatykhov.nous.companion.ui.str

/** A clock that ticks fast only while something is being counted (web: 1 s working, 30 s idle). Read again on every return to the app: the wait does not count the phone's sleep. */
@Composable
internal fun rememberNow(fast: Boolean): Long {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(fast, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) {
        while (true) { now = System.currentTimeMillis(); delay(if (fast) 1000 else 30_000) } } }
    return now
}

/** Whether [until] is still to come: one wake at that moment, and a look on every return to the app, as the wait does not count the phone's sleep. */
@Composable
private fun rememberBefore(until: Long?): Boolean {
    var before by remember(until) { mutableStateOf(until != null && System.currentTimeMillis() < until) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(until, life) { if (until != null) life.repeatOnLifecycle(Lifecycle.State.STARTED) {
        val left = until - System.currentTimeMillis()
        before = left > 0
        if (left > 0) { delay(left); before = false }
    } }
    return before
}

private fun metaOf(host: SurfaceHost) = (host.surface?.dataModel as? JsonObject)?.get("meta")

// -------------------------------------------------------------- AppHeader

/** The header of an app, reached through the root as in [Shell.headerTitle]; null on a card that is no app. */
private fun headerOf(host: SurfaceHost): JsonObject? {
    val parts = host.surface?.components.orEmpty()
    return parts["root"]?.arr("children").orEmpty().firstNotNullOfOrNull { id -> id.stringOrNull?.let(parts::get)?.takeIf { it.str("component") == "AppHeader" } }
}

/** The name of an app, as its header has it; empty on a card that is no app. */
internal fun appTitle(host: SurfaceHost): String =
    host.surface?.let { s -> Shell.headerTitle(s, host.functions).ifEmpty { Shell.chipName(s, host.functions) } }.orEmpty()

/**
 * The second line of the bar: when the app was updated and, once that is stale, how long ago.
 * On it lies the one part of the screen that speaks by itself. It says [news] of the card, else what its own bar shows
 * ([us.fatykhov.nous.companion.ui.CardBar]), never the seconds. It is there from the start and always has a size: Android does not know a part without one, and then says nothing
 * when the part gets its words. Without words it has no description at all: TalkBack would stop at an empty one.
 */
@Composable
fun AppStamp(host: SurfaceHost, news: String) {
    val t = LocalNousTheme.current
    val header = rememberShown(host) { headerOf(host) }
    val now = rememberWorkTime(host.graph, host.surfaceId)
    val composedAt = host.text(header?.get("composedAt"), null)
    val staleAfterS = (header?.get("staleAfterS") as? JsonPrimitive)?.takeIf { !it.isString }?.content?.toDoubleOrNull() ?: 3600.0   // R10: prop first, 3600 only as fallback
    val said = news.ifEmpty { host.store.work(host.surfaceId, now)?.spoken.orEmpty() }
    Box {
        if (header != null) Text(FreshnessFormatter.format(composedAt, now, staleAfterS).label, style = NousType.small, color = t.barSoft, modifier = Modifier.testTag("stamp"))
        Box(Modifier.size(1.dp).testTag("said").clearAndSetSemantics { if (said.isNotEmpty()) contentDescription = said; liveRegion = LiveRegionMode.Polite })
    }
}

private fun headerWords(host: SurfaceHost, header: JsonObject): List<String> =
    listOf("subtitle", "note").map { Functions.toDisplayString(host.resolve(header[it], null, pressed = false)) }.filter { it.isNotEmpty() }

internal const val FIGURES = "Figures from Nous, not from a data source"

/** Said once by the header instead of under every title. */
internal fun figuresFromNous(host: SurfaceHost) = headerOf(host) != null && host.surface?.let(Shell::onlyModelFigures) == true

/** The title and the time of an app stand in the bar. What is left for the card: whose figures these are, the subtitle, and how far the data reaches. */
@Composable
fun AppHeaderView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val figures = rememberShown(host) { figuresFromNous(host) }
    val words = rememberShown(host, node) { headerWords(host, node.props) }
    if (figures || words.isNotEmpty()) Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        if (figures) Text(FIGURES, style = NousType.small, color = t.warn)
        for (w in words) Text(w, style = NousType.small, color = t.muted)
    }
}

// -------------------------------------------------------------- AppFooter

private const val CLOSE = "Close for good"

/** The side padding of a quiet button lies outside the line, so that its words end where the line ends. */
private val wordsEndTheLine = Modifier.layout { m, c -> val p = m.measure(c); layout(p.width - 12.dp.roundToPx(), p.height) { p.placeRelative(0, 0) } }

@Composable
fun AppFooterView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val scope = host.graph.mainScope   // the screen's own scope would cancel the call when the app is left
    var error by remember { mutableStateOf("") }
    var notClosed by remember { mutableStateOf<Refusal?>(null) }
    var closing by remember { mutableStateOf(false) }
    var asking by remember { mutableStateOf(false) }   // not saved: a screen built anew does not ask by itself
    val pending = ActivityRules.pendingActionOf(metaOf(host))
    val now = rememberWorkTime(host.graph, host.surfaceId)
    val pendingFresh = ActivityRules.pendingIsFresh(pending, now)
    val activity = host.store.activity[host.surfaceId]
    val inFlight = activity != null
    val live = host.store.connection == Connection.LIVE   // actions pause while not LIVE, as in ButtonView
    val canClose = live && !inFlight && !closing && host.surfaceId !in host.graph.sending
    val locked = !canClose || pendingFresh
    @Composable fun opts(key: String): List<Pair<String, String>> {
        val raw = if (key == "refineOptions") host.resolve(node.props[key], null) else node.props[key]
        return ((raw as? JsonArray) ?: JsonArray(emptyList())).mapNotNull { o -> val j = o as? JsonObject; val id = j?.str("id"); val l = j?.str("label"); if (id != null && l != null) id to l else null }
    }
    val refine = opts("refineOptions"); val actions = opts("agentActions")
    val showRefresh = (node.props["showRefresh"] as? JsonPrimitive)?.content != "false"
    // Asked at the press: two buttons can be pressed before the card is drawn again.
    fun taken() = closing || host.surfaceId in host.graph.sending || host.store.activity[host.surfaceId] != null
    /** One request per card at a time: the buttons in its content ask `sending` too. */
    fun send(request: suspend () -> Unit) { error = ""; notClosed = null; host.graph.sending[host.surfaceId] = Unit; scope.launch { try { request() } finally { host.graph.sending.remove(host.surfaceId) } } }
    /** The reply is here, what it promised is not. The card may be left meanwhile. */
    fun awaitUpdate(token: Long) { scope.launch { delay(ActivityRules.HOLD_WAIT_MS); host.store.giveUp(host.surfaceId, token) } }
    fun failed(token: Long, why: String, refused: Refusal?) = host.store.failActivity(host.surfaceId, token, why, refused)
    fun act(id: String, label: String) { if (locked || taken()) return; val token = host.store.beginActivity(host.surfaceId, ActivityKind.ACT, id, label)
        send { var held = false; try { val r = host.engine.postAction(host.surfaceId, "app.act", node.componentId, buildJsonObject { put("actionId", id) }); if (r.ok) held = host.store.holdForStamp(host.surfaceId, token) else failed(token, r.message, r.refusal) } finally { if (held) awaitUpdate(token) else host.store.endActivityIf(host.surfaceId, token, false) } } }
    fun call(name: String, args: JsonObject, kind: ActivityKind, id: String) { if (locked || taken()) return; val token = host.store.beginActivity(host.surfaceId, kind, id)
        send { var held = false; try { val r = host.engine.callAgentFunction(host.surfaceId, name, args); if (r.ok) held = host.store.holdForModel(host.surfaceId, token, ActivityRules.responseSeq(r.value)) else failed(token, r.message, r.refusal) } finally { if (held) awaitUpdate(token) else host.store.endActivityIf(host.surfaceId, token, false) } } }
    fun close() { if (taken()) return; closing = true; send {
        val r = host.engine.postAction(host.surfaceId, "app.close", node.componentId, JsonObject(emptyMap()))
        // Nous can take the press and still not close the app. Only `resolved` says that it is gone.
        if (!r.ok || r.resolved != true) { error = r.message.ifEmpty { "Nous did not close this app. Press again to retry." }; notClosed = r.refusal; closing = false }
    } }
    @Composable fun Ctl(label: String, modifier: Modifier, pressed: Boolean, onClick: () -> Unit) = NousButton(onClick, modifier, enabled = !locked, busy = pressed) { Text(label) }
    val title = appTitle(host).ifEmpty { "this app" }
    val wide = LocalConfiguration.current.screenWidthDp >= 600
    val line = if (wide) Modifier else Modifier.fillMaxWidth()   // on a phone an action has a line of its own
    Column(modifier = Modifier.fillMaxWidth()) {
        Hairline(Modifier.padding(top = 8.dp, bottom = 12.dp))
        // What does not fit beside its neighbour goes under it, as at 200% text.
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.End), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            for ((id, label) in actions) Ctl(label, line, pressed = (pendingFresh && pending?.id == id) || (activity?.kind == ActivityKind.ACT && activity.id == id)) { act(id, label) }
            for ((id, label) in refine) Ctl(label, line, pressed = activity?.kind == ActivityKind.REFINE && activity.id == id) { call("app.refine", buildJsonObject { put("id", id) }, ActivityKind.REFINE, id) }
            if (showRefresh) Ctl("Refresh", if (wide) Modifier else Modifier.weight(1f), pressed = activity?.kind == ActivityKind.REFRESH) { call("app.refresh", JsonObject(emptyMap()), ActivityKind.REFRESH, "refresh") }
            if (wide) Spacer(Modifier.weight(1f))
            NousButton({ asking = true }, wordsEndTheLine.semantics { contentDescription = "$CLOSE, $title" }, enabled = canClose, kind = ButtonKind.Borderless, busy = closing, contentPadding = PaddingValues(horizontal = 12.dp, vertical = 14.dp)) { Text(CLOSE) }
        }
        SaidLine(error, t.crit)
        if (notClosed != null || host.store.work(host.surfaceId, now)?.refusal != null) NousButton(LocalOpenPairing.current, kind = ButtonKind.Borderless) { Text("Pair this device") }
    }
    if (asking && canClose) AskFirst(
        question = "Close $title for good?", text = "Nous would have to build it again.", confirm = CLOSE, keep = "Keep it",
        onConfirm = { asking = false; close() }, onDismiss = { asking = false },
    )
}

/** A line that is read out when it appears. Like the speaking part of the bar it is there from the start and has a size. */
@Composable
private fun SaidLine(text: String, color: Color) {
    Box(Modifier.fillMaxWidth().heightIn(min = 1.dp).clearAndSetSemantics { if (text.isNotEmpty()) contentDescription = text; liveRegion = LiveRegionMode.Polite }) {
        if (text.isNotEmpty()) Text(text, style = NousType.small, color = color, modifier = Modifier.padding(top = 8.dp))
    }
}

// ---------------------------------------------------------------- Section

/** Whether nothing is drawn above this part of the card: then no line belongs there. A header can be empty. */
internal fun startsCard(host: SurfaceHost, id: String): Boolean {
    val parts = host.surface?.components.orEmpty()
    return parts["root"]?.arr("children").orEmpty().mapNotNull { it.stringOrNull }
        .firstOrNull { child -> parts[child]?.let { it.str("component") != "AppHeader" || figuresFromNous(host) || headerWords(host, it).isNotEmpty() } ?: true } == id
}

/** A group beside another one: the line above both is drawn once. */
internal val LocalPaired = compositionLocalOf { false }

/** All parts below [id], itself included. */
private fun within(parts: Map<String, JsonObject>, id: String, seen: MutableSet<String> = mutableSetOf()): Set<String> {
    val part = parts[id]?.takeIf { seen.add(id) } ?: return seen
    val children = part["children"]
    val below = (children as? JsonArray).orEmpty().map { it.stringOrNull } + (children as? JsonObject)?.str("componentId") + part.str("child") + (part["tabs"] as? JsonArray).orEmpty().map { (it as? JsonObject)?.str("child") }
    for (child in below.filterNotNull()) within(parts, child, seen)
    return seen
}

/** Whether a part is a group that half a page is enough for. The first words of an app, a row of three and a table of many columns need all of it. */
private fun fitsHalf(parts: Map<String, JsonObject>, id: String) = parts[id]?.let { part ->
    part.str("component") == "Section" && part.str("layout") !in setOf("hero", "grid-3", "rail", "cards") &&
        within(parts, id).none { (parts[it]?.takeIf { p -> p.str("component") == "DataTable" }?.get("columns") as? JsonArray).orEmpty().size > 4 }
} == true

/** The parts of an app one under another, and with [two] every two groups that follow each other as a pair. Null on a card without groups. */
internal fun halves(host: SurfaceHost, children: JsonElement?, two: Boolean): List<List<String>>? {
    val parts = host.surface?.components.orEmpty()
    val ids = (children as? JsonArray)?.mapNotNull { it.stringOrNull }?.takeIf { ids -> ids.any { parts[it]?.str("component") == "Section" } && ids.none { parts[it]?.str("component") == "Button" } } ?: return null
    val rows = mutableListOf<List<String>>()
    for (id in ids) if (two && fitsHalf(parts, id) && rows.lastOrNull()?.let { it.size == 1 && fitsHalf(parts, it[0]) } == true) rows[rows.lastIndex] = rows.last() + id else rows += listOf(id)
    return rows
}

/** Whether an open card has groups or a table, and with them a use for a wide page. */
internal fun holdsGroups(host: SurfaceHost): Boolean {
    val parts = host.surface?.components.orEmpty()
    return parts.values.any { it.str("component") == "DataTable" } || halves(host, parts["root"]?.get("children"), two = true).orEmpty().any { it.size == 2 }
}

/** What a row or column holds, when each part of it is a [kind]. */
private fun allOf(kind: String, host: SurfaceHost, id: String?): JsonElement? {
    val parts = host.surface?.components.orEmpty()
    val children = parts[id]?.takeIf { it.str("component") in setOf("Row", "Column") }?.get("children")
    val ids = when (children) { is JsonArray -> children.map { it.stringOrNull }; is JsonObject -> listOf(children.str("componentId")); else -> emptyList() }
    return children?.takeIf { ids.isNotEmpty() && ids.all { child -> parts[child]?.str("component") == kind } }
}

@Composable
fun SectionView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val layout = node.props.str("layout")?.takeIf { it in setOf("stack", "hero", "grid-2", "grid-3", "rail", "accordion", "cards") } ?: "stack"   // R14 fallback
    val model = rememberShown(host, node) { node.props.str("provenance") == "model" && !figuresFromNous(host) }
    val title = node.props.str("title").orEmpty()
    val caption = host.text(node.props["caption"], node.scope)
    val waits = rememberBefore(rememberShown(host) { ActivityRules.pendingUntil(ActivityRules.pendingActionOf(metaOf(host))) })
    // Read through rememberShown: a Section that reads the store itself is built again with every change, and Compose then
    // builds its child again too, with the chart or table in it, although nothing in them changed.
    val dimmed = waits || rememberShown(host) { host.store.activity[host.surfaceId].let { it != null && it.kind != ActivityKind.SEND } }
    val first = rememberShown(host, node.componentId) { startsCard(host, node.componentId) }
    var open by rememberSaveable { mutableStateOf(false) }
    val collapsible = layout == "accordion"
    val figures = rememberShown(host, node) { if (layout == "grid-2") allOf("MetricCard", host, node.props.str("child")) else null }
    val goals = rememberShown(host, node) { if (layout == "grid-3") allOf("ScoreCard", host, node.props.str("child")) else null }
    // A layer of its own: a change in one section does not paint the others again.
    Column(modifier = Modifier.fillMaxWidth().graphicsLayer { alpha = if (dimmed) 0.72f else 1f }, verticalArrangement = Arrangement.spacedBy(10.dp)) {
        if (!first && !LocalPaired.current) Hairline(Modifier.padding(top = 8.dp, bottom = 2.dp))   // with the 8 dp between the parts of a card: 16 above the line, 12 below
        if (collapsible || title.isNotBlank() || model || caption.isNotEmpty()) Row(
            Modifier.fillMaxWidth().then(if (collapsible) Modifier.clickable(role = Role.Button) { open = !open }.heightIn(min = Dimens.touch) else Modifier),
            // Beside another section both titles stand on one line.
            verticalAlignment = if (LocalPaired.current) Alignment.Top else Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Column(Modifier.weight(1f)) {
                if (title.isNotBlank()) Text(title, style = if (layout == "hero") NousType.cardTitle else NousType.section, color = t.text, modifier = Modifier.semantics { heading() })
                if (model) Text(FIGURES, style = NousType.small, color = t.warn)
                if (caption.isNotEmpty()) Text(caption, style = NousType.small, color = t.muted)
            }
            if (collapsible) Text(if (open) "Hide" else "Show", style = NousType.label, color = t.muted)
        }
        // A collapsed panel is NOT composed (mirrors Tabs). Of the grids only figures in pairs and goals in threes are ones here: a list or a table needs the whole width of a phone.
        if (figures != null) EqualParts(2) { Children(figures, node) }
        else if (goals != null) BesideOrBelow { Children(goals, node) }
        else if (!collapsible || open) node.props.str("child")?.let { Render(it, node.scope, node.depth, node.ancestors) }
    }
}
