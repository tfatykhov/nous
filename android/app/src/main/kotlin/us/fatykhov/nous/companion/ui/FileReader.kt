package us.fatykhov.nous.companion.ui

import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.pdf.PdfRenderer
import android.os.ParcelFileDescriptor
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.Orientation
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.gestures.calculateCentroid
import androidx.compose.foundation.gestures.calculateCentroidSize
import androidx.compose.foundation.gestures.calculatePan
import androidx.compose.foundation.gestures.calculateZoom
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.rememberScrollableState
import androidx.compose.foundation.gestures.scrollable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.wrapContentWidth
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.selection.DisableSelection
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.max
import androidx.compose.ui.unit.min
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.FileText
import us.fatykhov.nous.companion.core.FileView
import us.fatykhov.nous.companion.core.Markdown
import us.fatykhov.nous.companion.core.StillPage
import us.fatykhov.nous.companion.core.copied
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileTrouble
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.ui.catalog.CELL_PAD
import us.fatykhov.nous.companion.ui.catalog.Cell
import us.fatykhov.nous.companion.ui.catalog.Copy
import us.fatykhov.nous.companion.ui.catalog.MarkdownBlocks
import us.fatykhov.nous.companion.ui.catalog.isToken
import us.fatykhov.nous.companion.ui.catalog.tableWidths
import java.io.File
import java.io.IOException
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sqrt

/** As much of a file as is shown. More would take long to lay out, and nobody reads it on this screen. */
private const val MOST = 500_000
private const val MOST_MARKDOWN = 200_000
/** Charts bring their own program, which has a few megabytes. The whole page is read once it is allowed. */
private const val MOST_PAGE = 10_000_000
/** The clipboard of Android takes about twice this. */
private const val MOST_COPIED = 200_000
/** In letters. */
private const val MOST_BLOCK = 20_000

/** What was read of a file. [part] says so when it is only the beginning. */
internal sealed interface Content {
    class Words(val parts: List<String>, val copy: String?, val part: String?, val prose: Boolean) : Content
    class Text(val blocks: List<Block>, val copy: String?, val part: String?) : Content
    class Table(val rows: List<List<String>>, val columns: Int, val part: String?) : Content
    class Page(val file: File, val utf8: Boolean, val still: StillPage) : Content
    class Pages(val pdf: Pdf) : Content
    class Unreadable(val why: String) : Content
}

/** Reads the [copy] of a file. Takes its time, so never on the main thread. */
internal fun contentOf(copy: File, name: String, view: FileView): Content {
    if (view == FileView.PDF) return try { Content.Pages(Pdf(copy)) } catch (_: SecurityException) { Content.Unreadable("This PDF is locked with a password.") } catch (_: Exception) { Content.Unreadable("This PDF cannot be shown here.") }
    val most = when (view) { FileView.MARKDOWN -> MOST_MARKDOWN; FileView.PAGE -> MOST_PAGE; else -> MOST }
    val size = copy.length(); val cut = size > most
    val bytes = copy.inputStream().use { from -> ByteArray(min(size, most.toLong()).toInt()).also { all -> var at = 0; while (at < all.size) { val n = from.read(all, at, all.size - at); if (n < 0) break; at += n } } }
    if (view == FileView.PAGE) return Content.Page(copy, FileText.isUtf8(bytes, cut), StillPage.of(bytes, cut))
    val read = FileText.read(bytes, cut)
    val part = if (cut) "The first ${ChatFile.size(most.toLong())} of ${ChatFile.size(size)}. Another app can show the rest." else null
    if (read.isBlank()) return Content.Unreadable("This file is empty.")
    if (view == FileView.TABLE) FileText.rows(read, name).run { if (rows.size > 1) return Content.Table(if (cut) rows.dropLast(1) else rows, columns, part) }
    val text = if (view == FileView.JSON) FileText.indented(read) else read
    val whole = text.takeIf { it.length <= MOST_COPIED }
    if (view == FileView.MARKDOWN) Markdown.parse(read, tables = true, quotes = true).flatMap(::pieces).let { blocks -> if (blocks.none(::heavy)) return Content.Text(blocks, whole, part) }
    return Content.Words(FileText.parts(text), whole, part, prose = view == FileView.MARKDOWN || name.endsWith(".txt", ignoreCase = true) || '.' !in name)
}

/** A long list in pieces that are drawn as they come into view. */
private fun pieces(block: Block): List<Block> = if (block is Block.ListBlock) block.items.chunked(40).mapIndexed { i, items -> Block.ListBlock(block.ordered, items, block.start + i * 40) } else listOf(block)

/** Such a block would hold up the screen, because it is drawn as a whole. */
private fun heavy(block: Block) = listOf(block).copied().let { it.length > MOST_BLOCK || block is Block.Quote && it.count { c -> c == '\n' } > 500 } || block is Block.Table && (block.cells.size + 1) * block.header.size > 1_500

/** The inside of a file, read from the app's copy, which is fetched first when there is none. */
@Composable
internal fun ColumnScope.FileContent(graph: AppGraph, file: Saveable) {
    var trouble by remember { mutableStateOf<Trouble?>(null) }
    var tries by remember { mutableIntStateOf(0) }
    var content by remember { mutableStateOf<Content?>(null) }
    LaunchedEffect(tries) {
        try {
            graph.copies.use(file.source) { copy ->
                var pages: Pdf? = null   // out here: whoever leaves while it opens gets nothing back, and it is open all the same
                try {
                    content = withContext(Dispatchers.IO) { contentOf(copy, file.name, file.view).also { pages = (it as? Content.Pages)?.pdf } }
                    awaitCancellation()
                } finally { pages?.let { withContext(NonCancellable + Dispatchers.IO) { it.close() } } }
            }
        } catch (e: FileTrouble) { trouble = e.trouble } catch (_: IOException) { trouble = Trouble.LOST }
    }
    val open = { url: String -> UrlOpener.open(graph.appContext, url) }
    Hairline()
    when (val it = content) {
        null -> Box(Modifier.weight(1f).fillMaxWidth(), Alignment.Center) { Words(graph, file.source, trouble, "This file could not be loaded.") { trouble = null; tries++ } }
        is Content.Unreadable -> Box(Modifier.weight(1f).fillMaxWidth().padding(Dimens.edge), Alignment.Center) { Text(it.why, style = NousType.body, color = LocalNousTheme.current.text, textAlign = TextAlign.Center) }
        is Content.Words -> Lines(it.part, it.copy, if (it.prose) Dimens.line else Dimens.wide) {
            val style = if (it.prose) NousType.body else NousType.small
            items(it.parts) { words -> val t = LocalNousTheme.current; Text(words, Modifier.fillMaxWidth(), style = if (it.prose) style else style.copy(fontFamily = t.mono), color = t.text) }
        }
        is Content.Text -> Lines(it.part, it.copy, Dimens.line) {
            itemsIndexed(it.blocks) { i, block -> MarkdownBlocks(listOf(block), LocalNousTheme.current.text, NousType.body, Modifier.fillMaxWidth().padding(top = if (i == 0) 0.dp else if (block is Block.Heading) 24.dp else if (block is Block.ListBlock && it.blocks[i - 1] is Block.ListBlock) 4.dp else 12.dp), reply = true, onLink = open) }
        }
        is Content.Table -> TableOfFile(it)
        is Content.Page -> WebPage(graph, file, it)
        is Content.Pages -> PdfPages(it.pdf)
    }
    Hairline()
}

/** Words to be read from top to bottom, drawn as they come into view. */
@Composable
private fun ColumnScope.Lines(part: String?, copy: String?, wide: Dp, content: LazyListScope.() -> Unit) = Box(Modifier.weight(1f).fillMaxWidth(), Alignment.TopCenter) {
    SelectionContainer(Modifier.widthIn(max = wide + Dimens.edge * 2).fillMaxSize()) {
        LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(start = Dimens.edge, end = Dimens.edge, top = 4.dp, bottom = 24.dp)) {
            item {
                DisableSelection { Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                    Text(part.orEmpty(), Modifier.weight(1f).padding(vertical = 8.dp), style = NousType.small, color = LocalNousTheme.current.muted)
                    if (copy != null) Copy("Copy all of it", whole = true) { copy }
                } }
            }
            content()
        }
    }
}

private val FIGURE = Regex("[-+(]?[$€£]?\\d[\\d.,' ]*[%)]?")

/** The names of the columns stay in view. What is wider than the window moves sideways. */
@Composable
private fun ColumnScope.TableOfFile(table: Content.Table) = BoxWithConstraints(Modifier.weight(1f).fillMaxWidth()) {
    val t = LocalNousTheme.current; val measurer = rememberTextMeasurer(); val density = LocalDensity.current
    val room = maxWidth - Dimens.edge * 2
    val columns = minOf(table.columns, FileText.MOST_COLUMNS)
    // The first rows say how wide a column is, and the first cell of one that begins further down. What is longer after that is broken.
    val some = remember(table) {
        val first = table.rows.take(1 + maxOf(5, 600 / columns)); val seen = BooleanArray(columns)
        fun isNew(row: List<String>) = row.withIndex().count { (i, cell) -> cell.isNotEmpty() && !seen[i].also { seen[i] = true } } > 0
        first.forEach(::isNew); first + table.rows.drop(first.size).filter(::isNew)
    }
    val widths = remember(table, room, density) {
        tableWidths(columns, some.map { row -> row.map { Cell(AnnotatedString(it.take(200)), isToken(it), t.text) } }, room, with(density) { 32_000.toDp() }, false, HashMap()) { isName, text ->
            with(density) { measurer.measure(text, if (isName) NousType.pill else NousType.row, softWrap = false).size.width.toDp() }
        }.widths
    }
    val ends = remember(table) { List(columns) { i -> some.drop(1).mapNotNull { it.getOrNull(i)?.ifEmpty { null } }.let { if (it.isNotEmpty() && it.all(FIGURE::matches)) TextAlign.End else TextAlign.Start } } }
    @Composable fun Line(cells: List<String>, style: TextStyle, modifier: Modifier) = Row(modifier) {
        widths.forEachIndexed { i, width ->
            Text(cells.getOrElse(i) { "" }, Modifier.width(width).padding(start = if (i == 0) 0.dp else CELL_PAD, end = if (i == widths.lastIndex) 0.dp else CELL_PAD), style = style, color = if (style == NousType.pill) t.muted else t.text, textAlign = ends[i], maxLines = 40, overflow = TextOverflow.Ellipsis)
        }
    }
    Column(Modifier.fillMaxHeight().padding(horizontal = Dimens.edge)) {
        val hidden = table.columns - widths.size
        val note = listOfNotNull(table.part, if (hidden > 0) "$hidden more ${if (hidden == 1) "column is" else "columns are"} not shown." else null).joinToString(" ")
        if (note.isNotEmpty()) Text(note, Modifier.padding(vertical = 8.dp), style = NousType.small, color = t.muted)
        SelectionContainer { Column(Modifier.fillMaxHeight().horizontalScroll(rememberScrollState())) {
            Line(table.rows[0], NousType.pill, Modifier.padding(vertical = 10.dp).semantics { heading() })
            Hairline(Modifier.width(widths.fold(0.dp) { a, b -> a + b }))
            LazyColumn(Modifier.weight(1f), contentPadding = PaddingValues(bottom = 24.dp)) {
                items(table.rows.size - 1) { i ->
                    Line(table.rows[i + 1], NousType.row, Modifier.padding(vertical = 8.dp).semantics(mergeDescendants = true) {})
                    Hairline(Modifier.width(widths.fold(0.dp) { a, b -> a + b }))
                }
            }
        } }
    }
}

/** The pages of a PDF as pictures, by Android's own reader, which has one page open at a time. */
internal class Pdf(file: File) : AutoCloseable {
    private val from = ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
    private val reader = try { PdfRenderer(from) } catch (e: Exception) { from.close(); throw e }
    private var closed = false
    val pages = reader.pageCount
    /** Width by height of each page that was looked at. */
    val ratios = mutableStateMapOf<Int, Float>()

    /** The page, [width] wide. It never gets larger than Android can draw. Null when it cannot be drawn. */
    @Synchronized fun draw(page: Int, width: Int): Bitmap? = if (closed) null else try {
        reader.openPage(page).use { one ->
            val high = one.height.toFloat() / one.width
            ratios[page] = 1 / high
            val wide = min(width.toFloat(), sqrt(MOST_PIXELS / high)).coerceAtLeast(1f)
            Bitmap.createBitmap(wide.roundToInt().coerceAtLeast(1), (wide * high).roundToInt().coerceAtLeast(1), Bitmap.Config.ARGB_8888).also {
                it.eraseColor(Color.WHITE)
                one.render(it, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY)
            }
        }
    } catch (_: Exception) { null } catch (_: OutOfMemoryError) { null }

    @Synchronized override fun close() { closed = true; reader.close() }

    private companion object { const val MOST_PIXELS = 8_000_000f }
}

/** One page below the other. Two fingers or a double tap make them larger, and the point under the fingers stays there. */
@Composable
private fun ColumnScope.PdfPages(pdf: Pdf) = BoxWithConstraints(Modifier.weight(1f).fillMaxWidth().background(LocalNousTheme.current.surfaceHover)) {
    val list = rememberLazyListState(); val room = maxWidth; val density = LocalDensity.current
    var zoom by remember { mutableFloatStateOf(1f) }
    val whole = min(room - 16.dp, 900.dp)
    // Not a ScrollState: that would keep to the width from before the page grew.
    var left by remember { mutableFloatStateOf(0f) }
    fun most() = with(density) { (whole * zoom + 16.dp - room).toPx() }.coerceAtLeast(0f)
    /** What lay [moved] before [at] lies there afterwards, [by] times as large. */
    fun grow(by: Float, at: Offset, moved: Offset = Offset.Zero) {
        val real = (zoom * by).coerceIn(1f, 5f) / zoom; val y = at.y - moved.y
        zoom *= real
        left = ((left + at.x - moved.x) * real - at.x).coerceIn(0f, most())
        val under = list.layoutInfo.run { visibleItemsInfo.lastOrNull { it.offset - viewportStartOffset <= y }?.let { it.index to y - (it.offset - viewportStartOffset) } } ?: return
        list.requestScrollToItem(under.first, (under.second * real - at.y).roundToInt() + list.layoutInfo.beforeContentPadding)
    }
    val page = whole * zoom
    Box(
        Modifier.fillMaxSize()
            .pointerInput(Unit) { detectTapGestures(onDoubleTap = { at -> grow(if (zoom > 1f) 1 / zoom else 2.5f, at) }) }
            .pointerInput(Unit) {
                awaitEachGesture {
                    awaitFirstDown(requireUnconsumed = false, pass = PointerEventPass.Initial)
                    do {
                        val event = awaitPointerEvent(PointerEventPass.Initial)
                        if (event.changes.count { it.pressed && it.previousPressed } > 1) {   // one finger scrolls
                            if (event.calculateCentroidSize() > 0f) grow(event.calculateZoom(), event.calculateCentroid(), event.calculatePan())
                            event.changes.forEach { it.consume() }
                        }
                    } while (event.changes.any { it.pressed })
                }
            }.scrollable(rememberScrollableState { by -> val to = (left - by).coerceIn(0f, most()); (left - to).also { left = to } }, Orientation.Horizontal).clipToBounds(),
    ) {
        LazyColumn(Modifier.wrapContentWidth(Alignment.Start, unbounded = true).offset { IntOffset(-left.coerceAtMost(most()).roundToInt(), 0) }.width(max(room, page + 16.dp)).fillMaxHeight(), list, PaddingValues(vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(8.dp), horizontalAlignment = Alignment.CenterHorizontally) {
            items(pdf.pages) { i -> PdfPage(pdf, i, page) }
        }
    }
}

@Composable
private fun PdfPage(pdf: Pdf, i: Int, width: Dp) {
    val pixels = with(LocalDensity.current) { width.roundToPx() }
    var drawn by remember { mutableStateOf<Bitmap?>(null) }
    var failed by remember { mutableStateOf(false) }
    LaunchedEffect(pixels) {
        if (drawn != null) delay(200)   // the fingers are still at it
        withContext(Dispatchers.IO) { pdf.draw(i, pixels) }.let { if (it != null) drawn = it else failed = drawn == null }
    }
    Box(
        Modifier.width(width).aspectRatio((pdf.ratios[i] ?: pdf.ratios[0] ?: 0.707f).coerceIn(0.1f, 10f)).background(androidx.compose.ui.graphics.Color.White).semantics { contentDescription = "Page ${i + 1} of ${pdf.pages}" },
        Alignment.Center,
    ) {
        drawn?.let { Image(it.asImageBitmap(), null, Modifier.fillMaxSize(), contentScale = ContentScale.Fit) }
        if (failed) Text("This page cannot be shown here.", style = NousType.small, color = Themes.day.muted)
    }
}
