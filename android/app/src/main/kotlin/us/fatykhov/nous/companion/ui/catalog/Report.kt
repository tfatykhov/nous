package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.IntrinsicMeasurable
import androidx.compose.ui.layout.IntrinsicMeasureScope
import androidx.compose.ui.layout.LayoutModifier
import androidx.compose.ui.layout.Measurable
import androidx.compose.ui.layout.MeasureResult
import androidx.compose.ui.layout.MeasureScope
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.core.Chart
import us.fatykhov.nous.companion.core.Figure
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.RangeStrip
import us.fatykhov.nous.companion.core.Tone
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalLine
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Pill
import us.fatykhov.nous.companion.ui.PillTone
import us.fatykhov.nous.companion.ui.ValueRow
import us.fatykhov.nous.companion.ui.str

/** F096: the VALUE is never coloured; tone lands on the judgement (pill / change). */
@Composable
private fun TonePill(text: String, tone: Tone) =
    Pill(text, when (tone) { Tone.OK -> PillTone.Ok; Tone.WARN -> PillTone.Warn; Tone.CRIT -> PillTone.Crit; Tone.NEUTRAL -> PillTone.Plain })

/** What a number is about and the judgement on it: beside each other or, when both do not fit on a line, one under the other. */
@Composable
private fun Head(title: String, judgement: String, tone: Tone) = FlowRow(
    Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalArrangement = Arrangement.spacedBy(4.dp), itemVerticalAlignment = Alignment.CenterVertically,
) {
    Text(title, style = NousType.section, color = LocalNousTheme.current.text, modifier = Modifier.padding(end = 8.dp))
    if (judgement.isNotEmpty()) TonePill(judgement, tone)
}

@Composable
private fun Tile(content: @Composable ColumnScope.() -> Unit) = Column(
    Modifier.fillMaxWidth().background(LocalNousTheme.current.surfaceHover, RoundedCornerShape(Dimens.tile)).padding(horizontal = 12.dp, vertical = 10.dp),
    verticalArrangement = Arrangement.spacedBy(4.dp), content = content,
)

/** How wide a page is between its edges. */
@Composable
internal fun pageRoom(): Dp = minOf(LocalConfiguration.current.screenWidthDp.dp - Dimens.edge * 2, LocalLine.current)

/** How wide the place of a part is, where it is not the inside of a card on a page. */
internal val LocalRoom = compositionLocalOf<Dp?> { null }

/** How wide a card is inside: 16 dp are kept free at each of its edges. */
@Composable
internal fun roomInCard(): Dp = LocalRoom.current ?: (pageRoom() - Dimens.edge * 2)

@Composable
private fun rows(host: us.fatykhov.nous.companion.ui.SurfaceHost, node: Node.Render, key: String): Pair<List<JsonObject>, Int?> {
    val (kept, omitted) = Functions.splitTruncation(((host.resolve(node.props[key], node.scope) as? JsonArray) ?: JsonArray(emptyList())).toList())
    return kept.mapNotNull { it as? JsonObject } to omitted
}

@Composable
private fun Omitted(omitted: Int?) { if (omitted != null) Text(Functions.omittedNote(omitted), style = NousType.small, color = LocalNousTheme.current.muted) }

/** A sentence may break: it does not decide whether a figure has room beside another one. */
private val mayBreak = object : LayoutModifier {
    override fun MeasureScope.measure(measurable: Measurable, constraints: Constraints): MeasureResult =
        measurable.measure(constraints).let { p -> layout(p.width, p.height) { p.placeRelative(0, 0) } }
    override fun IntrinsicMeasureScope.maxIntrinsicWidth(measurable: IntrinsicMeasurable, height: Int) = measurable.minIntrinsicWidth(height)
}

@Composable
fun MetricCardView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val tone = Chart.normalizeTone(host.resolve(node.props["tone"], node.scope))   // literal or {path}
    val trendPath = node.props.str("trend")?.trim()?.takeIf { it.isNotEmpty() }
    val series = trendPath?.let { host.resolve(JsonObject(mapOf("path" to JsonPrimitive(it))), node.scope) }?.let { Chart.readSeries(it) }
    val label = host.text(node.props["label"], node.scope)
    Tile {
        Column(Modifier.semantics(mergeDescendants = true) { }) {   // one stop for a screen reader
            Text(Figure.withUnit(host.text(node.props["value"], node.scope), host.text(node.props["unit"], node.scope)), style = NousType.figure, color = t.text)
            Text(label, style = NousType.pill, color = t.muted)
            host.text(node.props["delta"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.pill, color = t.toneInk(tone), modifier = mayBreak) }
        }
        host.text(node.props["caption"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.small, color = t.muted, modifier = mayBreak) }
        if (series != null) { if (series.ok && Chart.classify(Chart.seriesValues(series.points).map { it.v }) != us.fatykhov.nous.companion.core.Degenerate.EMPTY) SparkCanvas(label, series, tone, (node.props["trendline"] as? JsonPrimitive)?.content == "true", height = 32) else Text(series.reason ?: "There is no trend to show yet.", style = NousType.small, color = t.muted, modifier = mayBreak) }
        host.text(node.props["footnote"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.small, color = t.muted, modifier = mayBreak) }
    }
}

@Composable
fun ScoreCardView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val tone = Chart.normalizeTone(host.resolve(node.props["tone"], node.scope))
    val (items, omitted) = rows(host, node, "items")
    val cardFormat = node.props.str("format")
    val line = Modifier.widthIn(max = Dimens.line)   // a card can be wider than a text may run
    val prose = when (cardFormat) { "figure" -> false; "prose" -> true; else -> items.any { r -> val f = r.str("format"); f == "prose" || (f != "figure" && !Figure.isFigureValue(Functions.toDisplayString(r["value"]))) } }
    Tile {
        Head(host.text(node.props["title"], node.scope), host.text(node.props["status"], node.scope), tone)
        host.text(node.props["value"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(Figure.withUnit(it, host.text(node.props["unit"], node.scope)), style = NousType.figure, color = t.text) }
        host.text(node.props["caption"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.small, color = t.muted, modifier = line) }
        if (items.isNotEmpty()) Hairline()
        for (r in items) {
            val ink = t.toneInk(Chart.normalizeTone(r["tone"]))
            if (prose) Column(line) { Text(Functions.toDisplayString(r["label"]), style = NousType.small, color = t.muted); Text(Functions.toDisplayString(r["value"]), style = NousType.row, color = ink) }
            else ValueRow(Functions.toDisplayString(r["label"]), least = 36.dp) { Text(Functions.toDisplayString(r["value"]), style = NousType.rowValue, color = ink) }
        }
        Omitted(omitted)
        host.text(node.props["note"], node.scope).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.small, color = t.muted, modifier = line) }
    }
}

/** For rows at least [least] high: the free room above the first text and below the last does not count, as drawn. Large text leaves none. */
private fun Modifier.fromTextToText(least: Dp) = layout { rows, room ->
    val all = rows.measure(room)
    val free = ((least.roundToPx() - NousType.row.lineHeight.roundToPx()) / 2).coerceAtLeast(0)
    layout(all.width, all.height - 2 * free) { all.place(0, -free) }
}

@Composable
fun DeltaListView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val (items, omitted) = rows(host, node, "rows")
    val empty = node.props.str("emptyText")?.trim()?.takeIf { it.isNotEmpty() } ?: "nothing to report"
    Column(Modifier.widthIn(max = Dimens.line).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (items.isEmpty()) Text(empty, style = NousType.small, color = t.muted)   // an empty list is a STATE
        else Column(Modifier.fromTextToText(36.dp)) { for ((i, r) in items.withIndex()) {
            if (i > 0) Hairline()
            val from = Functions.toDisplayString(r["from"]); val to = Functions.toDisplayString(r["to"])
            val range = if (from.isNotEmpty() && to.isNotEmpty()) "$from to $to" else from.ifEmpty { to }
            ValueRow(Functions.toDisplayString(r["label"]), least = 36.dp) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(Functions.toDisplayString(r["delta"]), style = NousType.rowValue, color = t.toneInk(Chart.normalizeTone(r["tone"])))
                    if (range.isNotEmpty()) Text(range, style = NousType.small, color = t.muted)
                }
            }
        } }
        Omitted(omitted)
    }
}

@Composable
fun DataTableView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val columns = ((node.props["columns"] as? JsonArray) ?: JsonArray(emptyList())).mapNotNull { it as? JsonObject }.filter { !it.str("key").isNullOrEmpty() }.take(6)
    val (items, omitted) = rows(host, node, "rows")
    val empty = node.props.str("emptyText")?.trim()?.takeIf { it.isNotEmpty() } ?: "no rows"
    val header = remember(columns, t) { columns.map { Cell(AnnotatedString(it.str("label") ?: it.str("key")!!), single = true, t.muted) } }
    val ranged = columns.firstOrNull { !it.str("range").isNullOrEmpty() && it.str("align") != "end" }
    val cells = remember(items, columns, t) { items.map { r -> columns.map { c ->
        val s = Functions.toDisplayString(r[c.str("key")!!])
        Cell(AnnotatedString(s), single = c.str("align") == "end" || isToken(s), if ((c["secondary"] as? JsonPrimitive)?.content == "true") t.muted else t.text, if (c === ranged) RangeStrip.of(r[c.str("range")!!]) else null)
    } } }
    TableLayout(header, columns.map { if (it.str("align") == "end") TextAlign.End else TextAlign.Start }, cells, roomInCard()) {
        if (items.isEmpty()) Text(empty, style = NousType.small, color = t.muted)
        Omitted(omitted)
    }
}

@Composable
fun ChipRowView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val (items, omitted) = rows(host, node, "items")
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            for (r in items) {
                val ink = t.toneInk(Chart.normalizeTone(r["tone"]))
                FlowRow(Modifier.background(t.surfaceHover, RoundedCornerShape(16.dp)).padding(horizontal = 12.dp, vertical = 6.dp), horizontalArrangement = Arrangement.spacedBy(6.dp), itemVerticalAlignment = Alignment.CenterVertically) {
                    Text(Functions.toDisplayString(r["label"]), style = NousType.small, color = t.muted)
                    Text(Functions.toDisplayString(r["value"]), style = NousType.rowValue, color = ink)
                    Functions.toDisplayString(r["detail"]).takeIf { it.isNotEmpty() }?.let { Text(it, style = NousType.small, color = t.muted) }
                }
            }
        }
        Omitted(omitted)
    }
}
