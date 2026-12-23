package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import us.fatykhov.nous.companion.core.Activity
import us.fatykhov.nous.companion.core.ActivityKind
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.FreshnessFormatter
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.arr
import us.fatykhov.nous.companion.ui.rememberShown
import us.fatykhov.nous.companion.ui.str

/** A clock that ticks fast only while something is being counted (web: 1 s working, 30 s idle). Read again on every return to the app: the wait does not count the phone's sleep. */
@Composable
private fun rememberNow(fast: Boolean): Long {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(fast, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) {
        while (true) { now = System.currentTimeMillis(); delay(if (fast) 1000 else 30_000) } } }
    return now
}

private fun metaOf(host: SurfaceHost) = (host.surface?.dataModel as? JsonObject)?.get("meta")

/** Why the last action of the agent changed nothing, in the server's words. */
private fun actionErrorOf(host: SurfaceHost): String = (metaOf(host) as? JsonObject)?.str("actionError").orEmpty()

/** One definition of "working" (activity.ts): the footer's in-flight record wins, else a fresh server stamp. */
private fun activityOf(host: SurfaceHost, nowMs: Long): Activity? =
    host.store.activity[host.surfaceId] ?: ActivityRules.pendingActivity(metaOf(host), nowMs)

// -------------------------------------------------------------- AppHeader

private const val NO_UPDATE = "No update"

/** The header of an app, reached through the root as in [Shell.headerTitle]; null on a card that is no app. */
private fun headerOf(host: SurfaceHost): JsonObject? {
    val parts = host.surface?.components.orEmpty()
    return parts["root"]?.arr("children").orEmpty().firstNotNullOfOrNull { id -> id.stringOrNull?.let(parts::get)?.takeIf { it.str("component") == "AppHeader" } }
}

/** The name of an app, as its header has it; empty on a card that is no app. */
internal fun appTitle(host: SurfaceHost): String =
    host.surface?.let { s -> Shell.headerTitle(s, host.functions).ifEmpty { Shell.chipName(s, host.functions) } }.orEmpty()

/**
 * The second line of the bar: what Nous is doing with the app, else when it was updated and, once it is stale, how long ago.
 * On it lies the one part of the bar that speaks by itself. It says the word for the work, never the seconds. It is there from
 * the start and always has a size: Android does not know a part without one, and then says nothing when the part gets its words.
 */
@Composable
fun AppStamp(host: SurfaceHost) {
    val t = LocalNousTheme.current
    val header = rememberShown(host) { headerOf(host) }
    val pending = ActivityRules.pendingActionOf(metaOf(host))
    val doneAt = host.store.doneAt[host.surfaceId] ?: 0L
    val now = rememberNow(fast = host.store.activity[host.surfaceId] != null || pending != null || System.currentTimeMillis() - doneAt < ActivityRules.DONE_FLASH_MS)
    val activity = activityOf(host, now)
    val composedAt = host.text(header?.get("composedAt"), null)
    val staleAfterS = (header?.get("staleAfterS") as? JsonPrimitive)?.takeIf { !it.isString }?.content?.toDoubleOrNull() ?: 3600.0   // R10: prop first, 3600 only as fallback
    val (word, rest) = when {
        activity != null -> wordFor(activity.kind) to ", ${ActivityRules.formatElapsed(now - activity.startedAt)}"
        now - doneAt < ActivityRules.DONE_FLASH_MS -> "Updated" to " just now"
        pending != null -> NO_UPDATE to " after ${ActivityRules.formatElapsed(pending.staleMs)}"
        else -> "" to FreshnessFormatter.format(composedAt, now, staleAfterS).label
    }
    val said = word.ifEmpty { if (actionErrorOf(host).isNotEmpty()) NO_UPDATE else "" }
    Box {
        if (header != null) Text(word + rest, style = NousType.small, color = if (word.isEmpty()) t.barSoft else t.barInk, modifier = Modifier.testTag("stamp"))
        Box(Modifier.size(1.dp).testTag("said").clearAndSetSemantics { contentDescription = said; liveRegion = LiveRegionMode.Polite })
    }
}

private fun wordFor(kind: ActivityKind) = when (kind) {
    ActivityKind.REFRESH -> "Refreshing"; ActivityKind.REFINE -> "Rethinking the layout"; ActivityKind.ACT -> "Nous is working"
}

private fun headerWords(host: SurfaceHost, header: JsonObject): List<String> =
    listOf("subtitle", "note").map { Functions.toDisplayString(host.resolve(header[it], null, pressed = false)) }.filter { it.isNotEmpty() }

private const val FIGURES = "Figures from Nous, not from a data source"

/** Said once by the header instead of under every title. */
private fun figuresFromNous(host: SurfaceHost) = headerOf(host) != null && host.surface?.let(Shell::onlyModelFigures) == true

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

@Composable
fun AppFooterView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val scope = host.graph.mainScope   // the screen's own scope would cancel the call when the app is left
    var error by remember { mutableStateOf("") }
    var refusal by remember { mutableStateOf<us.fatykhov.nous.companion.core.Refusal?>(null) }
    var closing by remember { mutableStateOf(false) }
    val closeArm = remember { Shell.CloseAll { System.currentTimeMillis() } }
    var armed by remember { mutableStateOf(false) }
    // The 4 s expiry lived only in a non-observable getter, so an armed
    // "sure? close" stayed on screen until something else recomposed. Disarm
    // on a timer, like the web's setTimeout (codex P2).
    LaunchedEffect(armed) { if (armed) { delay(Shell.CLOSE_ALL_ARM_MS); armed = false; closeArm.disarm() } }
    val meta = metaOf(host)
    val pending = ActivityRules.pendingActionOf(meta)
    val now = rememberNow(fast = pending != null || host.store.activity[host.surfaceId] != null)
    val pendingFresh = ActivityRules.pendingIsFresh(pending, now)
    val actionError = (meta as? JsonObject)?.get("actionError")?.stringOrNull ?: ""
    val activity = host.store.activity[host.surfaceId]
    val inFlight = activity != null
    val live = host.store.connection == Connection.LIVE   // actions pause while not LIVE, as in ButtonView
    val locked = !live || inFlight || closing || pendingFresh
    // The hold bound (web: the footer's own timeout): past HOLD_WAIT_MS the record releases without claiming success.
    LaunchedEffect(activity?.token, activity?.holdSince) {
        val a = activity ?: return@LaunchedEffect
        val since = a.holdSince ?: return@LaunchedEffect
        delay(maxOf(0L, since + ActivityRules.HOLD_WAIT_MS - System.currentTimeMillis()))
        host.store.endActivityIf(host.surfaceId, a.token, false)
    }
    @Composable fun opts(key: String): List<Pair<String, String>> {
        val raw = if (key == "refineOptions") host.resolve(node.props[key], null) else node.props[key]
        return ((raw as? JsonArray) ?: JsonArray(emptyList())).mapNotNull { o -> val j = o as? JsonObject; val id = j?.str("id"); val l = j?.str("label"); if (id != null && l != null) id to l else null }
    }
    val refine = opts("refineOptions"); val actions = opts("agentActions")
    val showRefresh = (node.props["showRefresh"] as? JsonPrimitive)?.content != "false"
    fun taken() = closing || host.store.activity[host.surfaceId] != null   // read at the tap: two buttons can be pressed before the footer is drawn again
    fun act(id: String) { if (locked || taken()) return; error = ""; val token = host.store.beginActivity(host.surfaceId, ActivityKind.ACT, id)
        scope.launch { var held = false; try { val r = host.engine.postAction(host.surfaceId, "app.act", node.componentId, buildJsonObject { put("actionId", id) }); if (r.ok) held = host.store.holdForStamp(host.surfaceId, token) else { error = r.message; refusal = r.refusal } } finally { if (!held) host.store.endActivityIf(host.surfaceId, token, false) } } }
    fun call(name: String, args: JsonObject, kind: ActivityKind, id: String) { if (locked || taken()) return; error = ""; val token = host.store.beginActivity(host.surfaceId, kind, id)
        scope.launch { var held = false; try { val r = host.engine.callAgentFunction(host.surfaceId, name, args); if (r.ok) held = host.store.holdForModel(host.surfaceId, token, ActivityRules.responseSeq(r.value)) else { error = r.message; refusal = r.refusal } } finally { if (!held) host.store.endActivityIf(host.surfaceId, token, false) } } }
    @Composable fun Ctl(label: String, pressed: Boolean, enabled: Boolean, primary: Boolean = false, onClick: () -> Unit) {
        us.fatykhov.nous.companion.ui.NousButton(onClick = onClick, enabled = enabled, shape = RoundedCornerShape(999.dp), contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 14.dp, vertical = 8.dp)) {
            Text((if (pressed) "… " else "") + label, color = if (pressed) t.accent else if (primary) t.text else t.soft, fontSize = 13.sp)
        }
    }
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        HorizontalDivider(color = t.border)
        androidx.compose.foundation.layout.FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            for ((id, label) in actions) Ctl(label, pressed = (pendingFresh && pending?.id == id) || (activity?.kind == ActivityKind.ACT && activity.id == id), enabled = !locked, primary = true) { act(id) }
            for ((id, label) in refine) Ctl(label, pressed = activity?.kind == ActivityKind.REFINE && activity.id == id, enabled = !locked) { call("app.refine", buildJsonObject { put("id", id) }, ActivityKind.REFINE, id) }
            if (showRefresh) Ctl(if (activity?.kind == ActivityKind.REFRESH) "Refreshing" else "refresh", pressed = activity?.kind == ActivityKind.REFRESH, enabled = !locked) { call("app.refresh", JsonObject(emptyMap()), ActivityKind.REFRESH, "refresh") }
            Ctl(if (armed && closeArm.armed) "sure? close" else "close", pressed = false, enabled = live && !inFlight && !closing) {
                if (taken()) return@Ctl
                val ids = closeArm.tap(listOf(host.surfaceId)); armed = ids == null
                if (ids != null) { closing = true; scope.launch { val r = host.engine.postAction(host.surfaceId, "app.close", node.componentId, JsonObject(emptyMap())); if (!r.ok) { error = r.message; refusal = r.refusal; closing = false } } }
            }
        }
        if (pending != null && !pendingFresh) Text("\"${pending.label}\" got no update — the agent may have failed; tap again to retry.", color = t.warn, fontSize = 12.sp)
        if (actionError.isNotEmpty()) Text(actionError, color = t.crit, fontSize = 12.sp)
        if (error.isNotEmpty()) us.fatykhov.nous.companion.ui.ActionError(error, refusal)
    }
}

// ---------------------------------------------------------------- Section

/** Whether nothing is drawn above this part of the card: then no line belongs there. A header can be empty. */
private fun startsCard(host: SurfaceHost, id: String): Boolean {
    val parts = host.surface?.components.orEmpty()
    return parts["root"]?.arr("children").orEmpty().mapNotNull { it.stringOrNull }
        .firstOrNull { child -> parts[child]?.let { it.str("component") != "AppHeader" || figuresFromNous(host) || headerWords(host, it).isNotEmpty() } ?: true } == id
}

@Composable
fun SectionView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val layout = node.props.str("layout")?.takeIf { it in setOf("stack", "hero", "grid-2", "grid-3", "rail", "accordion", "cards") } ?: "stack"   // R14 fallback
    val model = rememberShown(host, node) { node.props.str("provenance") == "model" && !figuresFromNous(host) }
    val caption = host.text(node.props["caption"], node.scope)
    val now = rememberNow(fast = false)
    // Read through rememberShown: a Section that reads the store itself is built again with every change, and Compose then
    // builds its child again too, with the chart or table in it, although nothing in them changed.
    val dimmed = rememberShown(host, now) { host.store.activity[host.surfaceId] != null || ActivityRules.pendingActivity(metaOf(host), now) != null }
    val first = rememberShown(host, node.componentId) { startsCard(host, node.componentId) }
    var open by rememberSaveable { mutableStateOf(false) }
    val collapsible = layout == "accordion"
    // A layer of its own: a change in one section does not paint the others again.
    Column(modifier = Modifier.fillMaxWidth().graphicsLayer { alpha = if (dimmed) 0.72f else 1f }, verticalArrangement = Arrangement.spacedBy(10.dp)) {
        if (!first) Hairline(Modifier.padding(top = 6.dp, bottom = 2.dp))   // with the 10 dp between the parts of a card: 16 above the line, 12 below
        Row(
            Modifier.fillMaxWidth().then(if (collapsible) Modifier.clickable(role = Role.Button) { open = !open }.heightIn(min = Dimens.touch) else Modifier),
            verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Column(Modifier.weight(1f)) {
                Text(node.props.str("title") ?: "", style = if (layout == "hero") NousType.cardTitle else NousType.section, color = t.text, modifier = Modifier.semantics { heading() })
                if (model) Text(FIGURES, style = NousType.small, color = t.warn)
                if (caption.isNotEmpty()) Text(caption, style = NousType.small, color = t.muted)
            }
            if (collapsible) Text(if (open) "Hide" else "Show", style = NousType.label, color = t.muted)
        }
        // A collapsed panel is NOT composed (mirrors Tabs); layouts grid-2/grid-3/cards/rail lay out the child's items —
        // the child is a Column/Row whose items become cells; a FlowRow of the child's children approximates that.
        if (!collapsible || open) node.props.str("child")?.let { Render(it, node.scope, node.depth, node.ancestors) }
    }
}
