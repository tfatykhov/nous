package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Step
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.core.sights
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Seeing

/** What Nous is doing: the sign, and beside it [words] with the time since the question ([asked]) until there are [steps]. */
@Composable
internal fun Working(words: String, asked: Long?, steps: Steps?, writing: Boolean, canStop: Boolean, sign: SignPlace? = null, live: LiveInChat? = null, graph: AppGraph? = null) {
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        val since = steps?.let { rememberSince(it) }
        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(BESIDE)) {
            WorkSign(pictureOf(steps?.items?.last()?.takeIf { it.running }?.kind, writing), sign)
            if (since != null) Line("Nous is working", NousType.rowValue, LocalNousTheme.current.text, LocalNousTheme.current.muted) { steps.seconds + since() }
            else Column(Modifier.semantics(mergeDescendants = true) {}, verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Text(words, style = NousType.body, color = LocalNousTheme.current.text)
                if (asked != null) SinceAsked(asked)
            }
        }
        if (since != null) StepsNow(steps, since, canStop, live, graph)
    }
}

/** From the sign, and from the marks under it, to the words. */
private val BESIDE = 12.dp

/** The running step, with the last three before it. The words say everything; the marks beside them are only marks. */
@Composable
private fun StepsNow(steps: Steps, since: () -> Double, canStop: Boolean, live: LiveInChat?, graph: AppGraph?) {
    val t = LocalNousTheme.current
    var all by rememberSaveable { mutableStateOf(false) }
    val now = steps.items.last().takeIf { it.running }
    val done = if (now == null) steps.items else steps.items.dropLast(1)
    val earlier = (done.size - 3).coerceAtLeast(0)
    val viewed = if (live != null) steps.items.lastOrNull { it.sees != null } else null
    @Composable fun Under(step: Step) {
        if (graph == null) return
        if (step !== viewed) { if (step !== now) SeenButton(step, graph, Modifier.padding(start = 40.dp + BESIDE - 12.dp)) }
        else if (!live!!.beside) LiveUnderStep(graph, live.view, Modifier.padding(start = 40.dp + BESIDE))
    }
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (earlier > 0) StepsButton("${if (all) "Hide" else "Show"} $earlier earlier ${if (earlier == 1) "step" else "steps"}", Modifier.padding(start = 40.dp + BESIDE - 12.dp)) { all = !all }
        for (step in if (all) done else done.drop(earlier)) {
            Row(horizontalArrangement = Arrangement.spacedBy(BESIDE)) {
                val ink = if (step.state == "failed") t.crit else t.muted
                Mark(ink)
                Line(step.words, NousType.row, ink, t.muted) { step.seconds }
            }
            Under(step)
        }
        if (now != null) Row(Modifier.semantics(mergeDescendants = true) {}, horizontalArrangement = Arrangement.spacedBy(BESIDE)) {
            Mark(t.accent)
            Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Line(now.words, NousType.rowValue, t.text, t.text, oneStop = false) { now.seconds + since() }
                now.detail?.takeIf { it.isNotBlank() }?.let { Text(it, style = NousType.small, color = t.muted) }
                val slow by remember(now, since) { derivedStateOf { now.seconds + since() >= 60 } }
                if (slow) Text("This step is taking long." + if (canStop) " You can wait or press Stop." else "", style = NousType.small, color = t.text)
            }
        }
        if (now != null) Under(now)
    }
}

/** One line for a reply that has ended, which opens to all its steps with a bar for the time of each. "Copy" stands in it for [copy]. */
@Composable
internal fun StepsDone(steps: Steps, sign: SignPlace? = null, graph: AppGraph? = null, copy: String? = null) {
    val t = LocalNousTheme.current
    var open by rememberSaveable { mutableStateOf(false) }
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
            // As high as the buttons also without them beside it: the sign keeps its place when those go below.
            Row(Modifier.heightIn(min = Dimens.touch), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                StillSign(sign)
                Text(steps.summary, style = NousType.small, color = t.muted)
            }
            // Its words end where the line ends, or begin under those of the summary.
            Row(Modifier.padding(start = 8.dp).offset(x = 12.dp)) {
                if (copy != null) CopyReply(copy)
                StepsButton(if (open) "Hide steps" else "Show steps", Modifier) { open = !open }
            }
        }
        if (open) {
            val longest = maxOf(steps.rest, steps.items.maxOf { it.seconds })
            for (step in steps.items) {
                if (step.state == "failed") Timed(step.words, t.crit, step.seconds, longest, t.crit) else Timed(step.words, t.muted, step.seconds, longest, t.mark)
                if (graph != null) SeenButton(step, graph, Modifier.offset(x = (-12).dp))
            }
            Timed("Thinking and writing", t.muted, steps.rest, longest, t.field)
        }
    }
}

/** The way to the pictures of a step that is over. */
@Composable
private fun SeenButton(step: Step, graph: AppGraph, modifier: Modifier) {
    val sights = remember(step) { listOf(step).sights() }
    if (sights.isNotEmpty()) StepsButton("Show ${sights.size} ${if (sights.size == 1) "picture" else "pictures"}", modifier) { graph.seeing = Seeing(0, sights) }
}

@Composable
private fun Timed(words: String, ink: Color, seconds: Double, longest: Double, bar: Color) = Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
    Line(words, NousType.small, ink, LocalNousTheme.current.muted) { seconds }
    Box(Modifier.fillMaxWidth().height(6.dp).background(LocalNousTheme.current.border, CircleShape)) {
        val part = if (longest > 0) (seconds / longest).toFloat() else 0f
        if (part > 0f) Box(Modifier.fillMaxWidth(part).height(6.dp).background(bar, CircleShape))
    }
}

/** Words at the left and their time at the right, or below when both do not fit. Only the time reads the clock, so nothing else is drawn again as it goes on. */
@Composable
private fun Line(words: String, style: TextStyle, ink: Color, timeInk: Color, oneStop: Boolean = true, seconds: () -> Double) = FlowRow(
    (if (oneStop) Modifier.semantics(mergeDescendants = true) {} else Modifier).fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween,
) {
    Text(words, Modifier.padding(end = 12.dp), style = style, color = ink)
    Time(style, timeInk, seconds)
}

@Composable
private fun Time(style: TextStyle, ink: Color, seconds: () -> Double) {
    val words by remember(seconds) { derivedStateOf { Steps.time(seconds()) } }
    Text(words, style = style, color = ink)
}

@Composable
private fun StepsButton(words: String, modifier: Modifier, onClick: () -> Unit) {
    val list = LocalCardList.current
    NousButton({ list?.opens?.invoke(); onClick() }, modifier, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) { Text(words) }
}

/** Under the middle of the sign, in the middle of the first line of the words beside it. */
@Composable
private fun Mark(ink: Color) {
    val line = with(LocalDensity.current) { NousType.row.lineHeight.toDp() }
    Box(Modifier.size(width = 40.dp, height = line), Alignment.Center) { Canvas(Modifier.size(7.dp)) { drawCircle(ink) } }
}

/** The seconds since [steps] came in, counted while the app is in front. */
@Composable
private fun rememberSince(steps: Steps): () -> Double {
    fun passed() = (SystemClock.elapsedRealtime() - steps.at).coerceAtLeast(0)
    val ms = remember(steps) { mutableLongStateOf(passed()) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(steps, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { while (true) { ms.longValue = passed(); delay(1_000) } } }
    return remember(ms) { { ms.longValue / 1_000.0 } }
}
