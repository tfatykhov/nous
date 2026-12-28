package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.BlendMode
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.CompositingStrategy
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.core.Inline
import us.fatykhov.nous.companion.core.RangeStrip
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.NousType

/** The web's `td`/`th` horizontal cell padding (`0.5rem`), which a Compose `Row` has no equivalent of. */
internal val CELL_PAD = 6.dp
/** A prose column wraps past this; a figure/date/id column wraps only past [CELL_MAX]. */
private val PROSE_MAX = 220.dp
/** What a prose column keeps when the table would get wider than [TABLE_MAX_PX]. */
private val PROSE_MIN = 96.dp
/** The most a column asks for. */
private val CELL_MAX = 600.dp
/** How wide a strip of the usual range is, and how far it stands from its text. */
private val STRIP_LEAST = 72.dp
private val STRIP_MOST = 160.dp
private val STRIP_GAP = 8.dp
/** Up to this width, in pixels, Compose has room for any height. Past it a long table would end the app. */
private const val TABLE_MAX_PX = 8_190

/** [text] as it is drawn. [single]: a figure, a date, an id or a name of a column, which is not broken. [strip] stands beside or under it. */
internal class Cell(val text: AnnotatedString, val single: Boolean, val color: Color, val strip: RangeStrip? = null)

internal fun isToken(s: String) = !s.any { it.isWhitespace() }

/** [above]: how many of the first columns stand above the others. [widths]: of the columns that are shown. [words]: of the texts that have a strip beside them, null when strips stand under them. */
internal class TableWidths(val above: Int, val widths: List<Dp>, val words: Dp? = null)

/**
 * Column widths the way `table-layout: auto` sizes them: each column is as wide as its widest cell, where a
 * single cell is measured UNWRAPPED and not broken up to CELL_MAX: equal-weight columns split "0.018581" into
 * "0.0185 / 81" and "(−0.0%)" into "(−0.0% / )", which misread as two values (Bitsgap app on the emulator). A
 * prose cell caps at PROSE_MAX and wraps at spaces. If the columns fit they stretch to fill, like `width: 100%`;
 * if not, the table scrolls inside its own box, like `.scroll`. In large text the name goes above its figures
 * first, and only the rest has to fit. The first of [rows] holds the names of the columns. [wide] is the width of
 * a text on one line and is asked only for one that is not [known]: a reply that grows brings its whole table again.
 * Strips stand beside their texts when the whole table fits like that with no text broken, else under them: in one table all alike.
 */
internal fun tableWidths(columns: Int, rows: List<List<Cell>>, available: Dp, most: Dp, largeText: Boolean, known: MutableMap<Pair<Boolean, AnnotatedString>, Dp>, wide: (isName: Boolean, AnnotatedString) -> Dp): TableWidths {
    val raw = Array(columns) { 0.dp }; val least = Array(columns) { 0.dp }; val whole = Array(columns) { 0.dp }; var words = 0.dp; val strips = mutableSetOf<Int>()
    rows.forEachIndexed { r, row -> row.forEachIndexed { i, cell ->
        val w = known.getOrPut((r == 0) to cell.text) { wide(r == 0, cell.text) }
        whole[i] = maxOf(whole[i], w)
        raw[i] = maxOf(raw[i], minOf(w, if (cell.single) CELL_MAX else PROSE_MAX))
        least[i] = maxOf(least[i], minOf(w, if (cell.single) CELL_MAX else PROSE_MIN))
        if (cell.strip != null) { strips += i; words = maxOf(words, w) }
    } }
    fun List<Dp>.total() = fold(0.dp) { a, b -> a + b }
    strips.singleOrNull()?.let { at ->
        val beside = whole.mapIndexed { i, w -> CELL_PAD * 2 + if (i == at) maxOf(w, words + STRIP_GAP + STRIP_LEAST) else w }
        val total = beside.total()
        if (total <= available) return TableWidths(0, beside.map { it * (available / total) }, words)
        raw[at] = maxOf(raw[at], STRIP_LEAST); least[at] = maxOf(least[at], STRIP_LEAST)
    }
    var all = raw.map { it + CELL_PAD * 2 }
    val above = if (largeText && columns > 1 && all.total() > available) 1 else 0
    if (all.drop(above).total() > most) {
        all = least.map { it + CELL_PAD * 2 }
        var total = 0.dp
        all = all.take(above) + all.drop(above).takeWhile { total += it; total <= most }
    }
    val beside = all.drop(above); val total = beside.total()
    return TableWidths(above, List(above) { available } + if (total.value > 0f && total < available) beside.map { it * (available / total) } else beside)
}

/** The usual range as a band and the reading as a dot, low at the left in every language. The words beside it say the same, so a screen reader passes over it. */
@Composable
private fun Strip(strip: RangeStrip, modifier: Modifier) {
    val t = LocalNousTheme.current
    // A layer of its own: the ring around the dot is cut out, and so has the colour of any ground.
    Canvas(modifier.widthIn(max = STRIP_MOST).fillMaxWidth().height(14.dp).graphicsLayer { compositingStrategy = CompositingStrategy.Offscreen }) {
        val edge = 7.dp.toPx(); val wide = size.width - edge * 2; val middle = size.height / 2   // no dot is cut off
        fun bar(from: Double, to: Double, high: Float, color: Color) =
            drawRoundRect(color, Offset(edge + (from * wide).toFloat(), middle - high / 2), Size(((to - from) * wide).toFloat().coerceAtLeast(2.dp.toPx()), high), CornerRadius(high / 2))
        bar(0.0, 1.0, 2.dp.toPx(), t.border)
        bar(strip.from, strip.to, 8.dp.toPx(), t.field)
        val dot = Offset(edge + (strip.dot * wide).toFloat(), middle)
        drawCircle(Color.Black, 7.dp.toPx(), dot, blendMode = BlendMode.Clear)
        drawCircle(t.tone(strip.tone), 5.dp.toPx(), dot)
    }
}

/** The table of a card and of a reply. [ends]: where the texts of a column stand. [oneStop]: a screen reader reads a row as a whole. [foot] stands below the last one. */
@Composable
internal fun TableLayout(header: List<Cell>, ends: List<TextAlign>, rows: List<List<Cell>>, available: Dp, oneStop: Boolean = false, foot: @Composable ColumnScope.() -> Unit = {}) {
    val measurer = rememberTextMeasurer(); val density = LocalDensity.current
    val known = remember(measurer, density) { HashMap<Pair<Boolean, AnnotatedString>, Dp>() }
    val columns = maxOf(header.size, rows.maxOfOrNull { it.size } ?: 0)
    val t = remember(header, rows, available, density) {
        tableWidths(columns, listOf(header) + rows, available, with(density) { TABLE_MAX_PX.toDp() }, density.fontScale >= 1.5f, known) { isName, text ->
            with(density) { measurer.measure(text, if (isName) NousType.pill else NousType.row, softWrap = false).size.width.toDp() }
        }
    }
    val above = t.above; val widths = t.widths
    @Composable fun One(cells: List<Cell>, i: Int, style: TextStyle, modifier: Modifier = Modifier) {
        val cell = cells.getOrNull(i) ?: return
        val single = i >= above && cell.single
        val capped = single && widths[i] >= CELL_MAX + CELL_PAD * 2   // prose is never cut, however far its column is stretched
        @Composable fun Words(place: Modifier) = Text(
            cell.text, style = style, color = cell.color, softWrap = !single || capped, maxLines = if (capped) 20 else Int.MAX_VALUE,
            overflow = if (capped) TextOverflow.Ellipsis else TextOverflow.Clip, textAlign = if (i >= above) ends.getOrElse(i) { TextAlign.Start } else TextAlign.Start, modifier = place,
        )
        val place = Modifier.width(widths[i]).padding(start = if (i <= above) 0.dp else CELL_PAD, end = if (i < above || i == widths.lastIndex) 0.dp else CELL_PAD).then(modifier)
        when {
            cell.strip == null -> Words(place)
            t.words == null -> Column(place, verticalArrangement = Arrangement.spacedBy(2.dp)) { Words(Modifier); Strip(cell.strip, Modifier) }
            else -> Row(place, Arrangement.spacedBy(STRIP_GAP), Alignment.CenterVertically) { Words(Modifier.width(t.words)); Strip(cell.strip, Modifier.weight(1f, fill = false)) }
        }
    }
    @Composable fun Line(cells: List<Cell>, style: TextStyle, modifier: Modifier, inCell: Modifier = Modifier) = Column(if (oneStop) modifier.semantics(mergeDescendants = true) {} else modifier) {
        for (i in 0 until above) One(cells, i, style, inCell)
        Row { for (i in above until minOf(widths.size, cells.size)) One(cells, i, style, inCell) }
    }
    Column {
        Column(modifier = Modifier.widthIn(max = available).horizontalScroll(rememberScrollState())) {
            Column(modifier = Modifier.width(widths.drop(above).fold(0.dp) { a, b -> a + b })) {
                Line(header, NousType.pill, Modifier, Modifier.padding(vertical = 3.dp))
                Hairline()
                rows.forEachIndexed { r, cells ->
                    Line(cells, NousType.row, Modifier.padding(vertical = 8.dp))
                    if (r < rows.lastIndex) Hairline()   // web: border-bottom on every row but the last
                }
                foot()
            }
        }
        val left = columns - widths.size
        if (left > 0) Text("$left more ${if (left == 1) "column is" else "columns are"} not shown.", style = NousType.small, color = LocalNousTheme.current.muted)
    }
}

/** A table in a reply. Every row is one stop for a screen reader. */
@Composable
internal fun ReplyTable(table: Block.Table, onLink: (String) -> Unit) {
    val t = LocalNousTheme.current
    // The same words stay the same object while the reply grows, so they are neither measured nor drawn again.
    val made = remember(t, onLink) { HashMap<Pair<Color, List<Inline>>, AnnotatedString>() }
    fun cell(words: List<Inline>, color: Color, single: Boolean) = made.getOrPut(color to words) { inlineText(words, t, onLink) }.let { Cell(it, single || isToken(it.text), color) }
    val header = remember(made, table) { table.header.map { cell(it, t.muted, false) } }
    val rows = remember(made, table) { table.cells.map { row -> row.mapIndexed { i, words -> cell(words, t.text, table.alignment.getOrNull(i) == Block.Align.RIGHT) } } }
    val ends = table.alignment.map { when (it) { Block.Align.LEFT -> TextAlign.Start; Block.Align.CENTER -> TextAlign.Center; Block.Align.RIGHT -> TextAlign.End } }
    BoxWithConstraints { TableLayout(header, ends, rows, maxWidth, oneStop = true) }
}
