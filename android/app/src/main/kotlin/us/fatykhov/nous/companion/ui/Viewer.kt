package us.fatykhov.nous.companion.ui

import android.graphics.drawable.Drawable
import androidx.compose.foundation.AndroidEmbeddedExternalSurface
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.Slider
import androidx.compose.material3.SliderDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.keepScreenOn
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import androidx.compose.ui.window.DialogWindowProvider
import androidx.compose.ui.zIndex
import androidx.core.view.WindowCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.Sight
import us.fatykhov.nous.companion.core.sights
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.UrlOpener
import okhttp3.HttpUrl
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.FileTrouble
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Seeing
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import kotlin.math.max
import kotlin.math.min

/** One picture or video on the whole screen, on a dark ground by day too: its name and what can be done with it around it. Back closes it. */
@Composable
internal fun Viewer(graph: AppGraph, shown: Viewing) = OnDark(graph, shown.file.name, { graph.view(null) }, shown.file, { SaveMessage(graph) }) {
    if (shown.player == null) LargePicture(graph, shown.file.source, shown.description) else Video(graph, shown, shown.player)
}

/** What Nous saw, picture by picture. The newest one gives way to the next as it comes. */
@Composable
internal fun SeenViewer(graph: AppGraph, seeing: Seeing) {
    val all = seeing.kept ?: rememberShown(graph, seeing) { graph.chat.messages.find { it.id == seeing.reply }?.steps?.items.orEmpty().sights() }
    if (all.isEmpty()) { LaunchedEffect(seeing) { graph.seeing = null }; return }
    val at = (seeing.at ?: all.lastIndex).coerceAtMost(all.lastIndex)
    val turn = { to: Int -> seeing.at = to.takeIf { seeing.kept != null || it < all.lastIndex } }
    val wanted by rememberUpdatedState(all[at])
    var loading by remember(seeing) { mutableStateOf(all[at]) }
    /** What stands there, which the words are about. */
    var there by remember(seeing) { mutableStateOf(all[at]) }
    var ended by remember(seeing) { mutableStateOf<Sight?>(null) }
    // One that was asked for comes at once. Those that follow the newest wait for the one on its way: on a slow line none would ever be there.
    LaunchedEffect(seeing) { snapshotFlow { if (seeing.at != null || ended == loading) wanted else loading }.collect { loading = it } }
    val number = all.indexOf(there) + 1
    OnDark(graph, "Picture $number of ${all.size}", { graph.seeing = null }, over = { SaveMessage(graph) }) {
        val sight = loading
        LargePicture(graph, remember(sight) { FileSource.of(sight) }, "${there.of}, picture $number", gone = "These pictures were kept for 7 days.") { ended = sight; there = sight }
        Row(Modifier.atLowerEdge().fillMaxWidth().padding(horizontal = 4.dp), horizontalArrangement = Arrangement.SpaceBetween) {
            TextButton("Previous", enabled = at > 0) { turn(at - 1) }
            TextButton("Next", enabled = at < all.lastIndex) { turn(at + 1) }
        }
    }
}

/** For pictures and videos: dark by day too. */
@Composable
internal fun OnDark(graph: AppGraph, title: String, close: () -> Unit, file: Saveable? = null, over: @Composable () -> Unit = {}, content: @Composable ColumnScope.() -> Unit) =
    WholeScreen(Themes.night, close, over) { FileFrame(graph, title, "Close", close, file, content) }

/** A window of its own over everything, so that what is below stays as it is. */
@Composable
internal fun WholeScreen(theme: NousTheme, close: () -> Unit, over: @Composable () -> Unit, content: @Composable () -> Unit) {
    Dialog(close, DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        // It has bars of its own, whose signs would be dark by day.
        (LocalView.current.parent as? DialogWindowProvider)?.window?.let { SideEffect { WindowCompat.getInsetsController(it, it.decorView).run { isAppearanceLightStatusBars = theme.light; isAppearanceLightNavigationBars = theme.light } } }
        CompositionLocalProvider(LocalLowerEdge provides remember { LowerEdge() }) { NousThemed(theme) { content(); over() } }
    }
}

/** What stands around a file that is looked at: its name, the way out ([word]) and what can be done with it, beside the name where there is room, else below. */
@Composable
internal fun FileFrame(graph: AppGraph, title: String, word: String, close: () -> Unit, file: Saveable?, content: @Composable ColumnScope.() -> Unit) {
    val t = LocalNousTheme.current
    BoxWithConstraints(Modifier.fillMaxSize().background(t.bg).windowInsetsPadding(WindowInsets.safeDrawing)) {
        val beside = maxWidth >= 240.dp + 380.dp * LocalDensity.current.fontScale
        Column(Modifier.fillMaxSize()) {
            Row(Modifier.fillMaxWidth().padding(start = Dimens.edge, end = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                Text(title, Modifier.weight(1f).semantics { heading() }, style = NousType.rowValue, color = t.text, maxLines = 1, overflow = TextOverflow.MiddleEllipsis)
                if (file != null && beside) FileActions(file, graph)
                TextButton(word, close)
            }
            content()
            if (file != null && !beside) FlowRow(Modifier.atLowerEdge().fillMaxWidth().padding(horizontal = 4.dp), Arrangement.SpaceBetween) { FileActions(file, graph) }
        }
    }
}

@Composable
private fun FileActions(file: Saveable, graph: AppGraph) {
    TextButton("Open with") { graph.downloads.openWith(file) }
    TextButton("Save to device") { graph.downloads.ask(file) }
    TextButton("Share") { graph.downloads.share(file) }
}

@Composable
private fun ColumnScope.LargePicture(graph: AppGraph, source: FileSource, description: String, gone: String = "No longer kept", ended: () -> Unit = {}) = BoxWithConstraints(Modifier.weight(1f).fillMaxWidth().clipToBounds(), contentAlignment = Alignment.Center) {
    val w = constraints.maxWidth; val h = constraints.maxHeight
    // Sharp when it is looked at closely, and as large as two screens at most. The same for both ways to hold the device.
    val look = rememberLook(graph, source, remember(w * h) { Room(MOST_PIXELS, MOST_PIXELS, most = 2L * w * h) })
    if (look.picture != null || look.trouble != null) LaunchedEffect(look) { ended() }
    // The one before stays until this one is there.
    val before = remember { arrayOfNulls<Drawable>(1) }
    val picture = look.picture ?: before[0].takeIf { look.trouble == null }
    SideEffect { before[0] = picture }
    if (picture == null) { Words(graph, source, look.trouble, "This picture could not be loaded.", gone, look::again); return@BoxWithConstraints }
    val scale = min(w / picture.intrinsicWidth.toFloat(), h / picture.intrinsicHeight.toFloat()).coerceAtMost(3f)
    val size = Size(picture.intrinsicWidth * scale, picture.intrinsicHeight * scale); val window = Size(w.toFloat(), h.toFloat())
    var zoom by remember(w, h) { mutableStateOf(Zoom()) }
    Box(
        Modifier.fillMaxSize()
            .pointerInput(size, window) { detectTapGestures(onDoubleTap = { at -> zoom = if (zoom.scale > 1f) Zoom() else zoom.moved(at, Offset.Zero, 2.5f, size, window) }) }
            .pointerInput(size, window) { detectTransformGestures { at, pan, by, _ -> zoom = zoom.moved(at, pan, by, size, window) } },
        contentAlignment = Alignment.Center,
    ) {
        PictureView(picture, description, Modifier.fillMaxSize().graphicsLayer { scaleX = zoom.scale; scaleY = zoom.scale; translationX = zoom.x; translationY = zoom.y })
    }
}

private const val MOST_PIXELS = 8_190

/** How a large picture is held. [x] and [y] move its middle away from the middle of the window. */
internal data class Zoom(val scale: Float = 1f, val x: Float = 0f, val y: Float = 0f) {
    /** The point under the fingers stays under them, and no edge comes further in than the window's own. */
    fun moved(at: Offset, pan: Offset, by: Float, picture: Size, window: Size): Zoom {
        val next = (scale * by).coerceIn(1f, 8f); val real = next / scale
        val fromX = at.x - window.width / 2; val fromY = at.y - window.height / 2
        val farX = max(0f, (picture.width * next - window.width) / 2); val farY = max(0f, (picture.height * next - window.height) / 2)
        return Zoom(next, (fromX - (fromX - x) * real + pan.x).coerceIn(-farX, farX), (fromY - (fromY - y) * real + pan.y).coerceIn(-farY, farY))
    }
}

@Composable
private fun ColumnScope.Video(graph: AppGraph, shown: Viewing, player: VideoPlayer) {
    val t = LocalNousTheme.current
    val life = LocalLifecycleOwner.current
    var trouble by remember(player) { mutableStateOf<Trouble?>(null) }
    var tries by remember(player) { mutableIntStateOf(0) }
    LaunchedEffect(player, tries, life) {
        // In the background the player is given back. It comes back paused, at the same place.
        life.repeatOnLifecycle(Lifecycle.State.STARTED) {
            if (trouble == null) try {
                graph.copies.use(shown.file.source) { copy -> try { player.open(copy); awaitCancellation() } finally { player.close() } }
            } catch (e: FileTrouble) { trouble = e.trouble }
        }
    }
    if (player.playing) LaunchedEffect(player) { while (true) { player.tell(); delay(200) } }
    Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
        val coming = graph.copies.coming[shown.file.source.key]
        val still = shown.still?.takeIf { trouble == null && player.state != VideoPlayer.State.BROKEN }?.let { rememberLook(graph, it, stillRoom()).picture }
        val ratio = if (player.width > 0 && player.height > 0) player.width / player.height.toFloat() else still?.let { it.intrinsicWidth / it.intrinsicHeight.toFloat() } ?: (16 / 9f)
        // The video covers it.
        if (still != null) PictureView(still, null, Modifier.aspectRatio(ratio))
        when {
            trouble != null -> Words(graph, shown.file.source, trouble, "This video could not be loaded.") { trouble = null; tries++ }
            player.state == VideoPlayer.State.BROKEN -> Column(horizontalAlignment = Alignment.CenterHorizontally) {
                Text("This device cannot play this video.", style = NousType.body, color = t.text)
                shown.file.source.url?.let { OpenHost(graph, it) }
            }
            player.state == VideoPlayer.State.WAITING -> Text(
                if (coming == null || coming == 0L) "Loading" else "${ChatFile.size(coming)} loaded",
                Modifier.zIndex(1f).background(t.bg.copy(alpha = 0.8f), CircleShape).padding(horizontal = 16.dp, vertical = 8.dp), style = NousType.body, color = t.text,
            )
        }
        // Always there, so that the first picture has a place to go.
        if (trouble == null && player.state != VideoPlayer.State.BROKEN) AndroidEmbeddedExternalSurface(
            Modifier.aspectRatio(ratio).semantics { contentDescription = "Video: ${shown.description}" }.then(if (player.playing) Modifier.keepScreenOn() else Modifier), isOpaque = false,
        ) { onSurface { surface, _, _ -> player.show(surface); surface.onDestroyed { player.show(null) } } }
    }
    if (player.state == VideoPlayer.State.READY) Column(Modifier.atLowerEdge().fillMaxWidth().padding(horizontal = Dimens.edge)) {
        PositionLine(player, "Position")
        Row(Modifier.fillMaxWidth().padding(bottom = 8.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.SpaceBetween) {
            Text("${clock(player.position)} of ${clock(player.length)}", style = NousType.small, color = t.muted)
            NousButton({ if (player.playing) player.pause() else player.play() }, kind = ButtonKind.Primary) { Text(if (player.playing) "Pause" else "Play") }
        }
    }
}

/** Where it is in the video or the sound, to jump in. */
@Composable
internal fun PositionLine(player: VideoPlayer, spoken: String) {
    val t = LocalNousTheme.current
    Slider(
        player.position.toFloat(), { player.seek(it.toInt()) }, Modifier.semantics { contentDescription = spoken; stateDescription = clock(player.position) },
        valueRange = 0f..player.length.coerceAtLeast(1).toFloat(), colors = SliderDefaults.colors(thumbColor = t.accent, activeTrackColor = t.accent, inactiveTrackColor = t.border),
    )
}

/** "1:05". */
internal fun clock(ms: Int): String = clock(ms.toLong())

internal fun clock(ms: Long): String = (ms / 1_000).let { "${it / 60}:${(it % 60).toString().padStart(2, '0')}" }

@Composable
internal fun Words(graph: AppGraph, source: FileSource, trouble: Trouble?, lost: String, gone: String = "No longer kept", again: () -> Unit) {
    val t = LocalNousTheme.current
    val outside = source.url?.takeIf { trouble == Trouble.NOT_HERE || trouble == Trouble.LOST }
    Column(Modifier.padding(Dimens.edge), horizontalAlignment = Alignment.CenterHorizontally) {
        Text(when (trouble) { null -> "Loading"; Trouble.GONE -> gone; Trouble.NO_ROOM -> NO_ROOM; Trouble.NOT_HERE -> if (outside != null) "Cannot be shown here." else lost; else -> lost }, style = NousType.body, color = if (trouble == null) t.muted else t.text, textAlign = TextAlign.Center)
        if (trouble != null && trouble != Trouble.GONE && (trouble != Trouble.NOT_HERE || outside == null)) TextButton("Try again", again)
        if (outside != null) OpenHost(graph, outside)
    }
}

@Composable
private fun OpenHost(graph: AppGraph, url: HttpUrl) = TextButton("Open ${url.host}") { UrlOpener.open(graph.appContext, url.toString()) }
