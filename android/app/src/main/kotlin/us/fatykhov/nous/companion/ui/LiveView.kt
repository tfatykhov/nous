package us.fatykhov.nous.companion.ui

import android.graphics.drawable.Drawable
import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.ExitTransition
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.Stable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.min
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Live
import us.fatykhov.nous.companion.core.Sight
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Details
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.FileTrouble
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Seeing
import us.fatykhov.nous.companion.data.Trouble

/** What Nous sees now, wherever it stands. [last] is the picture that has loaded: it goes along from one place to the other. */
@Stable
internal class LiveView(val now: Live, private val seen: Seen, private val hidden: (Long) -> Unit, private val moved: (Long) -> Unit, val mayStandBeside: Boolean) {
    var last by seen::picture
    /** Gone for this reply. */
    fun hide() = hidden(now.reply)
    /** The column is wanted for something else: for this reply it stands in the chat. */
    fun toChat() = moved(now.reply)
}

internal class Seen { var picture by mutableStateOf<Pair<Sight, Drawable>?>(null) }

/** What the chat knows of it: under the line of its reply it is drawn only while it stands neither [beside] the chat nor in the panel of the steps. */
internal data class LiveInChat(val view: LiveView, val beside: Boolean)

internal val LocalLive = compositionLocalOf<LiveInChat?> { null }

/** There while Nous uses its browser or a computer, and for 3 seconds after. What was hidden still stands in the panel of the steps. */
@Composable
internal fun rememberLive(graph: AppGraph): LiveView? {
    val using = rememberShown(graph) { graph.chat.run { if (state.open) usingAScreen()?.id else null } ?: 0L }
    var watched by remember { mutableLongStateOf(0L) }
    var hidden by rememberSaveable { mutableLongStateOf(0L) }
    var moved by rememberSaveable { mutableLongStateOf(0L) }
    LaunchedEffect(using) { if (using == 0L) delay(3_000); watched = using }
    val now = rememberShown(graph, watched) { graph.chat.messages.find { it.id == watched }?.let(Live::of) }?.takeIf { it.reply != hidden || it.reply == graph.details?.reply } ?: return null
    val seen = remember(now.reply, now.computer) { Seen() }
    return remember(now, seen, moved, hidden) { LiveView(now, seen, { hidden = it }, { moved = it }, mayStandBeside = now.reply != moved && now.reply != hidden) }
}

/** The picture in the shape of what it shows. Its place is there before the first one, and one stays until the next has loaded. */
@Composable
internal fun LivePicture(graph: AppGraph, live: LiveView, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    val view by rememberUpdatedState(live)
    val life = LocalLifecycleOwner.current
    // One at a time: on a slow line those in between are left out.
    LaunchedEffect(graph, life) {
        life.repeatOnLifecycle(Lifecycle.State.STARTED) {
            snapshotFlow { view.now.sights.lastOrNull() }.collect { sight ->
                val into = view
                while (sight != null && sight != into.last?.first) try { into.last = sight to graph.pictures.read(graph.copies, FileSource.of(sight), ROOM, keep = false) } catch (e: FileTrouble) {
                    if (e.trouble != Trouble.LOST) break
                    delay(3_000)
                    if (view.now.sights.lastOrNull() != sight) break   // the next one is there
                }
            }
        }
    }
    val shape = RoundedCornerShape(Dimens.tile)
    val frame = modifier.aspectRatio(live.now.ratio).clip(shape).background(t.surfaceHover).border(1.dp, t.border, shape)
    if (live.last == null) Box(frame, Alignment.Center) { Text("${if (live.now.computer) "The screen" else "The page"} will appear here.", style = NousType.small, color = t.muted) }
    else AnimatedContent(
        live.last,
        frame.clickable(onClickLabel = "Open the picture", role = Role.Image) { graph.seeing = Seeing(live.now.reply) }
            .semantics { contentDescription = "${live.now.title}, picture ${live.now.sights.indexOf(live.last?.first) + 1}" },
        transitionSpec = { fadeIn(tween(200)) togetherWith ExitTransition.KeepUntilTransitionsFinished }, label = "live",
    ) { shown ->
        // A screen has things at every edge, and its shape can change.
        if (shown != null) PictureView(shown.second, null, Modifier.fillMaxSize(), if (shown.first.computer) ContentScale.Fit else ContentScale.Crop)
    }
}

private val ROOM = Room(1_600, 1_600)

/** Under the line of its reply. */
@Composable
internal fun LiveUnderLine(graph: AppGraph, live: LiveView) = Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
    LivePicture(graph, live, Modifier.width(280.dp))
    Text("What Nous sees now", style = NousType.small, color = LocalNousTheme.current.muted)
}

/** As wide as its place, and never so high that nothing else is seen. */
@Composable
internal fun LiveLarge(graph: AppGraph, live: LiveView) {
    val high = LocalWindowInfo.current.containerDpSize.height * 0.7f
    BoxWithConstraints(Modifier.fillMaxWidth()) { LivePicture(graph, live, Modifier.width(min(maxWidth, high * live.now.ratio))) }
}

/** Beside the chat, with the reason of the step below it. */
@Composable
internal fun LiveScreen(graph: AppGraph, live: LiveView, hide: () -> Unit) = Column(Modifier.fillMaxSize()) {
    TopBar(live.now.title, onBack = hide)
    Page(gap = 12.dp) {
        LiveLarge(graph, live)
        live.now.reason?.let { Text(it, style = NousType.body, color = LocalNousTheme.current.text) }
        // A reply from before New chat has no line in the chat, and so no panel.
        if (rememberShown(graph, live.now.reply) { graph.chat.shown.any { it.id == live.now.reply } }) DetailsButton(open = false, Modifier.offset(x = (-12).dp)) { graph.details = Details(live.now.reply) }
    }
}
