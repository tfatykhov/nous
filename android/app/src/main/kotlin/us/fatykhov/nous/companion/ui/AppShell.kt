package us.fatykhov.nous.companion.ui

import android.content.res.Configuration
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.displayCutout
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.foundation.layout.navigationBars
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.systemBars
import androidx.compose.foundation.layout.union
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.layout.windowInsetsTopHeight
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.Text
import androidx.compose.material3.VerticalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.isTraversalGroup
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph

enum class WindowLayout { PHONE, ONE_PANE, TWO_PANES }

/**
 * How the frame divides a window of this size. It is the size of the whole window, which the keyboard does not change.
 * [rail] is the width the rail really has, together with what the system covers at the sides.
 */
fun layoutFor(width: Dp, height: Dp, rail: Dp): WindowLayout = when {
    width < 600.dp -> WindowLayout.PHONE
    width < 840.dp || height < 480.dp || width - rail - listWidth(width - rail) < 360.dp -> WindowLayout.ONE_PANE
    else -> WindowLayout.TWO_PANES
}

/** The left one of two panes, in the [room] beside the rail. */
private fun listWidth(room: Dp): Dp = (room * 0.4f).coerceIn(360.dp, 440.dp)

/** How a screen's head is drawn: the navy bar of a phone, the head of the one or left pane, or that of the right pane, with "Hide". */
enum class Head { BAR, PANE, BESIDE }

val LocalHead = staticCompositionLocalOf { Head.BAR }

/** The card that stands in the right pane, or null. A list marks its row, the chat its card. */
val LocalShownBeside = compositionLocalOf<String?> { null }

/** How wide a page may get. A card beside its list has a little more than one that stands alone. */
internal val LocalLine = staticCompositionLocalOf { Dimens.line }

/** What the system covers for good: its bars and a camera, not the keyboard. */
private val covered: WindowInsets
    @Composable get() = WindowInsets.systemBars.union(WindowInsets.displayCutout)

/**
 * What stands around the screens: on a phone the bar below them; in a wider window the rail at their side, and where there is room
 * for it an open card beside its list. [screen] draws the screen of a route. [alone]: Connect and Pair lead nowhere else and stand as on a phone.
 *
 * All of it is one tree whose parts come and go, so that the card has a single place in the code. It keeps what was typed, its scroll
 * position, the open tab and the keyboard when the window changes. Drawn in a branch for each layout it would start anew.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun AppShell(graph: AppGraph, route: Route, alone: Boolean, navigate: (Route) -> Unit, screen: @Composable (Route) -> Unit) {
    val t = LocalNousTheme.current
    val window = LocalWindowInfo.current.containerDpSize
    val wide = !alone && layoutFor(window.width, window.height, rail = 0.dp) != WindowLayout.PHONE
    val card = if (alone) null else route as? Route.Surface
    val list = card?.from ?: route
    val waiting = graph.store.ordered().count(::needsYou)
    // The emulator checks find a part by its test tag, which uiautomator sees only as a resource id. A dialog is a window of its own and sets this again.
    Row(Modifier.fillMaxSize().background(t.bg).semantics { testTagsAsResourceId = true }) {
        if (wide) Rail(graph, list, waiting, navigate)
        BoxWithConstraints(Modifier.weight(1f)) {   // the rail is as wide as its words; what it leaves decides about the second pane
            val direction = LocalLayoutDirection.current; val end = covered.only(WindowInsetsSides.End)
            val room = maxWidth - with(LocalDensity.current) { (end.getLeft(this, direction) + end.getRight(this, direction)).toDp() }
            val two = card != null && wide && layoutFor(window.width, window.height, rail = window.width - room) == WindowLayout.TWO_PANES
            val bar = card == null && !wide && !alone && !WindowInsets.isImeVisible   // the keyboard needs the room more
            val low = if (bar) Modifier.consumeWindowInsets(WindowInsets.navigationBars.only(WindowInsetsSides.Bottom)) else Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom))
            Column(if (wide) Modifier.consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.Start)) else Modifier) {
                // The status bar has light signs over its whole width, so it is navy above the pale panes too.
                if (wide) Spacer(Modifier.fillMaxWidth().background(t.bar).windowInsetsTopHeight(WindowInsets.safeDrawing))
                Row(Modifier.weight(1f).then(if (wide) Modifier.consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.Top)) else Modifier)) {
                    if (card == null || two) Pane(
                        if (wide) Head.PANE else Head.BAR, if (two) listWidth(room) else room, shownBeside = card?.id,
                        modifier = (if (two) Modifier.width(listWidth(room)).consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.End)) else Modifier.weight(1f)).then(low),
                    ) { screen(list) }
                    if (two) VerticalDivider(thickness = 1.dp, color = t.border)
                    if (card != null) Pane(
                        if (two) Head.BESIDE else if (wide) Head.PANE else Head.BAR, if (two) room - listWidth(room) - 1.dp else room,
                        line = if (two) 688.dp else Dimens.line, modifier = Modifier.weight(1f).then(low),
                    ) { screen(card) }
                }
                if (bar) BottomBar(route, waiting, navigate)
            }
        }
    }
}

/** One screen and its share of the window. The parts of a card ask how wide the screen is; in a pane they are told [width]. */
@Composable
private fun Pane(head: Head, width: Dp, modifier: Modifier, shownBeside: String? = null, line: Dp = Dimens.line, content: @Composable () -> Unit) {
    val device = LocalConfiguration.current
    val own = remember(device, head, width) { if (head == Head.BAR) device else Configuration(device).apply { screenWidthDp = width.value.toInt() } }
    Box(modifier.fillMaxHeight().then(if (head == Head.BAR) Modifier else Modifier.semantics { isTraversalGroup = true })) {
        CompositionLocalProvider(LocalHead provides head, LocalShownBeside provides shownBeside, LocalLine provides line, LocalConfiguration provides own, content = content)
    }
}

/** One item of the bar below and of the rail. */
internal class Place(val name: String, val route: Route, val count: Int = 0) {
    val spoken get() = if (count == 0) name else "$name, $count ${if (count == 1) "needs" else "need"} you"
}

internal fun places(needsYou: Int) = listOf(Place("Chat", Route.Chat), Place("Cards", Route.Inbox, needsYou), Place("Settings", Route.Settings))

/** A count is as wide as it is high, so that one digit stands in a circle in every text size. */
@Composable
internal fun countSize(): Dp = with(LocalDensity.current) { (NousType.count.fontSize.toPx() * NousType.count.lineHeight.value / NousType.count.fontSize.value).toDp() } + 4.dp

@Composable
internal fun Count(count: Int, ground: Color, ink: Color) =
    Text("$count", style = NousType.count, color = ink, textAlign = TextAlign.Center, modifier = Modifier.background(ground, CircleShape).widthIn(min = countSize()).padding(horizontal = 6.dp, vertical = 2.dp))

/** The items of the bar at the side of a wide window, and at the lower end the state of the connection, of the chat's own while that is the list. 112 wide, or what the longest row needs. */
@Composable
private fun Rail(graph: AppGraph, current: Route, needsYou: Int, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    // Room for the longest word of any state. Else the rail, and every pane with it, would get wider and narrower with the connection.
    val word = rememberTextMeasurer().measure("Connecting", NousType.pill).size.width
    val least = maxOf(112.dp, with(LocalDensity.current) { word.toDp() } + 42.dp)
    Column(
        Modifier.fillMaxHeight().background(t.bar)
            .windowInsetsPadding(covered.only(WindowInsetsSides.Start + WindowInsetsSides.Vertical))
            .verticalScroll(rememberScrollState())   // large text in a low window; it also keeps the rail together for a screen reader
            .padding(vertical = 12.dp).widthIn(min = least).width(IntrinsicSize.Max),
        verticalArrangement = Arrangement.SpaceBetween,
    ) {
        Column(Modifier.padding(horizontal = 10.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Text("Nous", style = NousType.railTitle, color = t.barInk, modifier = Modifier.padding(start = 10.dp, end = 10.dp, bottom = 16.dp).semantics { heading() })
            for (place in places(needsYou)) RailItem(place, place.route == current) { navigate(place.route) }
        }
        Box(Modifier.padding(start = 20.dp, top = Dimens.edge).width(least - 22.dp)) {
            if (current == Route.Chat) { val state = rememberShown(graph) { graph.chat.state }; LivePill(connectionOf(state), Refusal.NOT_PAIRED.takeIf { state == ChatState.NOT_PAIRED }) }
            else LivePill(graph.store.connection, graph.engine.refused)
        }
    }
}

@Composable
private fun RailItem(place: Place, current: Boolean, onClick: () -> Unit) {
    val t = LocalNousTheme.current
    Row(
        Modifier.clip(RoundedCornerShape(Dimens.tile)).then(if (current) Modifier.background(t.bg) else Modifier)
            .clickable(role = Role.Tab, onClick = onClick).fillMaxWidth().heightIn(min = Dimens.touch).padding(horizontal = 10.dp, vertical = 8.dp)
            .semantics(mergeDescendants = true) { selected = current; contentDescription = place.spoken },
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(place.name, Modifier.weight(1f), style = if (current) NousType.section else NousType.label, color = if (current) t.text else t.barSoft)
        if (place.count > 0) Count(place.count, if (current) t.accent else t.barSoft, if (current) t.onAccent else t.bar)
    }
}

/** What [TopBar] draws in a pane: the title and what belongs under it side by side, on the ground of the page. The state of the connection stands in the rail. */
@Composable
internal fun PaneHead(title: String, onBack: (() -> Unit)?, action: (@Composable () -> Unit)?, second: @Composable () -> Unit) {
    val t = LocalNousTheme.current
    val hides = LocalHead.current == Head.BESIDE
    val scroll = rememberScrollState(); val tooLong = scroll.canScrollForward || scroll.canScrollBackward   // what fits is nothing to scroll
    // What was made for the navy bar asks for the inks of the bar. Here it gets [ink] and the muted one.
    @Composable fun OnPage(ink: Color, content: @Composable () -> Unit) =
        CompositionLocalProvider(LocalNousTheme provides t.copy(barInk = ink, barSoft = t.muted), LocalContentColor provides t.muted, content = content)
    Box(Modifier.fillMaxWidth().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal)), contentAlignment = Alignment.TopCenter) {
        Row(
            // As wide as the page below it. A button has its own padding at each side of its word.
            Modifier.widthIn(max = LocalLine.current + Dimens.edge * 2).fillMaxWidth().heightIn(min = 56.dp)
                .padding(start = if (onBack != null && !hides) 4.dp else Dimens.edge, top = 4.dp, end = if ((onBack != null && hides) || action != null) 4.dp else Dimens.edge, bottom = 4.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            if (onBack != null && !hides) OnPage(t.muted) { BarButton("Back", onClick = onBack) }
            FlowRow(Modifier.weight(1f).heightIn(max = LocalWindowInfo.current.containerDpSize.height * 0.4f).verticalScroll(scroll, enabled = tooLong), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Text(title.replace(LINE_BREAKS, " "), style = NousType.screenTitle, color = t.text, modifier = Modifier.alignByBaseline().semantics { heading() })
                Box(Modifier.alignByBaseline()) { OnPage(t.text) { CompositionLocalProvider(LocalTextStyle provides NousType.small) { Column { second() } } } }
            }
            if (action != null) OnPage(t.muted, action)
            if (onBack != null && hides) OnPage(t.muted) { BarButton("Hide", onClick = onBack) }
        }
    }
}
