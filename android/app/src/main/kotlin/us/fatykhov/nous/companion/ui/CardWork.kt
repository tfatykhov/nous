package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.layout
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.catalog.rememberNow

/** The time by which a card's work is shown: every second while that changes something. */
@Composable
internal fun rememberWorkTime(graph: AppGraph, id: String): Long = rememberNow(fast = graph.store.counts(id, System.currentTimeMillis()))

/**
 * The bar at the end of a card: what Nous is doing with it, for how long, and how it ended. Nothing while there is nothing to say.
 * It does not speak by itself: [SpokenWork] or the bar of the screen does.
 */
@Composable
internal fun CardBar(graph: AppGraph, id: String, modifier: Modifier = Modifier) {
    val now = rememberWorkTime(graph, id)
    val work = graph.store.work(id, now) ?: return
    val t = LocalNousTheme.current
    val since = work.since
    val shape = RoundedCornerShape(Dimens.tile)
    BoxWithConstraints(
        modifier.fillMaxWidth().testTag("bar").clip(shape).background(if (since != null) t.bar else t.surface).border(1.dp, if (since != null && t.light) t.bar else t.ctl, shape)
            .pointerInput(Unit) { detectTapGestures {} },   // it can lie over a button of the card
    ) {
        val narrow = maxWidth < 288.dp * LocalDensity.current.fontScale
        Row(Modifier.fillMaxWidth().padding(12.dp), Arrangement.spacedBy(12.dp), Alignment.CenterVertically) {
            if (since != null) WorkSign(pictureOf(work.kind), size = 44.dp, plate = t.barSign) else StillSign(size = 44.dp)
            @Composable fun End() {
                if (since != null) Text(ActivityRules.formatElapsed(now - since), style = NousType.small, color = t.barInk, modifier = Modifier.clearAndSetSemantics {})
                else if (work.failed) NousButton({ graph.store.dismissProblem(id) }, Modifier.semantics { contentDescription = "Close, ${work.title}" }, contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp)) { Text("Close") }
            }
            Column(Modifier.weight(1f)) {
                Column(Modifier.semantics(mergeDescendants = true) {}) {
                    val most = if (since != null) 2 else Int.MAX_VALUE   // why something failed is never cut off
                    Text(work.title, style = NousType.rowValue, color = if (since != null) t.barInk else t.text, maxLines = most, overflow = TextOverflow.Ellipsis)
                    if (work.line.isNotBlank()) Text(work.line, style = NousType.small, color = if (since != null) t.barSoft else t.text, maxLines = most, overflow = TextOverflow.Ellipsis)
                }
                if (narrow) Box(Modifier.padding(top = if (work.failed) 8.dp else 0.dp)) { End() }
            }
            if (!narrow) End()
        }
        if (since != null) WorkLine(Modifier.align(Alignment.BottomCenter))
    }
}

/**
 * For the last part of a card that ends the page [scroll]: it stays at the lower edge of the screen while the card goes on below it, and at the
 * end it stands in its own place, below everything else. Over the keyboard, or where it would take a third of the height, it only has that place.
 */
@Composable
internal fun Modifier.staysInView(scroll: ScrollState): Modifier {
    val keyboard = WindowInsets.ime
    return layout { part, constraints ->
        val p = part.measure(constraints)
        layout(p.width, p.height) {
            val floats = keyboard.getBottom(this@layout) == 0 && p.height * 3 < scroll.viewportSize
            // The page's end is 32 dp below the card's last part. 12 are enough while it floats.
            p.place(0, if (floats) (scroll.value - scroll.maxValue + 20.dp.roundToPx()).coerceAtMost(0) else 0)
        }
    }
}

/** Says [news], else the start and the end of the work on [cards] that have no screen of their own. */
@Composable
internal fun SpokenWork(graph: AppGraph, cards: List<String>, news: String = "") {
    val now = rememberNow(fast = System.currentTimeMillis().let { at -> cards.any { graph.store.counts(it, at) } })
    Spoken(news.ifEmpty { cards.firstNotNullOfOrNull { graph.store.work(it, now)?.spoken?.ifEmpty { null } }.orEmpty() })
}

/** Where a card shows only its name, or its beginning: the small sign while Nous works on it, else [atRest]. */
@Composable
internal fun WorkingOr(graph: AppGraph, id: String, atRest: @Composable () -> Unit) {
    val work = graph.store.work(id, rememberWorkTime(graph, id))
    if (work?.since == null) atRest()
    else Row(Modifier.testTag("working"), Arrangement.spacedBy(6.dp), Alignment.CenterVertically) {
        WorkSign(pictureOf(work.kind), size = 22.dp)
        Text("Nous is working", style = NousType.small, color = LocalNousTheme.current.text)
    }
}
