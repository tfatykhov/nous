package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.GNode
import us.fatykhov.nous.companion.core.Graphs
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.ui.Children
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Pill
import us.fatykhov.nous.companion.ui.PillTone
import us.fatykhov.nous.companion.ui.ValueRow
import us.fatykhov.nous.companion.ui.rememberShown
import us.fatykhov.nous.companion.ui.str

@Composable
private fun CardTitle(words: String) = if (words.isEmpty()) Unit else Text(words, style = NousType.cardTitle, color = LocalNousTheme.current.text, modifier = Modifier.semantics { heading() })

@Composable
fun PageFrameView(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val summary = host.text(node.props["summary"], node.scope)
    val theme = LocalNousTheme.current
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(summary, style = NousType.body, color = theme.text)
        Text("Open this in Chrome or Edge", style = NousType.small, color = theme.muted)
    }
}

@Composable
fun ApprovalPanelView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val summary = host.text(node.props["summary"], node.scope)
    val risk = host.text(node.props["risk"], node.scope)
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        CardTitle(host.text(node.props["title"], node.scope))
        if (summary.isNotEmpty()) Text(summary, style = NousType.body, color = t.text)
        if (risk.isNotEmpty()) Text("Risk: $risk", style = NousType.body, color = t.text)
        rememberShown(host) { Words.waitingSince(host.store.createdAt[host.surfaceId]) }?.let { Text(it, style = NousType.small, color = t.muted) }
    }
}

@Composable
fun ActionReviewCardView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val comp = host.resolve(node.props["compensation"], node.scope) as? JsonObject
    val revertible = (comp?.get("revertible") as? JsonPrimitive)?.booleanOrNull == true
    val undo = if (revertible) "Revertible." else "Not revertible." + (comp?.str("note")?.let { " $it" } ?: "")
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        CardTitle(host.text(node.props["title"], node.scope))
        for ((name, words) in listOf("Did", "Why", "Cost").map { it to host.text(node.props[it.lowercase()], node.scope) } + ("Undo" to undo)) {
            if (words.isNotEmpty()) Column { Text(name, style = NousType.small, color = t.muted); Text(words, style = NousType.body, color = t.text) }
        }
    }
}

@Composable
fun StatTileView(node: Node.Render) {
    val host = LocalSurfaceHost.current
    @Composable fun text(key: String) = host.text(node.props[key], node.scope)
    StatTile(text("label"), text("value"), text("delta"), node.props.str("intent"))
}

/** A figure of a card and of a reply. */
@Composable
internal fun StatTile(label: String, value: String, delta: String, intent: String?) {
    val t = LocalNousTheme.current
    // The colour is on the change. Without one it is on a word, as on the web: a colour alone does not reach everyone.
    val (word, ink) = when (intent) { "good" -> "good" to t.ok; "bad" -> "bad" to t.crit; "warn" -> "warning" to t.warn; else -> "" to t.muted }
    Tile(Modifier.semantics(mergeDescendants = true) {}, gap = 0.dp) {
        Text(value, style = NousType.figure, color = t.text)
        Text(label, style = NousType.pill, color = t.muted)
        delta.ifEmpty { word }.takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.pill, color = ink) }
    }
}

@Composable
fun StatRowView(node: Node.Render) = EqualParts(3) { Children(node.props["children"], node) }

@Composable
fun KeyValueTableView(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val (rows, omitted) = Functions.splitTruncation(((host.resolve(node.props["rows"], node.scope) as? JsonArray) ?: JsonArray(emptyList())).toList())
    Column(modifier = Modifier.widthIn(max = Dimens.line).fillMaxWidth()) {
        rows.forEachIndexed { i, r ->
            val o = r as? JsonObject
            if (i > 0) Hairline()
            ValueRow(Functions.toDisplayString(o?.get("key")), Functions.toDisplayString(o?.get("value")))
        }
        if (omitted != null) Omitted(omitted)
    }
}

/** How many rows Nous left out. */
@Composable
private fun Omitted(count: Int) = Text(Functions.omittedNote(count), style = NousType.small, color = LocalNousTheme.current.muted)

@Composable
fun DecisionCardView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val outcome = host.text(node.props["outcome"], node.scope)
    val stakes = host.text(node.props["stakes"], node.scope)
    val rawConf = host.resolve(node.props["confidence"], node.scope)
    val conf = ((rawConf as? JsonPrimitive)?.let { if (it.isString) it.content.trim().takeIf { s -> s.isNotEmpty() }?.toDoubleOrNull() else Functions.jsNumberOf(it) })
        ?.takeIf { it.isFinite() && it in 0.0..1.0 }?.let { Math.round(it * 100).toInt() }
    Tile(gap = 8.dp) {
        Text(host.text(node.props["description"], node.scope), style = NousType.body, color = t.text)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp), itemVerticalAlignment = Alignment.CenterVertically) {
            if (stakes.isNotEmpty()) Pill("$stakes stakes", if (stakes == "high" || stakes == "critical") PillTone.Warn else PillTone.Plain)
            host.text(node.props["category"], node.scope).takeIf { it.isNotEmpty() }?.let { Pill(it) }
            conf?.let { Pill("$it% sure") }
            if (outcome.isNotEmpty() && outcome != "pending") Pill(outcome, if (outcome == "success") PillTone.Ok else if (outcome == "failure") PillTone.Warn else PillTone.Plain)
            Text(host.text(node.props["decisionId"], node.scope).take(8), style = NousType.small, color = t.muted)
        }
    }
}

@Composable
fun ConfidenceMeterView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val v = Functions.jsNumberOf(host.resolve(node.props["value"], node.scope)).let { if (it.isFinite()) it.coerceIn(0.0, 1.0) else 0.0 }
    val band = if (v < 0.4) t.crit else if (v < 0.7) t.warn else t.ok
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
        Canvas(modifier = Modifier.weight(1f).height(8.dp)) {
            drawRoundRect(t.border, cornerRadius = androidx.compose.ui.geometry.CornerRadius(4.dp.toPx()))
            drawRoundRect(band, size = size.copy(width = (size.width * v).toFloat()), cornerRadius = androidx.compose.ui.geometry.CornerRadius(4.dp.toPx()))
        }
        Text(Functions.toFixed(v, 2), style = NousType.small, color = t.text)
    }
}

@Composable
fun TimelineView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val (rows, omitted) = Functions.splitTruncation(((host.resolve(node.props["items"], node.scope) as? JsonArray) ?: JsonArray(emptyList())).toList())
    Column(modifier = Modifier.widthIn(max = Dimens.line).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        rows.forEach { r ->
            val o = r as? JsonObject
            val flag = (o?.get("flag") as? JsonPrimitive)?.booleanOrNull == true
            Column(Modifier.fillMaxWidth().semantics(mergeDescendants = true) {}) {
                Text(Functions.toDisplayString(o?.get("label")), style = if (flag) NousType.rowValue else NousType.row, color = t.text)
                val below = listOf("at", "detail").map { Functions.toDisplayString(o?.get(it)) }.filter { it.isNotEmpty() }
                if (below.isNotEmpty()) Text(below.joinToString(", "), style = NousType.small, color = if (flag) t.warn else t.muted)
            }
        }
        if (omitted != null) Omitted(omitted)
    }
}

@Composable
fun DagGraphView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val nodes = Graphs.dagNodes(host.resolve(node.props["nodes"], node.scope))
    val edges = Graphs.dagEdges(host.resolve(node.props["edges"], node.scope), nodes)
    val layout = Graphs.dagLayout(nodes, edges)
    val density = androidx.compose.ui.platform.LocalDensity.current
    Box(modifier = Modifier.fillMaxWidth().widthIn(max = androidx.compose.ui.platform.LocalConfiguration.current.screenWidthDp.dp).background(t.surfaceHover, RoundedCornerShape(Dimens.tile)).horizontalScroll(rememberScrollState()).padding(8.dp)) {
        Canvas(modifier = Modifier.width(with(density) { layout.width.toFloat().toDp() }).height(with(density) { layout.height.toFloat().toDp() })) {
            for (e in edges) {
                val a = layout.pos[e.from] ?: continue; val b = layout.pos[e.to] ?: continue
                drawLine(t.border, Offset((a.x + 12).toFloat(), a.y.toFloat()), Offset((b.x - 14).toFloat(), b.y.toFloat()), strokeWidth = 1.5f)
            }
            for (n in nodes) {
                val p = layout.pos[n.name] ?: continue
                drawCircle(t.token(Graphs.dagStatusToken(n.status)), radius = 10f, center = Offset(p.x.toFloat(), p.y.toFloat()))
            }
        }
        // labels as text overlays are not needed for the beta sweep; names show in the title strip
    }
    FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        for ((label, tok) in listOf("completed" to "ok", "running" to "accent", "failed" to "crit", "pending" to "muted"))
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) { Box(Modifier.width(8.dp).height(8.dp).background(t.token(tok), CircleShape)); Text(label, style = NousType.small, color = t.muted) }
    }
}

@Composable
fun MemoryGraphView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val scope = rememberCoroutineScope()
    var selected by remember { mutableStateOf("") }
    var error by remember { mutableStateOf("") }
    var refusal by remember { mutableStateOf<us.fatykhov.nous.companion.core.Refusal?>(null) }
    var busy by remember { mutableStateOf(false) }
    val expanded = remember { mutableSetOf<String>() }
    val nodes = Graphs.graphNodes(host.resolve(node.props["nodes"], node.scope))
    val edges = Graphs.graphEdges(host.resolve(node.props["edges"], node.scope))
    val focus = Graphs.focusId(node.props.str("focusNodeId"), nodes)
    val pos = Graphs.radialLayout(nodes, focus)
    val density = androidx.compose.ui.platform.LocalDensity.current
    // Port of MemoryGraphView.expand: select, call expandGraphNode over /a2ui/call,
    // and merge the returned neighbourhood into the surface's LOCAL data model,
    // deduped so re-expansion and overlapping neighbourhoods never duplicate.
    fun expand(n: GNode) {
        if (busy) return
        selected = n.id
        if (host.store.connection != Connection.LIVE) return   // actions pause while not LIVE, as in ButtonView
        if (n.id in expanded) return
        busy = true; error = ""
        scope.launch {
            val r = host.engine.callAgentFunction(host.surfaceId, "expandGraphNode", buildJsonObject { put("nodeId", n.id); put("nodeType", n.type ?: "fact") })
            busy = false
            if (!r.ok) { error = r.message; refusal = r.refusal; return@launch }
            expanded.add(n.id)
            val value = r.value as? JsonObject ?: return@launch
            val dm = host.surface?.dataModel as? JsonObject ?: return@launch
            val mergedNodes = ((dm["nodes"] as? JsonArray)?.toList() ?: emptyList()).toMutableList()
            val knownN = mergedNodes.mapNotNull { (it as? JsonObject)?.str("id") }.toMutableSet()
            for (el in (value["nodes"] as? JsonArray) ?: JsonArray(emptyList())) { val id = (el as? JsonObject)?.str("id"); if (id != null && knownN.add(id)) mergedNodes.add(el) }
            fun key(e: JsonObject) = "${e.str("source")}→${e.str("target")}:${e.str("relation") ?: ""}"
            val mergedEdges = ((dm["edges"] as? JsonArray)?.toList() ?: emptyList()).toMutableList()
            val knownE = mergedEdges.mapNotNull { (it as? JsonObject)?.let(::key) }.toMutableSet()
            for (el in (value["edges"] as? JsonArray) ?: JsonArray(emptyList())) { val o = el as? JsonObject ?: continue; if (o.str("source") != null && o.str("target") != null && knownE.add(key(o))) mergedEdges.add(el) }
            host.store.patchLocal(host.surfaceId, "/nodes", JsonArray(mergedNodes))
            host.store.patchLocal(host.surfaceId, "/edges", JsonArray(mergedEdges))
        }
    }
    Tile {
        Canvas(modifier = Modifier.testTag("memory graph").fillMaxWidth().height(with(density) { Graphs.GRAPH_H.toFloat().toDp() })
            .pointerInput(nodes, pos) {
                detectTapGestures { off ->
                    // Nearest node within a finger's radius; the layout is in GRAPH_W×GRAPH_H, x scaled to the canvas.
                    val sx = size.width / Graphs.GRAPH_W.toFloat()
                    val hit = nodes.mapNotNull { n -> pos[n.id]?.let { p -> n to Math.hypot((p.x.toFloat() * sx - off.x).toDouble(), (p.y.toFloat() - off.y).toDouble()) } }
                        .minByOrNull { it.second }?.takeIf { it.second <= 28f * density.density }?.first
                    if (hit != null) expand(hit)
                }
            }) {
            val sx = size.width / Graphs.GRAPH_W.toFloat()
            for (e in edges) {
                val a = pos[e.source] ?: continue; val b = pos[e.target] ?: continue
                drawLine(t.border, Offset(a.x.toFloat() * sx, a.y.toFloat()), Offset(b.x.toFloat() * sx, b.y.toFloat()), strokeWidth = Graphs.edgeStroke(e.weight).toFloat())
            }
            for (n in nodes) {
                val p = pos[n.id] ?: continue
                val r = if (n.id == focus) 14f else 9f
                drawCircle(t.token(Graphs.graphTypeToken(n.type)), radius = r, center = Offset(p.x.toFloat() * sx, p.y.toFloat()))
                if (n.id == selected) drawCircle(t.text, radius = r, center = Offset(p.x.toFloat() * sx, p.y.toFloat()), style = Stroke(2f))
            }
        }
        if (busy) Text("Expanding…", style = NousType.small, color = t.muted)
        if (error.isNotEmpty()) us.fatykhov.nous.companion.ui.ActionError(error, refusal)
    }
}
