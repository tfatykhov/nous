package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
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
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.core.Chart
import us.fatykhov.nous.companion.core.Degenerate
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.IV
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.ReadSeries
import us.fatykhov.nous.companion.core.Tone
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousTheme
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.str

/** F094 §3.1 renderer-owned states: a non-series or empty series says WHY, never a blank box. */
@Composable
private fun SeriesState(series: ReadSeries, kind: Degenerate): Boolean {
    val t = LocalNousTheme.current
    val msg = when {
        !series.ok -> "not a series (${series.shape})"
        kind == Degenerate.EMPTY -> series.reason ?: "no data"
        else -> return false
    }
    Text(msg, style = NousType.small, color = t.muted, modifier = Modifier.testTag("series-state"))
    return true
}

@Composable
private fun seriesOf(host: us.fatykhov.nous.companion.ui.SurfaceHost, node: Node.Render): ReadSeries =
    Chart.readSeries(host.resolve(JsonObject(mapOf("path" to JsonPrimitive(node.props.str("path") ?: ""))), node.scope))

/** Segments as "x,y x,y" strings from `:core` (same as the SVG), parsed back into a Path. */
private fun DrawScope.drawSegments(segments: List<String>, color: Color, width: Float, sx: Float, sy: Float) {
    for (seg in segments) {
        val pts = seg.split(' ').map { p -> val (x, y) = p.split(','); Offset(x.toFloat() * sx, y.toFloat() * sy) }
        if (pts.size == 1) drawCircle(color, radius = 2f * sx, center = pts[0])   // a lone reading is a dot: a one-point polyline strokes nothing
        else { val path = Path().apply { moveTo(pts[0].x, pts[0].y); for (p in pts.drop(1)) lineTo(p.x, p.y) }; drawPath(path, color, style = Stroke(width)) }
    }
}

/** The sparkline body shared by Sparkline and MetricCard (web: SparkSvg). */
@Composable
fun SparkCanvas(label: String, series: ReadSeries, tone: Tone, trendline: Boolean, height: Int = 40) {
    val t = LocalNousTheme.current
    val w = 260.0; val pad = 6.0
    val finite = Chart.seriesValues(series.points)
    val main = if (trendline) Chart.rollingMean(finite, Chart.trendWindow(series.points.size)) else finite
    val domain = Chart.yDomain((finite.map { it.v } + if (trendline) main.map { it.v } else emptyList()), zeroBase = false)
    val x = Chart.xScale(series.points.size, w, pad); val y = Chart.yScale(domain, height.toDouble(), pad)
    val raw = if (trendline) Chart.lineSegments(finite, x, y) else emptyList()
    val segs = Chart.lineSegments(main, x, y)
    val focus = Chart.focusStartIndex(series.points, series.focusFrom)
    val last = finite.lastOrNull()
    val lastIsolated = finite.size == 1 || (finite.size > 1 && finite[finite.size - 1].i != finite[finite.size - 2].i + 1)
    Canvas(modifier = Modifier.fillMaxWidth().height(height.dp).testTag("sparkline").semantics { contentDescription = label.ifEmpty { "Trend" }; role = Role.Image }) {
        val sx = size.width / w.toFloat(); val sy = size.height / height.toFloat()
        if (focus != null) drawRect(t.accentGlow, topLeft = Offset(x(focus).toFloat() * sx, 0f), size = size.copy(width = size.width - x(focus).toFloat() * sx))
        if (domain.zeroBreak) drawLine(t.muted, Offset(0f, size.height), Offset(6f * sx, size.height - 4f * sy), strokeWidth = 1f)   // `~` break marker
        drawSegments(raw, t.tone(tone).copy(alpha = 0.35f), 1.5f * sx, sx, sy)
        drawSegments(segs, t.tone(tone), 2f * sx, sx, sy)
        if (last != null && !lastIsolated) drawCircle(t.tone(tone), radius = 3f * sx, center = Offset(x(last.i).toFloat() * sx, y(last.v).toFloat() * sy))   // end dot, skipped when already a lone dot
    }
}

@Composable
fun SparklineView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val series = seriesOf(host, node)
    val values = Chart.seriesValues(series.points).map { it.v }
    val kind = Chart.classify(values)
    val tone = Chart.normalizeTone(node.props["tone"])
    val label = Functions.toDisplayString(node.props["label"])
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Text(label, style = NousType.small, color = t.muted, modifier = Modifier.weight(1f))
            values.lastOrNull()?.let { Text(Chart.formatTick(it) + series.unit, style = NousType.rowValue, color = t.text) }
        }
        if (!SeriesState(series, kind)) SparkCanvas(label, series, tone, (node.props["trendline"] as? JsonPrimitive)?.content == "true")
        val dropped = Chart.countDropped(series.points, listOf("v"))
        if (dropped > 0) Text("$dropped reading${if (dropped == 1) "" else "s"} missing", style = NousType.small, color = t.muted)
        series.downsampledFrom?.let { Text("downsampled from $it", style = NousType.small, color = t.muted) }
    }
}

@Composable
fun LineChartView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val series = seriesOf(host, node)
    val specs = ((node.props["series"] as? JsonArray) ?: JsonArray(emptyList())).mapNotNull { it as? JsonObject }.filter { it.str("key") != null }.take(4)
    val all = specs.flatMap { s -> Chart.seriesValues(series.points, s.str("key")!!).map { it.v } }
    val kind = Chart.classify(all)
    val domain = Chart.yDomain(all, zeroBase = false)
    val w = 320.0; val h = 160.0; val padL = 34.0; val padR = 8.0; val padT = if (node.props.str("yLabel") != null) 20.0 else 8.0; val padB = 22.0
    val px: (Int) -> Double = { i -> val usable = w - padL - padR; if (series.points.size <= 1) padL + usable / 2 else padL + usable * i / (series.points.size - 1) }
    val py: (Double) -> Double = { v -> val usable = h - padT - padB; val span = (domain.max - domain.min).let { if (it == 0.0) 1.0 else it }; padT + usable * (1 - (v - domain.min) / span) }
    val label = Functions.toDisplayString(node.props["label"])
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        if (label.isNotEmpty()) Text(label, style = NousType.small, color = t.muted)
        if (!SeriesState(series, kind)) Canvas(modifier = Modifier.fillMaxWidth().height(160.dp).testTag("linechart").semantics { contentDescription = label.ifEmpty { "Line chart" }; role = Role.Image }) {
            val sx = size.width / w.toFloat(); val sy = size.height / h.toFloat()
            for (tick in Chart.ticks(domain, 3)) { val yy = py(tick).toFloat() * sy; drawLine(t.chartGrid, Offset(padL.toFloat() * sx, yy), Offset(size.width - padR.toFloat() * sx, yy), 1f) }
            specs.forEachIndexed { si, s ->
                val tone = Chart.normalizeTone(s["tone"])
                val color = if (tone != Tone.NEUTRAL) t.tone(tone) else t.token("series-${Chart.seriesSlot(si)}")
                drawSegments(Chart.lineSegments(Chart.seriesValues(series.points, s.str("key")!!), px, py), color, 2f * sx, sx, sy)
            }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            specs.forEachIndexed { si, s -> val tone = Chart.normalizeTone(s["tone"]); val c = if (tone != Tone.NEUTRAL) t.tone(tone) else t.token("series-${Chart.seriesSlot(si)}")
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) { Box(Modifier.width(12.dp).height(3.dp).background(c)); Text(s.str("label") ?: s.str("key")!!, style = NousType.small, color = t.muted) } }
        }
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) { for (tick in Chart.ticks(domain, 3).reversed()) Text(Chart.formatTick(tick) + series.unit, style = NousType.small, color = t.chartAxis) }
    }
}

@Composable
fun BarChartView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val series = seriesOf(host, node)
    val bars = Chart.seriesValues(series.points).map { p -> Functions.toDisplayString(series.points[p.i]["t"]) to p.v }
    val kind = Chart.classify(bars.map { it.second })
    val domain = Chart.yDomain(bars.map { it.second }, zeroBase = true)   // F094: zero-based is normative for bars
    val maxAbs = maxOf(Math.abs(domain.min), Math.abs(domain.max)).let { if (it == 0.0) 1.0 else it }
    val tone = Chart.normalizeTone(node.props["tone"])
    val label = Functions.toDisplayString(node.props["label"])
    val room = roomInCard(); val measurer = rememberTextMeasurer(); val density = LocalDensity.current
    fun widest(texts: List<String>, style: TextStyle) = with(density) { texts.maxOf { measurer.measure(it, style, softWrap = false).size.width }.toDp() }
    Column(modifier = Modifier.fillMaxWidth().widthIn(max = room), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        if (label.isNotEmpty()) Text(label, style = NousType.small, color = t.muted)
        if (!SeriesState(series, kind)) {
            // A negative bar is as long as its magnitude (zero-based, §3) and must
            // never read as positive: the web hatches it and prints the signed value.
            // Here: a hollow bar (outline, dimmed fill) plus the signed label — the
            // vertical layout previously showed only the category, so −10 and +10
            // were identical (codex P1).
            @Composable fun bar(v: Double, m: Modifier) = Box(
                if (v < 0) m.background(t.tone(tone).copy(alpha = 0.25f), RoundedCornerShape(4.dp)).border(1.dp, t.tone(tone), RoundedCornerShape(4.dp))
                else m.background(t.tone(tone), RoundedCornerShape(4.dp)),
            )
            val numbers = bars.map { Chart.formatTick(it.second) }; val ends = bars.map { it.first.takeLast(5) }
            // Upright only while every number and every name has its room at its bar.
            if (node.props.str("orientation") == "horizontal" || (widest(numbers + ends, NousType.small) + 4.dp) * bars.size > room) {
                val names = maxOf(76.dp, widest(bars.map { it.first }, NousType.row)); val values = maxOf(52.dp, widest(numbers, NousType.rowValue))
                val beside = names + values <= room * 0.6f   // else the bar goes under its name
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { bars.forEachIndexed { i, (cat, v) ->
                    val line = Modifier.fillMaxWidth((Math.abs(v) / maxAbs).toFloat().coerceIn(0f, 1f)).height(12.dp)
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                        Text(cat, style = NousType.row, color = t.text, modifier = if (beside) Modifier.width(names) else Modifier.weight(1f))
                        if (beside) Box(Modifier.weight(1f)) { bar(v, line) }
                        Text(numbers[i], style = NousType.rowValue, color = t.text, textAlign = TextAlign.End, modifier = Modifier.width(values))
                    }
                    if (!beside) bar(v, line)
                } }
            } else Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(4.dp), verticalAlignment = Alignment.Bottom) { bars.forEachIndexed { i, (_, v) ->
                Column(Modifier.weight(1f), horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(numbers[i], style = NousType.small, color = t.text)
                    bar(v, Modifier.fillMaxWidth().height((100 * Math.abs(v) / maxAbs).toFloat().coerceIn(0f, 100f).dp))
                    Text(ends[i], style = NousType.small, color = t.chartAxis)
                }
            } }
        }
    }
}
