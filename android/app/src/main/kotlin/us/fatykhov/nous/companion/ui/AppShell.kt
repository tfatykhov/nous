package us.fatykhov.nous.companion.ui

import android.content.res.Configuration
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.focusable
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.gestures.detectHorizontalDragGestures
import androidx.compose.foundation.gestures.waitForUpOrCancellation
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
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
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.size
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
import androidx.compose.material3.VerticalDragHandle
import androidx.compose.material3.VerticalDragHandleDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.Stable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.key
import androidx.compose.ui.input.key.onKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.input.pointer.PointerEvent
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.PointerEventType
import androidx.compose.ui.input.pointer.PointerInputChange
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.LayoutCoordinates
import androidx.compose.ui.layout.onPlaced
import androidx.compose.ui.node.ModifierNodeElement
import androidx.compose.ui.node.PointerInputModifierNode
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.CustomAccessibilityAction
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.customActions
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.isTraversalGroup
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Details
import us.fatykhov.nous.companion.data.Settings
import kotlin.math.abs
import kotlin.math.roundToInt

enum class WindowLayout { PHONE, ONE_PANE, TWO_PANES }

/**
 * How the frame divides a window of this size. It is the size of the whole window, which the keyboard does not change.
 * From 960 on, both panes are at least as wide as a phone, also beside the wider rail of the largest text.
 */
fun layoutFor(width: Dp, height: Dp): WindowLayout = when {
    width < 600.dp -> WindowLayout.PHONE
    width < 960.dp || height < 480.dp -> WindowLayout.ONE_PANE
    else -> WindowLayout.TWO_PANES
}

/** What the window has room for. */
@Composable
internal fun roomFor(): WindowLayout = LocalWindowInfo.current.containerDpSize.let { layoutFor(it.width, it.height) }

/** What is shown: two panes only while the owner wants them. */
@Composable
internal fun windowLayout(settings: Settings): WindowLayout = roomFor().let { if (it == WindowLayout.TWO_PANES && !settings.sideBySide) WindowLayout.ONE_PANE else it }

/** The chat's pane beside another one, in the [room] beside the rail, while the owner has not dragged the line. */
private fun chatWidth(room: Dp): Dp = (room * 0.4f).coerceIn(360.dp, 520.dp)

/** Both panes stay as wide as a phone. */
private fun fit(chat: Dp, room: Dp): Dp = chat.coerceIn(360.dp, maxOf(360.dp, room - 361.dp))

/** How a screen's head is drawn: the navy bar of a phone, the head of the one or left pane, or that of the right pane, with "Hide". */
enum class Head { BAR, PANE, BESIDE }

val LocalHead = staticCompositionLocalOf { Head.BAR }

/** The card that stands open beside the chat, or null. The chat marks its place. */
val LocalShownBeside = compositionLocalOf<String?> { null }

/** The steps lie over the chat, in a window of their own that speaks for it. */
internal val LocalCovered = compositionLocalOf { false }

/** How wide a page may get. Beside the chat it has a little more than alone. */
internal val LocalLine = staticCompositionLocalOf { Dimens.line }

/** What the system covers for good: its bars and a camera, not the keyboard. */
private val covered: WindowInsets
    @Composable get() = WindowInsets.systemBars.union(WindowInsets.displayCutout)

/** The chat is read by its own screen, which is missing while there is no chat: on each return and once a minute, so that its column comes without a restart. */
@Composable
private fun AskForTheChat(graph: AppGraph, again: Boolean = true) {
    var minute by remember { mutableIntStateOf(0) }
    if (again) LaunchedEffect(Unit) { while (true) { delay(60_000); minute++ } }
    LifecycleResumeEffect(graph, minute) {
        graph.chat.onScreen(true)
        onPauseOrDispose { graph.chat.onScreen(false) }
    }
}

/**
 * What stands around the screens: on a phone the bar below them; in a wider window the rail at their side, and where there is room
 * for it the chat at the left with the rest beside it: the steps of a reply, the open card, Settings, what Nous sees now, else the cards. Without a [chat] there is one pane.
 * The list of earlier conversations and that of the updates take the chat's place there, with the one that is read beside it.
 * [screen] draws the screen of a route. [alone]: Connect and Pair lead nowhere else and stand as on a phone. [under]: what Settings cover, else [route].
 *
 * All of it is one tree whose parts come and go, so that the chat and the card have a single place each in the code. They keep what was
 * typed, their scroll position, the open tab and the keyboard when the window changes. Drawn in a branch for each layout they would start anew.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun AppShell(graph: AppGraph, route: Route, alone: Boolean, chat: Boolean, navigate: (Route) -> Unit, live: LiveView? = null, under: Route = route, screen: @Composable (Route) -> Unit) {
    val t = LocalNousTheme.current
    val layout = windowLayout(graph.settings)
    val bothFit = roomFor() == WindowLayout.TWO_PANES   // asked each time: a call that comes and goes would shift what stands after it, and `kept` finds nothing again
    val wide = !alone && layout != WindowLayout.PHONE
    val own = !alone && chat && layout == WindowLayout.TWO_PANES
    // Where the owner wants one column and the window has room for two, the chat lends the second to what Nous sees. While they type
    // it neither comes nor goes: the field and its buttons stay where they are.
    var held by remember { mutableStateOf<LiveView?>(null) }
    var inTheChat by remember { mutableStateOf(false) }   // the focus, not the keyboard on the screen: a tablet can have one of its own
    val typing = rememberShown(graph) { graph.chat.run { draft.isNotEmpty() || filling } } && inTheChat
    val lends = !alone && chat && !own && route == Route.Chat && bothFit
    val lent = if (!lends || typing && held == null) null else live?.takeIf { it.mayStandBeside } ?: held?.takeIf { typing }
    SideEffect { held = lent }
    // A conversation of old and an update take the whole window: their list stands where the chat stood, also where the owner wants one column.
    // An update that was opened from the chat stands beside the chat.
    val list = if (alone || !chat || !bothFit) null else when { route is Route.Earlier -> Route.Earlier(); route == Route.Updates || (route as? Route.Report)?.from == Route.Updates -> Route.Updates; else -> null }
    val reading = list != null
    // The steps of one reply, while it is there to be read, its screen is shown and the owner stays where they opened them: beside the chat where two columns fit, else over it.
    // It may have none for a moment: Nous takes a short "Thinking" away when it ends.
    val asked = graph.details
    val from = remember(asked) { route }
    val steps = rememberShown(graph, asked) { asked?.let { d -> (if (d.past) graph.earlier.reader.rows else graph.chat.shown).find { it.id == d.reply } }?.takeIf { graph.chat.state.open } }.takeIf { !alone && route == from && (own || asked?.past == true || route == Route.Chat) }
    LaunchedEffect(asked, steps == null) { if (steps == null) graph.details = null }
    val stepsBeside = steps != null && !asked!!.past && chat && (own || route == Route.Chat && bothFit)
    // Beside the chat, who watches the newest steps goes on with those of the next reply as soon as it has any.
    // One that had steps stays the newest without them, or the panel would go back to the reply before it.
    val before = remember { arrayOf<Long?>(null) }
    val newest = rememberShown(graph) { graph.chat.shown.lastOrNull { it.steps != null || it.id == before[0] }?.id }
    SideEffect {
        if (stepsBeside && newest != null && newest != before[0] && steps?.id == before[0]) graph.details = Details(newest)
        before[0] = newest
    }
    // A file is read where the steps stand, and before them, for as long as its screen is shown.
    val file = graph.reading
    val fileFrom = remember(file) { route }
    LaunchedEffect(file, route, alone) { if (file != null && (alone || route != fileFrom)) graph.reading = null }
    val fileBeside = file != null && chat && (own || reading || route == Route.Chat && bothFit)
    val two = own || lent != null || reading || stepsBeside || fileBeside
    val opened = if (alone) null else route as? Route.Opened
    fun paneOf(route: Route) = if (two && route == Route.Chat) Route.Inbox else route   // the pane beside the chat is never empty
    val beside = paneOf(route)
    // While the steps or what Nous sees stand in its place, that pane keeps where it was scrolled to and what was open in it. So does the screen that Settings cover. No longer: another one leaves nothing behind.
    val kept = rememberSaveableStateHolder()
    fun placeOf(route: Route) = (route as? Route.Surface)?.id ?: route.javaClass.name
    val place = placeOf(beside)
    for (one in setOf(place, placeOf(paneOf(under)))) key(one) { DisposableEffect(Unit) { onDispose { kept.removeState(one) } } }
    val busy = remember { Busy() }
    LaunchedEffect(busy) { snapshotFlow { busy.touched }.collectLatest { if (it > 0) { delay(BUSY_MS); busy.recent = false } } }
    var beheld by remember { mutableStateOf(false) }   // what stands there already is not sent away by a touch on it
    val seen = lent ?: live?.takeIf { own && beside == Route.Inbox && it.mayStandBeside && (beheld || !busy.now) }
    SideEffect { beheld = seen != null }
    val watching = seen.takeIf { !stepsBeside && !fileBeside }
    val waiting = graph.store.ordered().count(::needsYou)
    if (!alone && !chat && layout == WindowLayout.TWO_PANES && route != Route.Chat && graph.store.connection == Connection.LIVE) AskForTheChat(graph)
    // Until the first answer nothing is known, and the bar would change its items at every start. A server without updates says nothing of them.
    val unread = rememberShown(graph, chat) { if (chat) graph.updates.unread ?: 0.takeIf { graph.chat.state != ChatState.LIVE } else null }
    // The emulator checks find a part by its test tag, which uiautomator sees only as a resource id. A dialog is a window of its own and sets this again.
    Row(Modifier.fillMaxSize().background(t.bg).semantics { testTagsAsResourceId = true }) {
        val at = if (own && route is Route.Report) Route.Updates else (opened?.from ?: route).let { if (it is Route.Earlier) Route.Chat else it }
        // All that is on the screen: beside the chat a second one, unless what stands there belongs to the chat.
        val here = if (!own || reading) setOf(at) else if (watching != null || stepsBeside || fileBeside) setOf(Route.Chat) else setOf(Route.Chat, if (at == Route.Chat) Route.Inbox else at)
        if (wide) Rail(graph, here, own && !reading, chatAlone = route == Route.Chat || route is Route.Earlier, waiting, unread) { graph.details = null; graph.reading = null; if (own && it == Route.Inbox) live?.toChat(); navigate(it) }
        BoxWithConstraints(Modifier.weight(1f)) {   // the rail is as wide as its words
            // The chat's reads bring the news of the updates too. Asked in here, beside the screens: outside, it would begin before the chat's own screen ends, and that would end it.
            // Without a chat too, or "Check again" there would ask nothing; where two panes fit, the line above does it then.
            if (!alone && (reading || !two && (chat || layout != WindowLayout.TWO_PANES) && (route == Route.Updates || route is Route.Report || route is Route.Earlier))) AskForTheChat(graph, again = false)
            val direction = LocalLayoutDirection.current; val end = covered.only(WindowInsetsSides.End)
            val room = maxWidth - with(LocalDensity.current) { (end.getLeft(this, direction) + end.getRight(this, direction)).toDp() }
            // The place under the finger. It is kept as a share only when the finger lets go; another window begins without it.
            var dragged by remember(room) { mutableStateOf<Dp?>(null) }
            // Not a function: two references to a local one are equal, whatever they hold, and the handle would go on with the old room.
            val chatNow = { fit(dragged ?: graph.settings.chatShare?.let { room * it } ?: chatWidth(room), room) }
            val chatPane = if (reading) chatWidth(room) else chatNow()
            val bar = opened == null && !wide && !alone && !WindowInsets.isImeVisible   // the keyboard needs the room more
            val low = if (bar) Modifier.consumeWindowInsets(WindowInsets.navigationBars.only(WindowInsetsSides.Bottom)) else Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom))
            Column(if (wide) Modifier.consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.Start)) else Modifier) {
                // The status bar has light signs over its whole width, so it is navy above the pale panes too.
                if (wide) Spacer(Modifier.fillMaxWidth().background(t.bar).windowInsetsTopHeight(WindowInsets.safeDrawing))
                Box(Modifier.weight(1f).then(if (wide) Modifier.consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.Top)) else Modifier)) { Row {
                    if (two || route == Route.Chat) Pane(
                        if (wide) Head.PANE else Head.BAR, if (two) chatPane else room, shownBeside = (opened as? Route.Surface)?.id,
                        modifier = (if (two) Modifier.width(chatPane).consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.End)) else Modifier.weight(1f)).then(low).onFocusChanged { inTheChat = it.hasFocus },
                    ) { CompositionLocalProvider(LocalCovered provides (steps != null && !stepsBeside), LocalLive provides live?.let { LiveInChat(it, beside = watching != null || steps?.id == it.now.reply) }) { screen(list ?: Route.Chat) } }
                    if (two) VerticalDivider(thickness = 1.dp, color = t.border)
                    if (beside != Route.Chat) Pane(
                        if (two && (opened != null || reading || watching != null || stepsBeside || fileBeside)) Head.BESIDE else if (wide) Head.PANE else Head.BAR, if (two) room - chatPane - 1.dp else room,
                        line = if (two) 688.dp else Dimens.line, modifier = Modifier.weight(1f).then(low).then(if (own && seen == null && !stepsBeside && !fileBeside) busy.watch else Modifier),
                    ) { if (fileBeside) key(file) { val hide = { graph.reading = null }; BackHandler(onBack = hide); FileFrame(graph, file.file.name, "Hide", hide, file.file) { FileContent(graph, file.file) } } else if (stepsBeside) { BackHandler { graph.details = null }; StepsPanel(graph, steps, live?.takeIf { it.now.reply == steps.id }) { graph.details = null } } else if (watching != null) LiveScreen(graph, watching) { held = null; watching.hide() } else kept.SaveableStateProvider(place) { screen(beside) } }
                }
                    // After the panes, so that it lies above them, and in the middle of what the keyboard leaves.
                    if (two && !reading) PaneHandle(
                        chatNow, room, Modifier.align(Alignment.CenterStart).then(low).offset { IntOffset((chatNow() - 23.5.dp).roundToPx(), 0) }, drag = { dragged = it },
                        keep = { width ->
                            dragged = null
                            val to = width?.let { fit(it, room) }
                            if (to != chatNow()) graph.settings.chatShare = to?.let { it / room }   // at the limit nothing moves, and the choice for a wider window stays
                        },
                    )
                }
                if (bar) BottomBar(route, waiting, unread, navigate)
            }
        }
    }
    // Not under a window that lies above this one: that has its own.
    val message = @Composable { if (graph.viewing == null && graph.watching == null && graph.seeing == null && (file == null || fileBeside)) SaveMessage(graph) }
    if (steps == null || stepsBeside) message()
    else StepsSheet({ graph.details = null }) {
        StepsPanel(graph, steps, live?.takeIf { it.now.reply == steps.id }) { graph.details = null }
        if (!asked!!.past) Aloud { graph.chat }
        CompositionLocalProvider(LocalLowerEdge provides remember { LowerEdge() }) { message() }
    }
    if (file != null && !fileBeside) key(file) {
        val close = { graph.reading = null }
        WholeScreen(t, close, { SaveMessage(graph) }) { FileFrame(graph, file.file.name, "Close", close, file.file) { FileContent(graph, file.file) } }
    }
}

/** Whether the owner is at the pane beside the chat: a field in it has the focus, or it was touched or scrolled just now. Then nothing takes its place. */
@Stable
private class Busy {
    var touched by mutableIntStateOf(0)
    var recent by mutableStateOf(false)
    private var focus by mutableStateOf(false)
    val now get() = recent || focus
    /** It only looks on: whatever is touched gets the touch as always. */
    val watch = Modifier.onFocusChanged { focus = it.hasFocus }.pointerInput(Unit) {
        awaitPointerEventScope {
            while (true) awaitPointerEvent(PointerEventPass.Initial).let { e ->
                if (e.type == PointerEventType.Scroll || e.changes.any { it.pressed || it.previousPressed }) { recent = true; touched++ }
            }
        }
    }
}

private const val BUSY_MS = 30_000L

/** What lies below gets the touches too, after this one: a list can be scrolled with a finger that began on the handle. */
private object SharesTouches : ModifierNodeElement<SharesTouches.Node>() {
    class Node : Modifier.Node(), PointerInputModifierNode {
        override fun onPointerEvent(pointerEvent: PointerEvent, pass: PointerEventPass, bounds: IntSize) = Unit
        override fun onCancelPointerInput() = Unit
        override fun sharePointerInputWithSiblings() = true
    }
    override fun create() = Node()
    override fun update(node: Node) = Unit
    override fun hashCode() = 1
    override fun equals(other: Any?) = other === this
}

/** What the line between the panes is dragged by. [width] is the chat's at the moment; [drag] follows the finger, [keep] is where it stays, null for the usual width. */
@Composable
private fun PaneHandle(width: () -> Dp, room: Dp, modifier: Modifier, drag: (Dp) -> Unit, keep: (Dp?) -> Unit) {
    val t = LocalNousTheme.current
    val now by rememberUpdatedState(width); val follow by rememberUpdatedState(drag); val stay by rememberUpdatedState(keep)
    val place = remember { arrayOfNulls<LayoutCoordinates>(1) }
    val source = remember { MutableInteractionSource() }
    val focused by source.collectIsFocusedAsState()
    val rtl = LocalLayoutDirection.current == LayoutDirection.Rtl
    fun step(by: Float): Boolean { keep(width() + room * by); return true }
    Box(
        modifier.size(Dimens.touch, 72.dp).then(SharesTouches)
            .onPlaced { place[0] = it }
            // By the finger's place in the window. Its steps on the handle, which moves along, do not add up: one that ends where it was on the handle is not reported.
            .pointerInput(rtl) {
                var line = 0f; var from = Float.NaN
                fun end() { if (!from.isNaN()) stay(line.toDp()); from = Float.NaN }
                detectHorizontalDragGestures(onDragEnd = ::end, onDragCancel = ::end) { change, step ->
                    val at = place[0]!!.localToRoot(change.position).x
                    if (from.isNaN()) { from = at - step; line = now().toPx() }
                    line += (at - from) * if (rtl) -1 else 1; from = at
                    follow(line.toDp())
                }
            }
            .pointerInput(Unit) {
                val first = PointerEventPass.Initial   // before what lies below, so that a tap does not press that
                // Only on the line, where nothing else stands. Further out a tap is meant for the words or the button there, a drag still for the line.
                fun PointerInputChange.taken() = (abs(position.x - size.width / 2) <= Dimens.edge.toPx()).also { if (it) consume() }
                awaitEachGesture {
                    if (!awaitFirstDown(requireUnconsumed = false, first).taken()) return@awaitEachGesture
                    waitForUpOrCancellation(first) ?: return@awaitEachGesture
                    if (withTimeoutOrNull(viewConfiguration.doubleTapTimeoutMillis) { awaitFirstDown(requireUnconsumed = false, first) }?.taken() != true) return@awaitEachGesture
                    if (waitForUpOrCancellation(first) != null) stay(null)
                }
            }
            .onKeyEvent { it.type == KeyEventType.KeyDown && when (it.key) { Key.DirectionRight -> step(if (rtl) -STEP else STEP); Key.DirectionLeft -> step(if (rtl) STEP else -STEP); else -> false } }
            .focusable(interactionSource = source)
            .semantics {
                contentDescription = "Width of the chat"; stateDescription = "${(width() / room * 100).roundToInt()} percent"
                customActions = listOf(CustomAccessibilityAction("Wider") { step(STEP) }, CustomAccessibilityAction("Narrower") { step(-STEP) }, CustomAccessibilityAction("Usual width") { keep(null); true })
            },
        contentAlignment = Alignment.Center,
    ) {
        Box(if (focused) Modifier.border(2.dp, t.accent, RoundedCornerShape(Dimens.tile)).padding(8.dp) else Modifier) {
            VerticalDragHandle(colors = VerticalDragHandleDefaults.colors(t.field, t.accent, t.accent), interactionSource = source)
        }
    }
}

/** How much of the room one press of an arrow key moves the line. */
private const val STEP = 0.05f

/** One screen and its share of the window. The parts of a card ask how wide the screen is; in a pane they are told [width]. */
@Composable
private fun Pane(head: Head, width: Dp, modifier: Modifier, shownBeside: String? = null, line: Dp = Dimens.line, content: @Composable () -> Unit) {
    val device = LocalConfiguration.current
    val own = remember(device, head, width.value.toInt()) { if (head == Head.BAR) device else Configuration(device).apply { screenWidthDp = width.value.toInt() } }
    Box(modifier.fillMaxHeight().then(if (head == Head.BAR) Modifier else Modifier.semantics { isTraversalGroup = true })) {
        CompositionLocalProvider(LocalHead provides head, LocalShownBeside provides shownBeside, LocalLine provides line, LocalConfiguration provides own, content = content)
    }
}

/** One item of the bar below and of the rail. */
internal class Place(val name: String, val route: Route, val count: Int = 0, private val counted: String = if (count == 1) "needs you" else "need you") {
    val spoken get() = if (count == 0) name else "$name, $count $counted"
}

/** [unread] is null where there are no updates. */
internal fun places(needsYou: Int, unread: Int?) = listOfNotNull(
    Place("Chat", Route.Chat), unread?.let { Place("Updates", Route.Updates, it, "unread") }, Place("Cards", Route.Inbox, needsYou), Place("Settings", Route.Settings),
)

/** A count is as wide as it is high, so that one digit stands in a circle in every text size. */
@Composable
internal fun countSize(): Dp = with(LocalDensity.current) { (NousType.count.fontSize.toPx() * NousType.count.lineHeight.value / NousType.count.fontSize.value).toDp() } + 4.dp

@Composable
internal fun Count(count: Int, ground: Color, ink: Color) =
    Text(if (count > 99) "99+" else "$count", style = NousType.count, color = ink, textAlign = TextAlign.Center, modifier = Modifier.background(ground, CircleShape).widthIn(min = countSize()).padding(horizontal = 6.dp, vertical = 2.dp))

/**
 * The items of the bar at the side of a wide window, and at the lower end the state of the connection. 112 wide, or what the longest row needs.
 * The items keep their places. [here] is what is on the screen: with [two] panes the chat and what stands beside it.
 */
@Composable
private fun Rail(graph: AppGraph, here: Set<Route>, two: Boolean, chatAlone: Boolean, needsYou: Int, unread: Int?, navigate: (Route) -> Unit) {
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
            for (place in places(needsYou, unread)) RailItem(place, place.route in here) { navigate(place.route) }
        }
        Box(Modifier.padding(start = 20.dp, top = Dimens.edge).width(least - 22.dp)) {
            // The chat has a connection of its own. Where both can be seen, the one that is not live speaks.
            val state = rememberShown(graph) { graph.chat.state }
            if (if (two) connectionOf(state) != Connection.LIVE else chatAlone) LivePill(connectionOf(state), Refusal.NOT_PAIRED.takeIf { state == ChatState.NOT_PAIRED })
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
internal fun PaneHead(title: String, onBack: (() -> Unit)?, action: (@Composable () -> Unit)?, person: (@Composable () -> Unit)? = null, second: @Composable () -> Unit) {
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
                .padding(start = if (onBack != null && !hides || person != null) 4.dp else Dimens.edge, top = 4.dp, end = if ((onBack != null && hides) || action != null) 4.dp else Dimens.edge, bottom = 4.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            if (onBack != null && !hides) OnPage(t.muted) { BarButton("Back", onClick = onBack) }
            if (person != null) Box(Modifier.padding(end = 8.dp)) { person() }
            FlowRow(Modifier.weight(1f).heightIn(max = LocalWindowInfo.current.containerDpSize.height * 0.4f).verticalScroll(scroll, enabled = tooLong), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                Text(title.replace(LINE_BREAKS, " "), style = NousType.screenTitle, color = t.text, modifier = Modifier.alignByBaseline().semantics { heading() })
                Box(Modifier.alignByBaseline()) { OnPage(t.text) { CompositionLocalProvider(LocalTextStyle provides NousType.small) { Column { second() } } } }
            }
            if (action != null) OnPage(t.muted, action)
            if (onBack != null && hides) OnPage(t.muted) { BarButton("Hide", onClick = onBack) }
        }
    }
}
