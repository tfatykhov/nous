package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.core.Chart
import us.fatykhov.nous.companion.core.Degenerate
import us.fatykhov.nous.companion.core.Figure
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

private const val NO_FIGURES = "This chart has no figures yet."

/** F094 §3.1 renderer-owned states: a non-series or empty series says WHY, never a blank box. */
@Composable
private fun SeriesState(series: ReadSeries, kind: Degenerate): Boolean {
    val t = LocalNousTheme.current
    val msg = when {
        !series.ok -> NO_FIGURES
        kind == Degenerate.EMPTY -> series.reason ?: NO_FIGURES
        else -> return false
    }
    Text(msg, style = NousType.small, color = t.muted, modifier = Modifier.testTag("series-state"))
    return true
}

@Composable
private fun seriesOf(host: us.fatykhov.nous.companion.ui.SurfaceHost, node: Node.Render): ReadSeries =
    Chart.readSeries(host.resolve(JsonObject(mapOf("path" to JsonPrimitive(node.props.str("path") ?: ""))), node.scope))

/** Segments as "x,y x,y" strings from `:core` (same as the SVG), parsed back into a Path. */
private fun DrawScope.drawSegments(segments: List<String>, color: Color, stroke: Stroke, sx: Float, sy: Float) {
    for (seg in segments) {
        val pts = seg.split(' ').map { p -> val (x, y) = p.split(','); Offset(x.toFloat() * sx, y.toFloat() * sy) }
        if (pts.size == 1) drawCircle(color, radius = maxOf(2f * sx, stroke.width), center = pts[0])   // a lone reading is a dot: a one-point polyline strokes nothing
        else { val path = Path().apply { moveTo(pts[0].x, pts[0].y); for (p in pts.drop(1)) lineTo(p.x, p.y) }; drawPath(path, color, style = stroke) }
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
        drawSegments(raw, t.tone(tone).copy(alpha = 0.35f), Stroke(1.5f * sx), sx, sy)
        drawSegments(segs, t.tone(tone), Stroke(2f * sx), sx, sy)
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
            values.lastOrNull()?.let { Text(Figure.withUnit(Chart.formatTick(it), series.unit), style = NousType.rowValue, color = t.text) }
        }
        if (!SeriesState(series, kind)) SparkCanvas(label, series, tone, (node.props["trendline"] as? JsonPrimitive)?.content == "true")
        val dropped = Chart.countDropped(series.points, listOf("v"))
        if (dropped > 0) Text("$dropped reading${if (dropped == 1) "" else "s"} missing", style = NousType.small, color = t.muted)
        series.downsampledFrom?.let { Text("Shown with fewer points.", style = NousType.small, color = t.muted) }
    }
}

/** The lines of a chart differ by more than their colour: the first is thick, the others are thinner and dashed, dotted, or both in turn. */
private fun DrawScope.lineStroke(si: Int): Stroke {
    val dashes = listOf(null, listOf(6f, 5f), listOf(0.1f, 5f), listOf(8f, 5f, 0.1f, 5f))[si]   // the round ends make a dot of the shortest
    return Stroke((if (si == 0) 3.dp else 2.dp).toPx(), cap = StrokeCap.Round, join = StrokeJoin.Round, pathEffect = dashes?.let { d -> PathEffect.dashPathEffect(FloatArray(d.size) { d[it] * density }) })
}

/** As drawn: round values at the left of their lines, the first, the middle and the last label below, each line's name at its end, or in a legend when the names have no room there. */
@Composable
fun LineChartView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val series = seriesOf(host, node)
    val specs = ((node.props["series"] as? JsonArray) ?: JsonArray(emptyList())).mapNotNull { it as? JsonObject }.filter { it.str("key") != null }.take(4)
    val lines = specs.map { s -> (s.str("label") ?: s.str("key")!!).replace('\n', ' ') to Chart.seriesValues(series.points, s.str("key")!!) }
    val values = lines.flatMap { (_, line) -> line.map { it.v } }
    val label = Functions.toDisplayString(node.props["label"]); val yLabel = Functions.toDisplayString(node.props["yLabel"])
    val tight = ' ' !in Figure.withUnit("0", series.unit)   // "€5" and "5%" at the lines, a unit that is a word once above them
    fun joined(vararg texts: String) = texts.filter { it.isNotEmpty() }.distinct().joinToString(", ")
    // One stop for a screen reader: everything that is drawn, as a sentence.
    val spoken = if (values.isEmpty()) Modifier else Modifier.testTag("linechart").clearAndSetSemantics { contentDescription = Chart.lineWords(joined(label, yLabel), series.points, lines, series.unit); role = Role.Image }
    Column(Modifier.fillMaxWidth().then(spoken), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        if (label.isNotEmpty()) Text(label, style = NousType.small, color = t.muted)
        if (!SeriesState(series, Chart.classify(values))) {
            joined(yLabel, if (tight) "" else series.unit).let { if (it.isNotEmpty()) Text(it, style = NousType.small, color = t.chartAxis) }
            LinePlot(series.points, lines, if (tight) series.unit else "") { si -> Chart.normalizeTone(specs[si]["tone"]).let { if (it == Tone.NEUTRAL) t.token("series-${Chart.seriesSlot(si)}") else t.tone(it) } }
        }
    }
}

/**
 * Everything stands where the measured texts leave room, so none is cut off or covers another at any text size. Numbers are dp, from the left also where the phone's language starts at the right.
 * A line without a name is not named. With [onPick], a finger on the drawing names the nearest point, and [picked] is marked.
 */
@Composable
internal fun LinePlot(points: List<JsonObject>, lines: List<Pair<String, List<IV>>>, unit: String, tall: Int = 120, picked: Int? = null, onPick: ((Int) -> Unit)? = null, color: (Int) -> Color) = CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Ltr) {
    BoxWithConstraints(Modifier.fillMaxWidth()) {
        val t = LocalNousTheme.current; val density = LocalDensity.current.density; val measurer = rememberTextMeasurer()
        fun wide(text: String, style: TextStyle = NousType.small) = measurer.measure(text, style, softWrap = false).size.width / density.toDouble()
        fun high(style: TextStyle = NousType.small) = measurer.measure("0", style).size.height / density.toDouble()
        val room = (if (constraints.hasBoundedWidth) maxWidth else roomInCard()).value.toDouble()

        val axis = Chart.axis(lines.flatMap { (_, line) -> line.map { it.v } }); val low = axis.first().toDouble(); val high = axis.last().toDouble()
        val marks = Chart.axisTexts(axis).map { Figure.withUnit(it, unit) }; val marksEnd = marks.maxOf { wide(it) }.takeIf { it <= room / 2 }   // null: no room beside the chart
        val left = if (marksEnd == null) 0.0 else marksEnd + 8
        val top = maxOf(12.0, high() / 2); val bottom = top + tall
        fun y(v: Double) = bottom - tall * ((v - low) / (high - low))

        val styles = lines.indices.map { if (it == 0) NousType.count else NousType.small }
        val names = lines.indices.maxOf { wide(lines[it].first, styles[it]) }
        val named = points.size > 1 && names > 0 && names <= room / 3 && lines.all { (_, line) -> line.lastOrNull()?.i == points.lastIndex } && Chart.namesFit(lines.map { (_, line) -> y(line.last().v) }, high())
        val right = maxOf(left, room - if (named) names + 11 else 6.0)
        fun x(i: Int) = if (points.size == 1) (left + right) / 2 else left + (right - left) * i / points.lastIndex

        val below = Chart.xLabels(points); val places = Chart.xPlaces(below.map { x(it.first) }, below.map { wide(it.second) }, left, room)
        val drawn = lines.map { (_, line) -> Chart.lineSegments(line, ::x, ::y) }
        @Composable fun put(text: String, x: Double, y: Double, style: TextStyle = NousType.small, color: Color = t.chartAxis) =
            Text(text, style = style, color = color, softWrap = false, modifier = Modifier.offset(x.dp, y.dp))
        Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
            val touch = if (onPick == null) Modifier else Modifier.pointerInput(points, left, right, density) {
                fun pick(at: Offset) = onPick(points.indices.minBy { Math.abs(x(it) * density - at.x) })
                coroutineScope {
                    launch { detectTapGestures { pick(it) } }
                    detectHorizontalDragGestures(onDragStart = ::pick) { change, _ -> pick(change.position) }
                }
            }
            Box(touch.width(room.dp).height((bottom + high() / 2 + if (places.isNullOrEmpty()) 0.0 else high()).dp)) {
                Canvas(Modifier.matchParentSize()) {
                    fun at(x: Double, y: Double) = Offset(x.toFloat() * density, y.toFloat() * density)
                    for (tick in axis) drawLine(t.chartGrid, at(left, y(tick.toDouble())), at(right, y(tick.toDouble())), 1.dp.toPx())
                    if (picked != null) drawLine(t.chartAxis, at(x(picked), top), at(x(picked), bottom), 1.dp.toPx())
                    for (si in lines.indices.reversed()) {   // the first line on top
                        val ink = color(si); if (lines[si].second.isEmpty()) continue
                        drawSegments(drawn[si], ink, lineStroke(si), density, density)
                        val end = if (picked == null) lines[si].second.last() else lines[si].second.find { it.i == picked } ?: continue
                        val dot = at(x(end.i), y(end.v))
                        drawCircle(t.surface, 6.dp.toPx(), dot); drawCircle(ink, 5.dp.toPx(), dot); if (si > 0) drawCircle(t.surface, 2.5.dp.toPx(), dot)
                    }
                }
                if (marksEnd != null) marks.forEachIndexed { i, mark -> put(mark, marksEnd - wide(mark), y(axis[i].toDouble()) - high() / 2) }
                places?.forEach { (k, x) -> put(below[k].second, x, bottom + high() / 2) }
                if (named) lines.forEachIndexed { i, (name, line) -> put(name, right + 11, y(line.last().v) - high(styles[i]) / 2, styles[i], if (i == 0) t.text else t.muted) }
            }
            if (places == null) Text(Chart.span(below), style = NousType.small, color = t.chartAxis)
            if (!named && names > 0) FlowRow(itemVerticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                lines.forEachIndexed { si, (name, _) -> Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Canvas(Modifier.width(32.dp).height(4.dp)) { val end = 2.dp.toPx(); drawPath(Path().apply { moveTo(end, center.y); lineTo(size.width - end, center.y) }, color(si), style = lineStroke(si)) }
                    Text(name, style = styles[si], color = if (si == 0) t.text else t.muted)
                } }
            }
        }
    }
}

/** Of a day under an upright bar the year is left out; every other name stands whole. */
private val ISO_DAY = Regex("^\\d{4}-(?=\\d{2}-\\d{2}$)")

@Composable
fun BarChartView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val series = seriesOf(host, node)
    val bars = Chart.seriesValues(series.points).map { p -> Functions.toDisplayString(series.points[p.i]["t"]) to p.v }
    val kind = Chart.classify(bars.map { it.second })
    val label = Functions.toDisplayString(node.props["label"])
    val room = roomInCard()
    Column(modifier = Modifier.fillMaxWidth().widthIn(max = room), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        if (label.isNotEmpty()) Text(label, style = NousType.small, color = t.muted)
        if (!SeriesState(series, kind)) BarPlot(
            bars.map { it.first }, bars.map { it.first.replace(ISO_DAY, "") }, bars.map { it.second }, bars.map { Figure.withUnit(Chart.formatTick(it.second), series.unit) },
            t.tone(Chart.normalizeTone(node.props["tone"])), room, lying = node.props.str("orientation") == "horizontal",
        )
    }
}

/**
 * The bars of a card and of a reply, all from zero (F094). Upright only while every number and every name ([below])
 * has its room at its bar and none has less than [least]. With [signed], bars of both signs start at one line;
 * without, each is as long as its magnitude. Either way a negative one must never read as positive: it is hollow and
 * its number has its sign. A null is a gap: a number and no bar.
 */
@Composable
internal fun BarPlot(
    names: List<String>, below: List<String>, values: List<Double?>, numbers: List<String>, color: Color, room: Dp,
    lying: Boolean = false, signed: Boolean = false, least: Dp = 0.dp, high: Dp = 100.dp,
) {
    val t = LocalNousTheme.current; val measurer = rememberTextMeasurer(); val density = LocalDensity.current
    fun widest(texts: List<String>, style: TextStyle) = with(density) { texts.maxOf { measurer.measure(it, style, softWrap = false).size.width }.toDp() }
    val known = values.filterNotNull()
    val under = if (signed) known.maxOfOrNull { -it }?.coerceAtLeast(0.0) ?: 0.0 else 0.0
    val over = (known.maxOfOrNull { if (signed) it else Math.abs(it) }?.coerceAtLeast(0.0) ?: 0.0).let { if (it + under == 0.0) 1.0 else it }
    /** Of the whole length, from the lowest to the highest. */
    fun part(v: Double) = (v / (over + under)).toFloat().coerceIn(0f, 1f)
    @Composable fun bar(v: Double, m: Modifier) = Box(
        if (v < 0) m.background(color.copy(alpha = 0.25f), RoundedCornerShape(4.dp)).border(1.dp, color, RoundedCornerShape(4.dp))
        else m.background(color, RoundedCornerShape(4.dp)),
    )
    if (lying || maxOf(widest(numbers + below, NousType.small) + 4.dp, least) * names.size > room) {
        val nameRoom = maxOf(76.dp, widest(names, NousType.row)); val numberRoom = maxOf(52.dp, widest(numbers, NousType.rowValue))
        val beside = nameRoom + numberRoom <= room * 0.6f   // else the bar goes under its name
        Column(verticalArrangement = Arrangement.spacedBy(10.dp)) { names.forEachIndexed { i, name ->
            val v = values[i]
            @Composable fun line(m: Modifier) = Row(m.height(12.dp)) {
                @Composable fun half(most: Double, there: Boolean, at: Alignment) {
                    if (most > 0) Box(Modifier.weight(part(most).coerceAtLeast(0.001f)).fillMaxHeight(), at) {
                        if (v != null && there) bar(v, Modifier.fillMaxWidth((Math.abs(v) / most).toFloat().coerceIn(0f, 1f)).fillMaxHeight())
                    }
                }
                half(under, there = v != null && v < 0, Alignment.CenterEnd)
                if (under > 0) Box(Modifier.width(1.dp).fillMaxHeight().background(t.chartAxis))
                half(over, there = v != null && (v >= 0 || !signed), Alignment.CenterStart)
            }
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                Text(name, style = NousType.row, color = t.text, modifier = if (beside) Modifier.width(nameRoom) else Modifier.weight(1f))
                if (beside) line(Modifier.weight(1f))
                Text(numbers[i], style = NousType.rowValue, color = t.text, textAlign = TextAlign.End, modifier = Modifier.width(minOf(numberRoom, room * 0.6f)))
            }
            if (!beside) line(Modifier.fillMaxWidth())
        } }
    } else {
        val line = with(density) { measurer.measure("0", NousType.small).size.height.toDp() }
        val above = line + high * part(over); val beneath = if (under > 0) line + high * part(under) else 0.dp
        val zero = if (signed) Modifier.drawBehind { above.toPx().let { y -> drawLine(t.chartAxis, Offset(0f, y), Offset(size.width, y), 1.dp.toPx()) } } else Modifier
        Row(Modifier.fillMaxWidth().then(zero), horizontalArrangement = Arrangement.spacedBy(4.dp)) { names.indices.forEach { i ->
            val v = values[i]; val hangs = signed && v != null && v < 0
            val shape = if (v == null) Modifier else Modifier.widthIn(max = if (signed) 56.dp else Dp.Unspecified).fillMaxWidth().height(high * part(Math.abs(v)))
            @Composable fun number() = Text(numbers[i], style = NousType.small, color = t.text)
            Column(Modifier.weight(1f), horizontalAlignment = Alignment.CenterHorizontally) {
                Column(Modifier.height(above), Arrangement.Bottom, Alignment.CenterHorizontally) { if (!hangs) { number(); if (v != null) bar(v, shape) } }
                if (under > 0) Column(Modifier.height(beneath), horizontalAlignment = Alignment.CenterHorizontally) { if (hangs) { bar(v!!, shape); number() } }
                Text(below[i], style = NousType.small, color = t.chartAxis)
            }
        } }
    }
}
