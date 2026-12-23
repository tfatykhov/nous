package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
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
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Steps

/** What Nous is doing now, with the last three steps before it. The words say everything; the marks beside them are only marks. */
@Composable
internal fun StepsNow(steps: Steps, canStop: Boolean) {
    val t = LocalNousTheme.current
    var all by rememberSaveable { mutableStateOf(false) }
    val since = rememberSince(steps)
    val now = steps.items.last().takeIf { it.running }
    val done = if (now == null) steps.items else steps.items.dropLast(1)
    val earlier = (done.size - 3).coerceAtLeast(0)
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Line("Nous is working", NousType.rowValue, t.text, t.muted) { steps.seconds + since() }
        if (earlier > 0) StepsButton("${if (all) "Hide" else "Show"} $earlier earlier ${if (earlier == 1) "step" else "steps"}", Modifier.offset(x = (-12).dp)) { all = !all }
        for (step in if (all) done else done.drop(earlier)) Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            val ink = if (step.state == "failed") t.crit else t.muted
            Mark { Canvas(Modifier.size(7.dp)) { drawCircle(ink) } }
            Line(step.words, NousType.row, ink, t.muted) { step.seconds }
        }
        if (now != null) Row(Modifier.semantics(mergeDescendants = true) {}, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Mark { Ring() }
            Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Line(now.words, NousType.rowValue, t.text, t.text, oneStop = false) { now.seconds + since() }
                now.detail?.takeIf { it.isNotBlank() }?.let { Text(it, style = NousType.small, color = t.muted) }
                val slow by remember(now, since) { derivedStateOf { now.seconds + since() >= 60 } }
                if (slow) Text("This step is taking long." + if (canStop) " You can wait or press Stop." else "", style = NousType.small, color = t.text)
            }
        }
    }
}

/** One line for a reply that has ended, which opens to all its steps with a bar for the time of each. */
@Composable
internal fun StepsDone(steps: Steps) {
    val t = LocalNousTheme.current
    var open by rememberSaveable { mutableStateOf(false) }
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
            Text(steps.summary, style = NousType.small, color = t.muted)
            StepsButton(if (open) "Hide steps" else "Show steps", Modifier.offset(x = 12.dp)) { open = !open }
        }
        if (open) {
            val longest = maxOf(steps.rest, steps.items.maxOf { it.seconds })
            for (step in steps.items) if (step.state == "failed") Timed(step.words, t.crit, step.seconds, longest, t.crit) else Timed(step.words, t.muted, step.seconds, longest, t.mark)
            Timed("Thinking and writing", t.muted, steps.rest, longest, t.field)
        }
    }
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
private fun StepsButton(words: String, modifier: Modifier, onClick: () -> Unit) =
    NousButton(onClick, modifier, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) { Text(words) }

/** In the middle of the first line of the words beside it. */
@Composable
private fun Mark(mark: @Composable () -> Unit) {
    val line = with(LocalDensity.current) { NousType.row.lineHeight.toDp() }
    Box(Modifier.size(width = 16.dp, height = line), Alignment.Center) { mark() }
}

/** The only thing in the chat that moves. It stands still when the phone is set to show no animations. */
@Composable
private fun Ring() {
    val t = LocalNousTheme.current
    val turn = rememberInfiniteTransition().animateFloat(0f, 360f, infiniteRepeatable(tween(1_100, easing = LinearEasing)))
    Canvas(Modifier.size(14.dp)) {
        val line = Stroke(2.dp.toPx()); val edge = line.width / 2
        drawCircle(t.border, size.minDimension / 2 - edge, style = line)
        drawArc(t.accent, turn.value, 270f, useCenter = false, Offset(edge, edge), Size(size.width - line.width, size.height - line.width), style = line)
    }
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
