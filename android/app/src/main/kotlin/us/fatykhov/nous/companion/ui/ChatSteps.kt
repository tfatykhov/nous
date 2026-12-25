package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.collapse
import androidx.compose.ui.semantics.expand
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.DialogWindowProvider
import androidx.core.view.WindowCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.Step
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.core.sights
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Seeing

/**
 * The one line while Nous is at it: the sign, the running step ([words] until there are [steps]), the time since the question ([asked]) and "Details".
 * It is as high for every step. A narrow one has the time below the words, and with very large letters "Details" too.
 */
@Composable
internal fun Working(words: String, asked: Long?, steps: Steps?, writing: Boolean, sign: SignPlace? = null, live: LiveInChat? = null, graph: AppGraph? = null, open: Boolean = false, details: () -> Unit = {}) {
    val t = LocalNousTheme.current
    val now = steps?.items?.last()?.takeIf { it.running }
    val since = if (steps != null) rememberSince(steps) else if (asked != null) rememberSeconds(asked) { System.currentTimeMillis() - asked } else null
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        BoxWithConstraints(Modifier.fillMaxWidth()) {
            val narrow = maxWidth < 528.dp * LocalDensity.current.fontScale
            val below = maxWidth < 240.dp * LocalDensity.current.fontScale
            Column {
                Row(Modifier.fillMaxWidth().heightIn(min = Dimens.touch), Arrangement.spacedBy(BESIDE), Alignment.CenterVertically) {
                    WorkSign(pictureOf(now?.kind, writing), sign)
                    val both = Modifier.weight(1f).semantics(mergeDescendants = true) {}
                    @Composable fun What(modifier: Modifier = Modifier) =
                        Text(if (steps == null) words else now?.label ?: "Nous is working", modifier, style = NousType.rowValue, color = t.text, maxLines = 1, overflow = TextOverflow.Ellipsis)
                    @Composable fun Total() { if (since != null) Time(NousType.row, t.muted) { (steps?.seconds ?: 0.0) + since() } }
                    if (narrow) Column(both) { What(); Total() } else Row(both, Arrangement.spacedBy(BESIDE)) { What(Modifier.weight(1f)); Total() }
                    if (steps != null && !below) DetailsButton(open, Modifier.offset(x = 12.dp), details)
                }
                if (steps != null && below) DetailsButton(open, Modifier.padding(start = 40.dp), details)   // its words begin under those of the step
            }
        }
        if (now != null && since != null) {
            val slow by remember(now, since) { derivedStateOf { now.seconds + since() >= 60 } }
            if (slow) Text("This step is taking long.", Modifier.padding(start = 40.dp + BESIDE), style = NousType.small, color = t.text)
        }
        if (graph != null && live != null && !live.beside) LiveUnderLine(graph, live.view)
    }
}

/** From the sign to the words. */
private val BESIDE = 12.dp

/**
 * The one line of a reply that has ended. "Copy" stands in it for [copy], before "Details". What did not work has a line of its own below,
 * so that its length moves nothing; a press on it [show]s that step.
 */
@Composable
internal fun StepsDone(steps: Steps, sign: SignPlace? = null, copy: ReplyWords? = null, open: Boolean = false, details: () -> Unit = {}, show: () -> Unit = {}) = Column {
    FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
        // As high as the buttons also without them beside it: the sign keeps its place when those go below.
        Row(Modifier.heightIn(min = Dimens.touch), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            StillSign(sign)
            Text(steps.summary, style = NousType.small, color = LocalNousTheme.current.muted)
        }
        // Its words end where the line ends, or begin under those of the summary.
        val buttons = Modifier.padding(start = 8.dp).offset(x = 12.dp)
        if (copy == null) DetailsButton(open, buttons, details) else ReplyButtons(copy, buttons) { DetailsButton(open, Modifier, details) }
    }
    steps.failed?.let { words ->
        Box(
            Modifier.fillMaxWidth().clip(RoundedCornerShape(Dimens.tile)).clickable(onClickLabel = "show the step", role = Role.Button, onClick = show).heightIn(min = Dimens.touch).padding(vertical = 8.dp),
            Alignment.CenterStart,
        ) { Text(words, style = NousType.small, color = LocalNousTheme.current.crit) }
    }
}

@Composable
internal fun DetailsButton(open: Boolean, modifier: Modifier, onClick: () -> Unit) =
    StepsButton("Details", modifier.semantics { if (open) collapse { onClick(); true } else expand { onClick(); true } }, onClick)

/** All steps of [reply] in one place, with what Nous sees now above them. */
@Composable
internal fun StepsPanel(graph: AppGraph, reply: ChatMessage, live: LiveView?, close: () -> Unit) = Column(Modifier.fillMaxSize().background(LocalNousTheme.current.bg)) {
    TopBar(if (reply.running) "What Nous is doing" else "What Nous did", action = { BarButton("Close", onClick = close) })
    key(reply.id, reply.steps == null) {   // the first step after none is read from its beginning, as when it opens
        val scroll = rememberScrollState()
        // New steps are followed only by a reader who is at the end of the list.
        LaunchedEffect(scroll) {
            var end = Int.MAX_VALUE   // what it says before it is measured
            snapshotFlow { scroll.maxValue to scroll.value }.collect { (max, at) ->
                if (max > end && at >= end) scroll.dispatchRawDelta((max - at).toFloat())
                end = max
            }
        }
        Page(gap = 12.dp, scroll = scroll) {
            if (live != null) {
                Text(live.now.title, Modifier.semantics { heading() }, style = NousType.section, color = LocalNousTheme.current.text)
                LiveLarge(graph, live)
            }
            StepsList(reply, graph)
        }
    }
}

/** Brings the step into view that was asked for. Then it is done, so that the same one can be asked for again. */
@Composable
private fun rememberAskedStep(reply: ChatMessage, graph: AppGraph): Pair<Int?, Modifier> {
    val view = remember { BringIntoViewRequester() }
    val height = remember { IntArray(1) }
    val below = with(LocalDensity.current) { 48.dp.toPx() }
    val asked = rememberShown(graph, reply.id) { graph.details?.takeIf { it.reply == reply.id }?.step }
    LaunchedEffect(asked) {
        if (asked == null) return@LaunchedEffect
        withFrameNanos { }   // its place is known after the first drawing
        view.bringIntoView(Rect(0f, 0f, 1f, height[0] + below))   // not at the very edge, where the line for gestures lies
        graph.details?.let { if (it.reply == reply.id) graph.details = it.copy(step = null) }
    }
    return asked to Modifier.bringIntoViewRequester(view).onSizeChanged { height[0] = it.height }
}

/** The [StepsPanel] over the chat: the whole screen of a phone, at the right of a wider window. */
@Composable
internal fun StepsSheet(close: () -> Unit, content: @Composable () -> Unit) {
    val whole = LocalWindowInfo.current.containerDpSize.width < 720.dp
    val light = LocalNousTheme.current.light
    Dialog(close, DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        // Its window has bars of its own: the status bar lies on the navy one.
        (LocalView.current.parent as? DialogWindowProvider)?.window?.let { SideEffect { WindowCompat.getInsetsController(it, it.decorView).run { isAppearanceLightStatusBars = false; isAppearanceLightNavigationBars = light } } }
        val shut by rememberUpdatedState(close)
        Box(Modifier.fillMaxSize().pointerInput(Unit) { detectTapGestures { shut() } }) {
            Box(
                (if (whole) Modifier.fillMaxSize() else Modifier.fillMaxHeight().width(420.dp).align(Alignment.CenterEnd).consumeWindowInsets(WindowInsets.safeDrawing.only(WindowInsetsSides.Start)))
                    .pointerInput(Unit) { detectTapGestures { } },   // a tap in it is not one beside it
            ) { content() }
        }
    }
}

@Composable
private fun StepsList(reply: ChatMessage, graph: AppGraph) {
    val t = LocalNousTheme.current
    val steps = reply.steps ?: return Text(if (reply.running) "The next step appears here." else "Nous took no steps for this reply.", style = NousType.row, color = t.muted)
    val since = if (reply.running) rememberSince(steps) else null
    fun spent(step: Step) = step.seconds + if (step.running && since != null) since() else 0.0
    val longest = { maxOf(if (reply.running) 0.0 else steps.rest, steps.items.maxOf(::spent)) }
    val (asked, view) = rememberAskedStep(reply, graph)
    steps.items.forEachIndexed { i, step -> Column(if (i == asked) view else Modifier) {
        when {
            step.running -> Timed(step.words, NousType.rowValue, t.text, t.accent, longest, step.detail?.takeIf { it.isNotBlank() }) { spent(step) }
            step.state == "failed" -> Timed(step.words, NousType.row, t.crit, t.crit, longest) { step.seconds }
            else -> Timed(step.words, NousType.row, t.muted, t.mark, longest) { step.seconds }
        }
        if (!step.running) SeenButton(step, graph, Modifier.offset(x = (-12).dp))
    } }
    if (!reply.running) Timed("Thinking and writing", NousType.row, t.muted, t.field, longest) { steps.rest }
}

/** The way to the pictures of a step that is over. */
@Composable
private fun SeenButton(step: Step, graph: AppGraph, modifier: Modifier) {
    val sights = remember(step) { listOf(step).sights() }
    if (sights.isNotEmpty()) StepsButton("Show ${sights.size} ${if (sights.size == 1) "picture" else "pictures"}", modifier) { graph.seeing = Seeing(0, sights) }
}

/** Words and their time, with a bar for its share of the [longest] one. Only the time and the bar read the clock, so nothing else is drawn again as it goes on. */
@Composable
private fun Timed(words: String, style: TextStyle, ink: Color, bar: Color, longest: () -> Double, reason: String? = null, seconds: () -> Double) =
    Column(Modifier.semantics(mergeDescendants = true) {}, verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Text(words, Modifier.weight(1f), style = style, color = ink)
            Time(style, ink, seconds)
        }
        Canvas(Modifier.fillMaxWidth().height(6.dp).clip(CircleShape).background(LocalNousTheme.current.border)) {
            val all = longest()
            if (all > 0) drawRoundRect(bar, size = size.copy(width = size.width * (seconds() / all).toFloat()), cornerRadius = CornerRadius(size.height / 2))
        }
        if (reason != null) Text(reason, style = NousType.small, color = LocalNousTheme.current.muted)
    }

@Composable
private fun Time(style: TextStyle, ink: Color, seconds: () -> Double) {
    val words by remember(seconds) { derivedStateOf { Steps.time(seconds()) } }
    Text(words, style = style, color = ink)
}

@Composable
private fun StepsButton(words: String, modifier: Modifier, onClick: () -> Unit) =
    NousButton(onClick, modifier, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) { Text(words) }

/** The seconds since [steps] came in. */
@Composable
private fun rememberSince(steps: Steps): () -> Double = rememberSeconds(steps) { SystemClock.elapsedRealtime() - steps.at }

/** Counted while the app is in front. */
@Composable
private fun rememberSeconds(of: Any, passed: () -> Long): () -> Double {
    val ms = remember(of) { mutableLongStateOf(passed().coerceAtLeast(0)) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(of, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { while (true) { ms.longValue = passed().coerceAtLeast(0); delay(1_000) } } }
    return remember(ms) { { ms.longValue / 1_000.0 } }
}
