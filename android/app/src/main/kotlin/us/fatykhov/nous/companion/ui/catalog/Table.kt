package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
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
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.NousType

/** The web's `td`/`th` horizontal cell padding (`0.5rem`), which a Compose `Row` has no equivalent of. */
private val CELL_PAD = 6.dp
/** A prose column wraps past this; a figure/date/id column wraps only past [CELL_MAX]. */
private val PROSE_MAX = 220.dp
/** What a prose column keeps when the table would get wider than [TABLE_MAX_PX]. */
private val PROSE_MIN = 96.dp
/** The most a column asks for. */
private val CELL_MAX = 600.dp
/** Up to this width, in pixels, Compose has room for any height. Past it a long table would end the app. */
private const val TABLE_MAX_PX = 8_190

/** [text] as it is drawn. [single]: a figure, a date, an id or a name of a column, which is not broken. */
internal class Cell(val text: AnnotatedString, val single: Boolean, val color: Color)

internal fun isToken(s: String) = !s.any { it.isWhitespace() }

/** [above]: how many of the first columns stand above the others. [widths]: of the columns that are shown. */
internal class TableWidths(val above: Int, val widths: List<Dp>)

/**
 * Column widths the way `table-layout: auto` sizes them: each column is as wide as its widest cell, where a
 * single cell is measured UNWRAPPED and not broken up to CELL_MAX: equal-weight columns split "0.018581" into
 * "0.0185 / 81" and "(−0.0%)" into "(−0.0% / )", which misread as two values (Bitsgap app on the emulator). A
 * prose cell caps at PROSE_MAX and wraps at spaces. If the columns fit they stretch to fill, like `width: 100%`;
 * if not, the table scrolls inside its own box, like `.scroll`. In large text the name goes above its figures
 * first, and only the rest has to fit. The first of [rows] holds the names of the columns. [wide] is the width of
 * a text on one line and is asked only for one that is not [known]: a reply that grows brings its whole table again.
 */
internal fun tableWidths(columns: Int, rows: List<List<Cell>>, available: Dp, most: Dp, largeText: Boolean, known: MutableMap<Pair<Boolean, AnnotatedString>, Dp>, wide: (isName: Boolean, AnnotatedString) -> Dp): TableWidths {
    val raw = Array(columns) { 0.dp }; val least = Array(columns) { 0.dp }
    rows.forEachIndexed { r, row -> row.forEachIndexed { i, cell ->
        val w = known.getOrPut((r == 0) to cell.text) { wide(r == 0, cell.text) }
        raw[i] = maxOf(raw[i], minOf(w, if (cell.single) CELL_MAX else PROSE_MAX))
        least[i] = maxOf(least[i], minOf(w, if (cell.single) CELL_MAX else PROSE_MIN))
    } }
    fun List<Dp>.total() = fold(0.dp) { a, b -> a + b }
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
        Text(
            cell.text, style = style, color = cell.color, softWrap = !single || capped, maxLines = if (capped) 20 else Int.MAX_VALUE,
            overflow = if (capped) TextOverflow.Ellipsis else TextOverflow.Clip, textAlign = if (i >= above) ends.getOrElse(i) { TextAlign.Start } else TextAlign.Start,
            modifier = Modifier.width(widths[i]).padding(start = if (i <= above) 0.dp else CELL_PAD, end = if (i < above || i == widths.lastIndex) 0.dp else CELL_PAD).then(modifier),
        )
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
