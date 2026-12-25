package us.fatykhov.nous.companion.ui.catalog

import android.os.SystemClock
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.DisableSelection
import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.Text
import androidx.compose.material3.VerticalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.graphics.vector.PathParser
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.Layout
import androidx.compose.ui.layout.LayoutCoordinates
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.Measurable
import androidx.compose.ui.layout.MeasureResult
import androidx.compose.ui.layout.MeasureScope
import androidx.compose.ui.layout.Placeable
import androidx.compose.ui.layout.layoutId
import androidx.compose.ui.layout.positionInRoot
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.isTraversalGroup
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.text
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextLinkStyles
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.withLink
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.toSize
import java.time.Instant
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import us.fatykhov.nous.companion.core.ActivityKind
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Inline
import us.fatykhov.nous.companion.core.Markdown
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Scope
import us.fatykhov.nous.companion.core.Shell
import us.fatykhov.nous.companion.core.copied
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.ui.ActionError
import us.fatykhov.nous.companion.ui.ButtonKind
import us.fatykhov.nous.companion.ui.CardList
import us.fatykhov.nous.companion.ui.ChildSlot
import us.fatykhov.nous.companion.ui.Children
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.Hairline
import us.fatykhov.nous.companion.ui.LocalButtonInk
import us.fatykhov.nous.companion.ui.LocalCardList
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NO_END
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousTheme
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Spoken
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.rememberShown
import us.fatykhov.nous.companion.ui.scrollTo
import us.fatykhov.nous.companion.ui.str
import us.fatykhov.nous.companion.ui.twoGroups

/** `weight` → flex-grow; the Compose analogue is a fill modifier when > 0. */
private fun Modifier.weightOf(node: Node.Render): Modifier =
    if ((Functions.flexGrow(node.props["weight"]) ?: 0.0) > 0) fillMaxWidth() else this

// ------------------------------------------------------------------ Text

/** Nous fences what a person wrote, so that nothing in it counts as Markdown. On these cards that is a sentence; elsewhere it may be a call or a log. */
private val FENCED_SENTENCES = setOf("intention_question", "intention_active")

@Composable
fun TextView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val raw = host.text(node.props["text"], node.scope)
    val caption = node.props.str("variant") == "caption"
    // Inside a button the words are the button's label and look like it.
    val ink = LocalButtonInk.current
    val style = when { ink != null -> LocalTextStyle.current.copy(color = ink); caption -> NousType.small.copy(color = t.muted); else -> NousType.body.copy(color = t.text) }
    val read = remember(raw) { Markdown.parse(raw) }
    val blocks = if (Shell.kindOf(host.surfaceId) in FENCED_SENTENCES) read.map { if (it is Block.CodeBlock) Block.Paragraph(listOf(Inline.Text(it.value))) else it } else read
    MarkdownBlocks(blocks, style.color, style, Modifier.weightOf(node).widthIn(max = Dimens.line)) { UrlOpener.open(host.graph.appContext, it) }
}

/** The text of a card or of a reply, block by block. [reply]: a fence can be copied, and one that holds a text looks like one; the last block of one that is [growing] is not whole yet. What is [quoted] is copied with the quote around it. */
@Composable
internal fun MarkdownBlocks(blocks: List<Block>, color: Color, base: TextStyle, modifier: Modifier = Modifier, reply: Boolean = false, growing: Boolean = false, quoted: Boolean = false, onLink: (String) -> Unit) {
    val t = LocalNousTheme.current; val style = base.copy(color = color)
    Column(modifier = modifier, verticalArrangement = Arrangement.spacedBy(8.dp)) {
        for (b in blocks) when (b) {
            is Block.Heading -> {
                val title = when (b.level) { 1 -> NousType.screenTitle; 2 -> NousType.cardTitle; 3 -> NousType.group; else -> NousType.section }
                InlineText(b.children, title.copy(color = style.color), Modifier.semantics { heading() }, onLink)
            }
            is Block.Paragraph -> InlineText(b.children, style, onLink = onLink)
            is Block.ListBlock -> Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                b.items.forEachIndexed { i, item ->
                    Row { Text(if (b.ordered) "${b.start + i}. " else "• ", style = style); InlineText(item, style, onLink = onLink) }
                }
            }
            is Block.CodeBlock -> if (reply) ReplyFence(b, style, whole = !growing || b !== blocks.last()) else
                Text(b.value, style = NousType.small.copy(fontFamily = t.mono), color = t.text, modifier = Modifier.fillMaxWidth().background(t.surfaceHover, RoundedCornerShape(Dimens.tile)).padding(12.dp))
            is Block.Quote -> Column(
                Modifier.semantics { text = AnnotatedString("Quote") }.drawBehind { val x = if (layoutDirection == LayoutDirection.Rtl) size.width - 1.dp.toPx() else 1.dp.toPx(); drawLine(t.ctl, Offset(x, 0f), Offset(x, size.height), 2.dp.toPx()) }.padding(start = 14.dp),
            ) {
                val open = growing && b === blocks.last()
                if (reply && !quoted) DisableSelection { Box(Modifier.fillMaxWidth(), Alignment.TopEnd) { Copy("Copy this quote", whole = !open) { b.blocks.copied() } } }
                MarkdownBlocks(b.blocks, t.muted, base, reply = reply, growing = open, quoted = true, onLink = onLink)
            }
            is Block.Table -> ReplyTable(b, onLink)
        }
    }
}

@Composable
private fun InlineText(nodes: List<Inline>, style: TextStyle, modifier: Modifier = Modifier, onLink: (String) -> Unit) {
    // In a button's label a link would take the tap from the button.
    val inButton = LocalButtonInk.current != null
    Text(inlineText(nodes, LocalNousTheme.current, onLink.takeUnless { inButton }), modifier, style = style)
}

/** Without [onLink] a link is only its words. */
internal fun inlineText(nodes: List<Inline>, t: NousTheme, onLink: ((String) -> Unit)?): AnnotatedString = buildAnnotatedString {
    fun walk(ns: List<Inline>) { for (n in ns) when (n) {
        is Inline.Text -> append(n.value)
        is Inline.Strong -> withStyle(NousType.strong) { walk(n.children) }
        is Inline.Em -> withStyle(SpanStyle(fontStyle = FontStyle.Italic)) { walk(n.children) }
        is Inline.Code -> withStyle(SpanStyle(fontFamily = t.mono, background = t.surfaceHover)) { append(n.value) }
        is Inline.Link -> if (onLink == null) walk(n.children) else withLink(LinkAnnotation.Clickable(n.href, TextLinkStyles(SpanStyle(color = t.link, textDecoration = TextDecoration.Underline))) { onLink(n.href) }) { walk(n.children) }
    } }
    walk(nodes)
}

// ------------------------------------------------------------ Layouts

private fun arrangement(v: String?): Arrangement.HorizontalOrVertical = when (v) {
    "center" -> Arrangement.Center; "spaceBetween" -> Arrangement.SpaceBetween
    "spaceAround" -> Arrangement.SpaceAround; "spaceEvenly" -> Arrangement.SpaceEvenly
    else -> Arrangement.spacedBy(8.dp)
}

private fun isButton(host: SurfaceHost, id: JsonElement) = host.surface?.components?.get(id.stringOrNull)?.str("component") == "Button"

/** The children one by one, but buttons that follow each other as one. Null for a template, which makes its parts from the data. */
private fun runs(host: SurfaceHost, children: JsonElement?): List<JsonArray>? {
    val runs = mutableListOf<List<JsonElement>>()
    for (id in children as? JsonArray ?: return null) {
        if (isButton(host, id) && runs.isNotEmpty() && isButton(host, runs.last().last())) runs[runs.lastIndex] = runs.last() + id else runs += listOf(id)
    }
    return runs.map(::JsonArray)
}

// A Column and a Row leave it to a function of their own to look into the store. When the part around them is built again,
// Compose passes over one that reads nothing itself, but builds one that does again, with everything in it.

@Composable
fun ColumnView(node: Node.Render) {
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = arrangement(node.props.str("justify")), horizontalAlignment = alignment(node)) { ColumnParts(node) }
}

private fun alignment(node: Node.Render) = when (node.props.str("align")) { "center" -> Alignment.CenterHorizontally; "end" -> Alignment.End; else -> Alignment.Start }

private const val HALF = "half"
private val PAIR_GAP = 24.dp

/** One part under another, two that are [HALF] beside each other. One that shows nothing takes no room, as in a Column, where it is not there at all. */
@Composable
private fun InPairs(content: @Composable () -> Unit) = Layout(content) { parts, limits ->
    val half = Constraints.fixedWidth(((limits.maxWidth - PAIR_GAP.roundToPx()) / 2).coerceAtLeast(0))
    val rows = mutableListOf<List<Placeable>>()
    var open: Placeable? = null
    for (part in parts) {
        if (part.layoutId != HALF) { rows += listOf(part.measure(Constraints.fixedWidth(limits.maxWidth))); continue }
        val one = part.measure(half); val left = open
        if (left == null) open = one else { rows += listOf(left, one); open = null }
    }
    val shown = rows.filter { row -> row.any { it.height > 0 } }
    val gap = 8.dp.roundToPx()
    layout(limits.maxWidth, shown.sumOf { row -> row.maxOf { it.height } } + gap * (shown.size - 1).coerceAtLeast(0)) {
        var y = 0
        for (row in shown) {
            row.forEachIndexed { i, one -> one.placeRelative(if (i == 0) 0 else limits.maxWidth - one.width, y) }
            y += row.maxOf { it.height } + gap
        }
    }
}

@Composable
private fun ColumnParts(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val children = node.props["children"]
    val runs = rememberShown(host, children) { runs(host, children)?.map { it to isButton(host, it.first()) } }
    // The groups of an app stand in pairs where its page has room for two.
    val halves = if (node.componentId != "root") null else twoGroups().let { two -> rememberShown(host, children, two) { halves(host, children, two) } }
    if (runs == null) Children(children, node)
    else if (halves != null) {
        val room = roomInCard()
        val second = halves.mapNotNull { it.getOrNull(1) }
        val first = halves.filter { it.size == 2 }.map { it[0] }
        InPairs {
            // One loop, so that a group which comes to stand elsewhere keeps what was opened in it.
            for (id in halves.flatten()) {
                val pair = id in first || id in second
                if (id in first && !startsCard(host, id)) key("line", id) { Hairline(Modifier.padding(top = 8.dp, bottom = 2.dp)) }
                key(id) {
                    CompositionLocalProvider(LocalRoom provides if (pair) (room - PAIR_GAP) / 2 else room, LocalPaired provides pair) {
                        Column(Modifier.semantics { isTraversalGroup = pair }.then(if (pair) Modifier.layoutId(HALF) else Modifier), horizontalAlignment = alignment(node)) { Render(id, node.scope, node.depth, node.ancestors) }
                    }
                }
            }
        }
    }
    else runs.forEachIndexed { i, (ids, buttons) ->
        // Buttons are counted, not named: one that is put before the others must not take their state from them.
        key(if (buttons) runs.take(i).count { it.second } else ids.first()) {
            if (buttons) ButtonGroup(line = i > 0 && ids.size > 1 && node.depth <= 2) { Children(ids, node) } else Children(ids, node)
        }
    }
}

@Composable
fun RowView(node: Node.Render) = RowParts(node)

@Composable
private fun RowParts(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val children = node.props["children"]
    if (rememberShown(host, children) { children is JsonArray && children.size > 1 && children.all { isButton(host, it) } }) {
        ButtonGroup(line = node.depth == 2) { Children(children, node) }
        return
    }
    val align = when (node.props.str("align")) { "center" -> Alignment.CenterVertically; "end" -> Alignment.Bottom; else -> Alignment.Top }
    // A plain Row, not a scroller: a horizontal List/StatRow inside it would be
    // infinite-inside-infinite width, which Compose refuses. The web's flex row
    // simply lets content wrap or overflow; FlowRow is the faithful analogue.
    androidx.compose.foundation.layout.FlowRow(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = arrangement(node.props.str("justify")),
        verticalArrangement = Arrangement.spacedBy(8.dp),
        itemVerticalAlignment = align,
    ) {
        Children(children, node)
    }
}

@Composable
fun ListView(node: Node.Render) {
    if (node.props.str("direction") == "horizontal")
        // Bounded by the screen width (never infinite), then scrollable inside — legal even when nested.
        Row(modifier = Modifier.fillMaxWidth().widthIn(max = androidx.compose.ui.platform.LocalConfiguration.current.screenWidthDp.dp).horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(8.dp)) { Children(node.props["children"], node) }
    else Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) { Children(node.props["children"], node) }
}

/** A part of a card that stands for itself. A card inside a card would be one edge too many. */
@Composable
internal fun Tile(modifier: Modifier = Modifier, gap: Dp = 4.dp, content: @Composable ColumnScope.() -> Unit) = Column(
    modifier.fillMaxWidth().background(LocalNousTheme.current.surfaceHover, RoundedCornerShape(Dimens.tile)).padding(horizontal = 12.dp, vertical = 10.dp),
    verticalArrangement = Arrangement.spacedBy(gap), content = content,
)

@Composable
fun CardView(node: Node.Render) = Tile { CompositionLocalProvider(LocalRoom provides roomInCard() - 24.dp) { ChildSlot(node.props["child"], node) } }

@Composable
fun DividerView(node: Node.Render) {
    if (node.props.str("axis") == "vertical") VerticalDivider(modifier = Modifier.height(24.dp), color = LocalNousTheme.current.border)
    else Hairline(Modifier.padding(vertical = 4.dp))
}

/** Rows of up to [most] equal parts, and four of them as four or two and two, so that none is left alone. One that would have to break its words there gets a row of its own. */
@Composable
internal fun EqualParts(most: Int, content: @Composable () -> Unit) = Layout(content) { parts, room ->
    val gap = 8.dp.roundToPx()
    val widths = parts.map { runCatching { it.maxIntrinsicWidth(Constraints.Infinity) }.getOrDefault(0) }   // not every layout can say
    val whole = if (room.hasBoundedWidth) room.maxWidth else widths.maxOrNull() ?: 0
    fun column(parts: Int) = ((whole - gap * (parts - 1)) / parts).coerceAtLeast(0)
    val beside = if (most < 3 || parts.size != 4) most else if (widths.all { it <= column(4) }) 4 else 2
    val rows = mutableListOf<MutableList<Int>>()
    for (i in parts.indices) {
        val row = rows.lastOrNull()
        if (row != null && row.size < beside && (row + i).all { widths[it] <= column(row.size + 1) }) row += i else rows += mutableListOf(i)
    }
    placeRows(parts, rows, whole, gap) { column(it) }
}

/** How wide a card of a goal has to be, at the least, to stand beside others. */
private val GOAL = 160.dp

/** Goals in columns, three at the most, or one below another. Never two and one: one that stands alone would seem to matter less. */
@Composable
internal fun BesideOrBelow(content: @Composable () -> Unit) = Layout(content) { parts, room ->
    val gap = 8.dp.roundToPx()
    val columns = parts.size.coerceIn(1, 3)
    val whole = if (room.hasBoundedWidth) room.maxWidth else NO_END.roundToPx()   // inside a list that moves sideways
    val width = (whole - gap * (columns - 1)) / columns
    val fits = width >= (GOAL * fontScale.coerceAtLeast(1f)).roundToPx()
    placeRows(parts, parts.indices.chunked(if (fits) columns else 1), whole, gap) { if (fits) width else whole }
}

/** [rows] of parts one below another. The parts of a row have the [width] for that many, and one height. */
private fun MeasureScope.placeRows(parts: List<Measurable>, rows: List<List<Int>>, whole: Int, gap: Int, width: (parts: Int) -> Int): MeasureResult {
    val measured = rows.map { row ->
        val width = width(row.size)
        val height = row.maxOf { i -> runCatching { parts[i].maxIntrinsicHeight(width) }.getOrDefault(0) }
        row.map { parts[it].measure(Constraints.fitPrioritizingWidth(minWidth = width, maxWidth = width, minHeight = height, maxHeight = Constraints.Infinity)) }   // a very long text is higher than a layout can say
    }
    return layout(whole, measured.sumOf { row -> row.maxOf { it.height } } + gap * (rows.size - 1).coerceAtLeast(0)) {
        var y = 0
        for (row in measured) {
            row.forEachIndexed { i, part -> part.placeRelative(i * (part.width + gap), y) }
            y += row.maxOf { it.height } + gap
        }
    }
}

// ----------------------------------------------------------------- Icon

private val ICONS = mapOf(
    "check" to "M9 16.17 4.83 12l-1.42 1.41L9 19 21 7l-1.41-1.41z",
    "close" to "M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z",
    "warning" to "M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-4h-2v-4h2v4z",
    "error" to "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z",
    "info" to "M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-6h2v6zm0-8h-2V7h2v2z",
    "add" to "M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z",
    "star" to "m12 17.27 6.18 3.73-1.64-7.03L22 9.24l-7.19-.61L12 2 9.19 8.63 2 9.24l5.46 4.73L5.82 21z",
)
private const val UNKNOWN_ICON = "M11 18h2v-2h-2v2zm1-16C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm0 18c-4.41 0-8-3.59-8-8s3.59-8 8-8 8 3.59 8 8-3.59 8-8 8zm0-14c-2.21 0-4 1.79-4 4h2c0-1.1.9-2 2-2s2 .9 2 2c0 2-3 1.75-3 5h2c0-2.25 3-2.5 3-5 0-2.21-1.79-4-4-4z"

/** "skipPrevious" or "skip_previous" as words: "Skip previous". */
private fun iconWords(name: String): String =
    name.replace(Regex("(?<=[a-z])(?=[A-Z])|_"), " ").lowercase().replaceFirstChar { it.uppercase() }

@Composable
fun IconView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val ink = LocalButtonInk.current ?: LocalNousTheme.current.text
    val raw = host.resolve(node.props["name"], node.scope)
    // A custom icon's `svgPath` is itself a DynamicString: `{svgPath: {path: "/icons/x"}}`
    // is schema-valid, and resolving only the outer object left the binding unread.
    val custom = (raw as? JsonObject)?.get("svgPath")?.let { host.resolve(it, node.scope) }?.stringOrNull
    val path = custom ?: raw?.stringOrNull?.let { ICONS[it] } ?: UNKNOWN_ICON
    val p = remember(path) { runCatching { PathParser().parsePathString(path).toPath() }.getOrNull() ?: Path() }
    // Its name is said as words: beside a text it may be the only sign of a state ("Error"), and TalkBack skips a button with nothing to say.
    val name = raw?.stringOrNull ?: "icon"
    androidx.compose.foundation.Canvas(modifier = Modifier.size(20.dp).testTag(name).semantics { contentDescription = iconWords(name) }) {
        val s = size.minDimension / 24f
        scale(s, s, pivot = androidx.compose.ui.geometry.Offset.Zero) { drawPath(p, ink) }
    }
}

// --------------------------------------------------------------- Button

/** What became of a press, in words. They are shown when it was not [taken], and spoken always. A press that was [held] back did not count. */
private data class Pressed(val words: String, val taken: Boolean = false, val refusal: Refusal? = null, val held: Boolean = false)

/** Buttons that stand together share one, so that its words get the whole width below them. */
private val LocalPressed = compositionLocalOf<MutableState<Pressed?>?> { null }

/** Buttons that belong together, in halves. Under the text of a card a [line] divides them from it. */
@Composable
private fun ButtonGroup(line: Boolean, buttons: @Composable () -> Unit) {
    val pressed = remember { mutableStateOf<Pressed?>(null) }
    Column(Modifier.fillMaxWidth()) {
        if (line) Hairline(Modifier.padding(top = 4.dp, bottom = 12.dp))
        CompositionLocalProvider(LocalPressed provides pressed) { EqualParts(2, buttons) }
        BelowButtons(pressed.value)
    }
}

@Composable
private fun BelowButtons(pressed: Pressed?) {
    val list = LocalCardList.current
    if (pressed != null && !pressed.taken) {
        val view = remember { BringIntoViewRequester() }
        Column(Modifier.padding(top = 8.dp).bringIntoViewRequester(view)) { ActionError(pressed.words, pressed.refusal) }
        // It may be below the edge of the screen. After a press that was held back the buttons stay where they are: the next press is about to come.
        LaunchedEffect(pressed) { if (!pressed.held) list.scrollTo(view) }
    }
    if (list == null) Spoken(pressed?.words.orEmpty())
}

/** The words on a button: of 50 parts at most, because the tree comes from the server and can be wide or lead back into itself. */
internal fun wordsOn(host: SurfaceHost, id: JsonElement?, scope: Scope?): String {
    val words = mutableListOf<String>(); var left = 50
    fun visit(id: String?, above: List<String>) {
        if (id == null || id in above || above.size == 4 || left == 0) return
        val part = host.surface?.components?.get(id) ?: return
        left--
        words += Functions.toDisplayString(host.resolve(part["text"], scope, pressed = false))
        for (inside in listOfNotNull(part["child"]) + (part["children"] as? JsonArray).orEmpty()) visit(inside.stringOrNull, above + id)
    }
    visit(id?.stringOrNull, emptyList())
    return words.filter { it.isNotEmpty() }.joinToString(" ")
}

/** What the person answers with this press: the text they typed, if it goes along and was not hidden, else the words on the button. */
private fun answerOf(host: SurfaceHost, node: Node.Render, context: JsonObject): String {
    val fields = host.surface?.components?.values.orEmpty().filter { it.str("component") == "TextField" && it.str("variant") != "obscured" }.map { it["value"] }
    val typed = context.values.firstOrNull { it in fields }?.let { host.resolve(it, node.scope, pressed = false)?.stringOrNull }
    return typed?.trim()?.ifEmpty { null } ?: wordsOn(host, node.props["child"], node.scope).removeSuffix(" (recommended)").ifEmpty { "done" }
}

private const val HOLD_MS = 500L
internal const val MOVED = "This card just moved or changed. Check it and press again."

/**
 * Whether a button of the list has only just come to where it is, or to what it says. A finger that is on its way to the
 * screen then lands on something it was not meant for, so for [HOLD_MS] the button takes no answer.
 */
internal class Steady(private val list: CardList) {
    private var since = SystemClock.uptimeMillis()
    private var place: Rect? = null
    private var at: LayoutCoordinates? = null
    private var downAt: Long? = null
    fun changed() { since = SystemClock.uptimeMillis() }
    val watch = Modifier.onGloballyPositioned {
        at = it
        val page = list.scroll as? ScrollState   // the chat cannot tell how far it is scrolled: what moves there while it scrolls has not changed its place
        val now = Rect(it.positionInRoot() + Offset(0f, page?.value?.toFloat() ?: 0f), it.size.toSize())   // where it is in the list, however far that is scrolled
        if (now != place) { place = now; if (page != null || !list.scroll.isScrollInProgress) changed() }
    }.pointerInput(Unit) { awaitEachGesture { downAt = null; awaitFirstDown(requireUnconsumed = false, pass = PointerEventPass.Initial); downAt = SystemClock.uptimeMillis() } }
    val onScreen get() = at?.let { it.isAttached && !it.boundsInRoot().isEmpty } == true
    /** Counts from the moment the finger came down, not from when it is lifted. A key or a screen reader has no finger. */
    fun tooSoon() = (downAt ?: SystemClock.uptimeMillis()) - maxOf(since, list.movedAt) < HOLD_MS
}

@Composable
private fun rememberSteady(list: CardList, host: SurfaceHost, node: Node.Render): Steady {
    val steady = remember(list) { Steady(list) }
    val words = rememberShown(host, node) { wordsOn(host, node.props["child"], node.scope) }
    remember(node.props, words) { steady.changed(); words }   // runs in the same drawing that brings the new words; lint wants a value from `remember`
    return steady
}

@Composable
fun ButtonView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val scope = host.graph.mainScope   // the screen's own scope would cancel the call when the card is left
    var busy by remember { mutableStateOf(false) }
    val list = LocalCardList.current
    val shared = LocalPressed.current
    val own = remember { mutableStateOf<Pressed?>(null) }
    var pressed by shared ?: own
    fun tell(p: Pressed?) { pressed = p; list?.news = p?.words.orEmpty() }
    val steady = if (list == null) null else rememberSteady(list, host, node)
    val failures = host.functions.runChecks(node.props["checks"] as? JsonArray, host.ctx(node.scope))
    // Actions pause while not LIVE: during a reconnect backoff the snapshot on
    // screen may be stale, and an approval submitted against it would be
    // accepted by the server if the card was merely UPDATED rather than
    // resolved. The Inbox already hides itself on ERROR; this is the same
    // rule at the action itself (codex P1).
    // And one answer per card at a time, also when the card was left and opened again.
    fun paused() = host.surfaceId in host.graph.sending || host.store.activity[host.surfaceId] != null || host.store.connection != Connection.LIVE
    val onClick: () -> Unit = {
        tell(null)   // the same words again would not be spoken
        val action = node.props["action"] as? JsonObject
        val fc = action?.get("functionCall") as? JsonObject
        val ev = action?.get("event") as? JsonObject
        if (steady?.tooSoon() == true) tell(Pressed(MOVED, held = true))
        else if (fc != null) {
            try { host.functions.callFunction(fc.str("call") ?: "", (fc["args"] as? JsonObject) ?: JsonObject(emptyMap()), host.ctx(node.scope, pressed = true)) } catch (_: Exception) { tell(Pressed("This device could not do that.")) }
        } else if (ev != null && !paused()) {   // asked again: a second finger can be faster than the drawing of the pause
            val name = ev.str("name") ?: ""
            val context = (ev["context"] as? JsonObject) ?: JsonObject(emptyMap())
            val ctxObj = buildJsonObject { context.forEach { (k, v) -> host.resolve(v, node.scope, pressed = true)?.let { put(k, it) } } }
            // Read now: when Nous has taken the answer, the card is gone.
            val title = host.surface?.let { s -> s.title.ifEmpty { Shell.chipLabel(s, host.functions) } }.orEmpty()
            val answer = answerOf(host, node, context)
            busy = true
            host.graph.sending[host.surfaceId] = Unit
            host.store.awaitReply(host.surfaceId)
            val token = host.store.beginActivity(host.surfaceId, ActivityKind.SEND, node.componentId, wordsOn(host, node.props["child"], node.scope).removeSuffix(" (recommended)"))
            scope.launch {
                var answered: Answered? = null
                var taken: String? = null   // what Nous says when it took the press and the card stays
                try {
                    val r = host.engine.postAction(host.surfaceId, name, node.componentId, ctxObj)
                    if (r.ok && r.resolved == true) answered = Answered(title, answer, Instant.now().toString()) else if (r.ok) taken = r.message
                    if (answered != null && steady?.onScreen == true) list?.follow = host.surfaceId
                    tell(Pressed(if (answered != null) "Nous has your answer: $answer" else r.message, r.ok, r.refusal))
                } finally {
                    host.graph.sending.remove(host.surfaceId)
                    host.store.replied(host.surfaceId, answered)
                    if (taken != null) host.store.endSend(host.surfaceId, token, taken) else host.store.endActivityIf(host.surfaceId, token, false)
                    if (host.surfaceId in host.store.answered) Notifications.cancel(host.graph.appContext, host.surfaceId)   // not that of a new question under this id
                    busy = false
                }
            }
        }
    }
    val kind = when (node.props.str("variant")) { "primary" -> ButtonKind.Primary; "borderless" -> ButtonKind.Borderless; else -> ButtonKind.Default }
    Column((if (shared == null) Modifier.weightOf(node) else Modifier).then(steady?.watch ?: Modifier)) {
        // `busy` while the action is in flight: the tap is acknowledged at once
        // instead of the button sitting unchanged until the server answers.
        // The sign for it takes its room from the sides, so that the words do not break and nothing moves.
        NousButton(
            onClick, if (shared == null) Modifier else Modifier.fillMaxWidth(), enabled = busy || failures.isEmpty() && !paused(), busy = busy, kind = kind,
            contentPadding = PaddingValues(horizontal = if (busy) 10.dp else 21.dp, vertical = 14.dp),
        ) { ChildSlot(node.props["child"], node) }
        if (pressed == null) failures.firstOrNull()?.message?.let { Text(it, style = NousType.small, color = t.muted, modifier = Modifier.padding(top = 4.dp)) }
        if (shared == null) BelowButtons(pressed)
    }
}
