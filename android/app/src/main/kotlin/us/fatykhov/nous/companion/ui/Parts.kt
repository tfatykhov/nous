package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.LocalRippleConfiguration
import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.layout.Layout
import androidx.compose.ui.layout.Measurable
import androidx.compose.ui.layout.Placeable
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.disabled
import androidx.compose.ui.semantics.error
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal

/**
 * The navy bar every screen begins with. It lies under the status bar and keeps its own distance from it.
 * [person] stands where "Back" does on a screen that was opened from another.
 * [second] is the line under the title: "Updated Dec 22 14:02" on an open card. [action] is a [BarButton] at the end, null when there is none.
 * In large text, what does not fit beside goes below: on an open card the title, since Back and the state keep the
 * first row, on a list the state; the second line gets the whole width.
 * The bar takes at most two fifths of the height, so that the page keeps its place: a title too long for that scrolls in it.
 */
@Composable
fun TopBar(title: String, connection: Connection? = null, refused: Refusal? = null, onBack: (() -> Unit)? = null, action: (@Composable () -> Unit)? = null, person: (@Composable () -> Unit)? = null, second: @Composable () -> Unit = {}) {
    if (LocalHead.current != Head.BAR) { PaneHead(title, onBack, action, person, second); return }
    val t = LocalNousTheme.current
    CompositionLocalProvider(LocalContentColor provides t.barInk) {
        Layout(
            listOf(
                { if (onBack != null) BarButton("Back", onClick = onBack) else person?.invoke() },
                {
                    val scroll = rememberScrollState()
                    val tooLong = scroll.canScrollForward || scroll.canScrollBackward   // a title that fits is nothing to scroll, for a finger or a screen reader
                    Text(title.replace(LINE_BREAKS, " "), style = NousType.screenTitle, modifier = Modifier.verticalScroll(scroll, enabled = tooLong).semantics { heading() })
                },
                {
                    if (connection != null || action != null) FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), itemVerticalAlignment = Alignment.CenterVertically) {
                        if (connection != null) LivePill(connection, refused)
                        action?.invoke()
                    }
                },
                { CompositionLocalProvider(LocalContentColor provides t.barSoft, LocalTextStyle provides NousType.small) { Column { second() } } },
            ),
            Modifier.fillMaxWidth().background(t.bar)
                .windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Top + WindowInsetsSides.Horizontal))
                .heightIn(min = 56.dp).padding(vertical = 4.dp),
        ) { (backs, titles, states, seconds), c ->
            val edge = Dimens.edge.roundToPx(); val gap = 8.dp.roundToPx(); val small = 4.dp.roundToPx()
            val whole = c.maxWidth - 2 * edge
            fun Measurable.fits(width: Int) = maxIntrinsicWidth(Constraints.Infinity) <= width
            val back = backs.firstOrNull()?.measure(Constraints(maxWidth = whole))
            val state = states.firstOrNull()?.measure(Constraints(maxWidth = whole))
            val left = if (back == null) edge else small + back.width + gap
            val end = if (action == null) edge else small   // a button's own padding makes up for the rest
            val column = (c.maxWidth - left - end).coerceAtLeast(0)
            val room = (column - if (state == null) 0 else state.width + gap).coerceAtLeast(0)
            // Beside Back and the state a long title may wrap, but only where a few words fit on a line.
            val beside = titles.single().fits(room) || room > 7 * NousType.screenTitle.fontSize.toPx()
            val under = beside && seconds.single().fits(column)
            val line = seconds.single().measure(Constraints(maxWidth = if (under) column else whole))
            val others = line.height + (if (under) 0 else gap) + if (beside) 0 else if (back == null) state?.height ?: 0 else maxOf(back.height, state?.height ?: 0)
            val most = minOf(c.maxHeight, 1000.dp.roundToPx()) * 2 / 5 - others   // a number also where the height has no end: what scrolls needs one
            // Never less than a line and a half, which shows that it goes on.
            val name = titles.single().measure(Constraints(maxWidth = if (beside) room else whole, maxHeight = maxOf(most, (2 * NousType.screenTitle.fontSize.toPx()).toInt())))
            val right = c.maxWidth - end - (state?.width ?: 0)
            if (beside) {
                val row = maxOf(name.height, state?.height ?: 0)
                val block = if (under) row + line.height else row
                val first = maxOf(c.minHeight, back?.height ?: 0, block)
                layout(c.maxWidth, if (under) first else first + line.height + gap) {
                    val top = (first - block) / 2
                    back?.placeRelative(small, (first - back.height) / 2)
                    name.placeRelative(left, top + (row - name.height) / 2)
                    state?.placeRelative(right, top + (row - state.height) / 2)
                    line.placeRelative(if (under) left else edge, if (under) top + row else first)
                }
            } else {
                val first = if (back == null) 0 else maxOf(back.height, state?.height ?: 0)
                val below = first + name.height + if (back == null && state != null) state.height + small else 0
                layout(c.maxWidth, below + line.height + gap) {
                    back?.placeRelative(small, (first - back.height) / 2)
                    name.placeRelative(edge, first)
                    if (back == null) state?.placeRelative(edge, name.height + small) else state?.placeRelative(right, (first - state.height) / 2)
                    line.placeRelative(edge, below)
                }
            }
        }
    }
}

internal val LINE_BREAKS = Regex("\\s*\\R\\s*")

/** What one presses in the navy bar. Paused like a [NousButton]: it keeps the keyboard's focus. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun BarButton(label: String, enabled: Boolean = true, onClick: () -> Unit) {
    val press = rememberPress(enabled, onClick)
    CompositionLocalProvider(LocalRippleConfiguration provides pressLook(pressed = enabled)) {
        Box(
            Modifier.clip(CircleShape).then(press.watch).clickable(role = Role.Button, onClick = press::end).semantics { if (!enabled) disabled() }
                .heightIn(min = Dimens.touch).padding(horizontal = 13.dp).alpha(if (enabled) 1f else PAUSED),
            contentAlignment = Alignment.Center,
        ) { Text(label, style = NousType.label, color = LocalNousTheme.current.barInk) }
    }
}

/** The state of the connection in words. What needs the owner has the warning colour too. */
@Composable
fun LivePill(connection: Connection, refused: Refusal?) {
    val t = LocalNousTheme.current
    val lost = connection == Connection.ERROR
    val word = if (connection == Connection.ERROR && refused != null) "Not paired" else when (connection) {
        Connection.LIVE -> "Live"; Connection.CONNECTING -> "Connecting"; Connection.RESYNCING -> "Resyncing"; Connection.ERROR -> "Offline"
    }
    Text(word, style = NousType.pill, color = if (lost) t.warn else t.bar, modifier = Modifier.background(if (lost) t.warnTint else t.barSoft, CircleShape).padding(horizontal = 10.dp, vertical = 3.dp).semantics { contentDescription = "Connection: ${word.lowercase()}" })
}

/** "Chat", "Cards" and "Settings", on these three screens. */
@Composable
fun BottomBar(route: Route, needsYou: Int, unread: Int?, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    Column(Modifier.atLowerEdge().fillMaxWidth().background(t.bg)) {
        Hairline()
        EvenRow(Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom + WindowInsetsSides.Horizontal)).padding(horizontal = Dimens.edge, vertical = 8.dp)) {
            for (place in places(needsYou, unread)) BarItem(place, place.route == route) { navigate(place.route) }
        }
    }
}

@Composable
private fun BarItem(place: Place, current: Boolean, onClick: () -> Unit) {
    val t = LocalNousTheme.current
    Row(
        Modifier
            .then(if (current && t.light) Modifier.shadow(1.dp, CircleShape, ambientColor = t.bar.copy(alpha = 0.5f), spotColor = t.bar.copy(alpha = 0.5f)) else Modifier)
            .clip(CircleShape)
            .then(if (current) Modifier.background(t.surface) else Modifier)
            .then(if (current && !t.light) Modifier.border(1.dp, t.border, CircleShape) else Modifier)
            .clickable(role = Role.Tab, onClick = onClick)
            .widthIn(min = Dimens.touch).heightIn(min = maxOf(Dimens.touch, countSize() + 20.dp))   // an item without a count is as high as one with it
            .padding(horizontal = 6.dp, vertical = 10.dp)   // 6, so that they need few rows at 200% text
            .semantics(mergeDescendants = true) { selected = current; contentDescription = place.spoken },
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.CenterHorizontally),
    ) {
        Text(place.name, style = if (current) NousType.section else NousType.label, color = if (current) t.text else t.muted)
        if (place.count > 0) Count(place.count, t.accent, t.onAccent)
    }
}

/** How wide a part is in a horizontal list, where the width has no end. */
internal val NO_END = 280.dp

/** Equal columns while every part fits into one. Otherwise each part is as wide as its words, and what is too much for a row goes into the next. */
@Composable
internal fun EvenRow(modifier: Modifier = Modifier, content: @Composable () -> Unit) = Layout(content, modifier) { parts, c ->
    val gap = 4.dp.roundToPx()
    val whole = if (c.hasBoundedWidth) c.maxWidth else NO_END.roundToPx()
    val column = ((whole + gap) / parts.size.coerceAtLeast(1) - gap).coerceAtLeast(0)
    val even = parts.all { it.maxIntrinsicWidth(Constraints.Infinity) <= column }
    val rows = mutableListOf<MutableList<Placeable>>()
    for (part in parts) {
        val p = part.measure(if (even) Constraints.fixedWidth(column) else Constraints(maxWidth = whole))
        if (rows.isEmpty() || rows.last().sumOf { it.width + gap } + p.width > whole) rows += mutableListOf<Placeable>()
        rows.last() += p
    }
    val heights = rows.map { row -> row.maxOf { it.height } }
    layout(whole, heights.sum() + gap * (rows.size - 1).coerceAtLeast(0)) {
        var y = 0
        rows.forEachIndexed { i, row ->
            val free = if (row.size == 1) 0 else (whole - row.sumOf { it.width }) / (row.size - 1)
            var x = 0
            for (p in row) { p.placeRelative(x, y + (heights[i] - p.height) / 2); x += p.width + free }
            y += heights[i] + gap
        }
    }
}

/** A screen's content: scrolls, 16 dp from the edge, never wider than one can read. */
@Composable
fun Page(modifier: Modifier = Modifier, gap: Dp = 8.dp, scroll: ScrollState = rememberScrollState(), content: @Composable ColumnScope.() -> Unit) {
    var width by remember { mutableIntStateOf(0) }
    // In another width the words have another height, and the scroll state keeps only pixels: the reader stays at the same part of the page.
    LaunchedEffect(scroll) {
        var last = Triple(0, 0, 0); var part = 0f
        snapshotFlow { Triple(width, scroll.value, scroll.maxValue + scroll.viewportSize) }.collect { now ->
            if (last.first != 0 && now.first != last.first && part > 0f) { scroll.dispatchRawDelta(part * now.third - now.second); last = now.copy(second = scroll.value) }
            else if (now != last) { part = now.second.toFloat() / now.third.coerceAtLeast(1); last = now }
        }
    }
    Box(modifier.fillMaxSize().onSizeChanged { width = it.width }.verticalScroll(scroll), contentAlignment = Alignment.TopCenter) {
        Column(Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom + WindowInsetsSides.Horizontal)).widthIn(max = LocalLine.current + Dimens.edge * 2).fillMaxWidth().padding(Dimens.edge), verticalArrangement = Arrangement.spacedBy(gap), content = content)
    }
}

/** For a screen that [holds] tables or groups: where two of them have room beside each other, its page gets wider than a text may run. */
@Composable
internal fun WidePage(holds: Boolean = true, content: @Composable () -> Unit) {
    val two = 848.dp * LocalDensity.current.fontScale.coerceAtLeast(1f)   // a window of 960 without its rail
    CompositionLocalProvider(LocalLine provides if (holds && LocalConfiguration.current.screenWidthDp.dp >= two) Dimens.wide else LocalLine.current, content = content)
}

/** Whether groups stand beside each other on this page. */
@Composable
internal fun twoGroups() = LocalLine.current >= Dimens.wide

/** A card. [quiet] is one that needs nothing any more: an answered card, or the old place of an app that has moved. */
@Composable
fun NousCard(modifier: Modifier = Modifier, quiet: Boolean = false, padding: PaddingValues = PaddingValues(16.dp), gap: Dp = 12.dp, content: @Composable ColumnScope.() -> Unit) {
    val t = LocalNousTheme.current
    val shape = RoundedCornerShape(Dimens.card)
    val lifted = t.light && !quiet
    Column(
        modifier.fillMaxWidth()
            // Android's own shadow, set to look like the drawn one. `dropShadow` is exact, but paints a picture as large as the card, and an open app can be very long.
            .then(if (lifted) Modifier.shadow(12.dp, shape, ambientColor = t.bar.copy(alpha = 0.4f), spotColor = t.bar.copy(alpha = 0.4f)) else Modifier)
            .background(if (!quiet) t.surface else if (t.light) t.surfaceHover else t.bg, shape)   // in the dark surfaceHover is brighter than a live card
            .then(if (lifted) Modifier else Modifier.border(1.dp, t.border, shape))
            .clip(shape).padding(padding),
        verticalArrangement = Arrangement.spacedBy(gap), content = content,
    )
}

/** "Needs you", "Apps": the name of a group, with an optional quiet button at its right. */
@Composable
fun GroupHeading(text: String, modifier: Modifier = Modifier, action: @Composable () -> Unit = {}) {
    Row(modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Text(text, style = NousType.group, color = LocalNousTheme.current.text, modifier = Modifier.weight(1f).semantics { heading() })
        action()
    }
}

@Composable
fun Hairline(modifier: Modifier = Modifier) = HorizontalDivider(modifier, thickness = 1.dp, color = LocalNousTheme.current.border)

enum class PillTone { Plain, Ok, Warn, Crit, Wait, Info }

@Composable
fun Pill(text: String, tone: PillTone = PillTone.Plain, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    val (ground, ink) = when (tone) {
        PillTone.Plain -> t.surfaceHover to t.muted; PillTone.Ok -> t.okTint to t.ok; PillTone.Warn -> t.warnTint to t.warn
        PillTone.Crit -> t.critTint to t.crit; PillTone.Wait -> t.waitTint to t.wait; PillTone.Info -> t.infoTint to t.info
    }
    Text(text, style = NousType.pill, color = ink, modifier = modifier.background(ground, CircleShape).padding(horizontal = 10.dp, vertical = 3.dp))
}

/** A screen that has only something to say: what happened, what to do, one button. */
@Composable
fun Notice(title: String, text: String, button: String? = null, onClick: () -> Unit = {}, below: @Composable ColumnScope.() -> Unit = {}) {
    val t = LocalNousTheme.current
    Page(gap = 24.dp) {
        Column(Modifier.padding(top = 12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(title, style = NousType.headline, color = t.text, modifier = Modifier.semantics { heading() })
            Text(text, style = NousType.body, color = t.text)
        }
        if (button != null) NousButton(onClick, Modifier.fillMaxWidth(), kind = ButtonKind.Primary) { Text(button) }
        below()
    }
}

/** For what cannot be taken back. [confirm] names what happens, [keep] what does not. Only the first answer counts, and the caller takes the question away after it. */
@Composable
fun AskFirst(question: String, text: String, confirm: String, keep: String, onConfirm: () -> Unit, onDismiss: () -> Unit, danger: Boolean = true) {
    val t = LocalNousTheme.current
    val answered = remember { booleanArrayOf(false) }   // no state: a second press comes before the next drawing
    fun answer(then: () -> Unit) { if (!answered[0]) { answered[0] = true; then() } }
    AlertDialog(
        onDismissRequest = { answer(onDismiss) },
        title = { Text(question, style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() }) },
        text = { Text(text, style = NousType.body, color = t.text, modifier = Modifier.verticalScroll(rememberScrollState())) },   // large text on a low screen
        confirmButton = { NousButton(onClick = { answer(onConfirm) }, kind = if (danger) ButtonKind.Danger else ButtonKind.Primary) { Text(confirm) } },
        dismissButton = { NousButton(onClick = { answer(onDismiss) }, kind = ButtonKind.Borderless) { Text(keep) } },
        containerColor = t.surface, shape = RoundedCornerShape(Dimens.card),
    )
}

/**
 * A field with its name above it and a hint, or what is wrong, below. A screen reader reads name and hint with the field.
 * An error is said at once when it takes the hint's place, so a field that can have one needs a hint.
 */
@Composable
fun LabelledField(
    label: String, value: String, onValueChange: (String) -> Unit, hint: String = "", error: String = "",
    style: TextStyle = NousType.body, keyboard: KeyboardOptions = KeyboardOptions.Default, enabled: Boolean = true, singleLine: Boolean = true,
) {
    val t = LocalNousTheme.current
    val wrong = error.isNotEmpty()
    NousField(
        value, onValueChange, Modifier.fillMaxWidth().semantics { if (wrong) error(error) }, enabled, wrong, style, keyboard, singleLine = singleLine,
        above = { FieldName(label) },
        below = {
            if (wrong || hint.isNotEmpty()) Text(
                if (wrong) error else hint, style = NousType.small, color = if (wrong) t.crit else t.muted,
                modifier = Modifier.semantics(mergeDescendants = wrong) { if (wrong) liveRegion = LiveRegionMode.Polite },
            )
        },
    )
}

/** The name above a field. */
@Composable
internal fun FieldName(text: String) {
    if (text.isNotEmpty()) Text(text, Modifier.padding(vertical = 2.dp), style = NousType.label, color = LocalNousTheme.current.text)
}

/**
 * The box one types into, for a screen and for a card. Not Material's field: that one is 56 high.
 * [above] and [below] belong to the field, so a tap on its name opens the keyboard and a screen reader reads them with it.
 */
@Composable
internal fun NousField(
    value: String, onValueChange: (String) -> Unit, modifier: Modifier = Modifier, enabled: Boolean = true, wrong: Boolean = false,
    style: TextStyle = NousType.body, keyboard: KeyboardOptions = KeyboardOptions.Default, actions: KeyboardActions = KeyboardActions.Default, visual: VisualTransformation = VisualTransformation.None,
    readOnly: Boolean = false, singleLine: Boolean = true, minLines: Int = 1, placeholder: String = "", above: @Composable () -> Unit = {}, below: @Composable () -> Unit = {},
) {
    val t = LocalNousTheme.current
    val shape = RoundedCornerShape(Dimens.tile)
    val interaction = remember { MutableInteractionSource() }
    val focused by interaction.collectIsFocusedAsState()
    BasicTextField(
        value, onValueChange, modifier.widthIn(max = NO_END).alpha(if (enabled) 1f else PAUSED), enabled = enabled, readOnly = readOnly, textStyle = style.copy(color = t.text), keyboardOptions = keyboard, keyboardActions = actions,
        singleLine = singleLine, minLines = minLines, maxLines = if (singleLine) 1 else 8, visualTransformation = visual, interactionSource = interaction, cursorBrush = SolidColor(t.accent),
    ) { typed ->
        Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
            above()
            Box(
                Modifier.fillMaxWidth().heightIn(min = Dimens.touch).background(t.surface, shape)
                    .border(if (focused || wrong) 2.dp else 1.dp, if (wrong) t.crit else if (focused) t.accent else t.field, shape)
                    .padding(horizontal = 14.dp, vertical = 12.dp),
                contentAlignment = Alignment.CenterStart,
            ) {
                if (value.isEmpty() && placeholder.isNotEmpty()) Text(placeholder, style = style, color = t.muted)
                typed()
            }
            below()
        }
    }
}

@Composable
fun ValueRow(name: String, value: String) = ValueRow(name) { Text(value, style = NousType.rowValue, color = LocalNousTheme.current.text) }

/** A name at the left and its value at the right, or under the name when both do not fit on a line. One stop for a screen reader. */
@Composable
fun ValueRow(name: String, least: Dp = 44.dp, value: @Composable () -> Unit) {
    FlowRow(
        Modifier.semantics(mergeDescendants = true) { }.fillMaxWidth().heightIn(min = least).padding(vertical = 7.dp),
        horizontalArrangement = Arrangement.SpaceBetween, verticalArrangement = Arrangement.Center, itemVerticalAlignment = Alignment.CenterVertically,
    ) {
        Text(name, style = NousType.row, color = LocalNousTheme.current.text, modifier = Modifier.padding(end = 12.dp))
        value()
    }
}
