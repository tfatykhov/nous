package us.fatykhov.nous.companion.ui

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.CubicBezierEasing
import androidx.compose.animation.core.tween
import androidx.compose.animation.core.withInfiniteAnimationFrameMillis
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Modifier
import androidx.compose.ui.MotionDurationScale
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Matrix
import androidx.compose.ui.graphics.Paint
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.scale
import androidx.compose.ui.graphics.drawscope.translate
import androidx.compose.ui.graphics.drawscope.withTransform
import androidx.compose.ui.graphics.vector.PathParser
import androidx.compose.ui.layout.onVisibilityChanged
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlin.math.PI
import kotlin.math.tan

/** What the sign beside "Nous is working" shows. Shapes and times are those of dashboard-app/src/companion/WorkSign.svelte: change both. */
internal enum class Picture { NOUS, SEARCH, READ, RUN, WRITE, CHART }

/** The picture for the running step. A kind without one of its own, also one that this app does not know, is the N. */
internal fun pictureOf(kind: String?, writing: Boolean = false): Picture = if (writing) Picture.WRITE else when (kind) {
    "search", "memory" -> Picture.SEARCH
    "page", "browser", "file" -> Picture.READ
    "command" -> Picture.RUN
    "card" -> Picture.WRITE
    "chart" -> Picture.CHART
    else -> Picture.NOUS
}

/** A picture stands at least this long, so that a short step does not flicker. */
private const val HOLD_MS = 600L

/**
 * The only thing that moves while Nous works, with the line below it in the bar of a card. It rests while it is out of view or the app is not in front, and every picture
 * stands still and complete when the device is set to show no animations. Only the drawing reads the clock.
 */
@Composable
internal fun WorkSign(picture: Picture, place: SignPlace? = null, size: Dp = 40.dp, plate: Color = LocalNousTheme.current.sign) {
    val wanted by rememberUpdatedState(picture)
    val film = remember { Film(picture) }
    LaunchedEffect(film) {
        place?.film = film
        while (true) {
            delay(HOLD_MS)
            snapshotFlow { wanted }.first { it != film.shown }
            film.fade.snapTo(0f)
            film.next(wanted)
            launch { film.fade.animateTo(1f, tween(200, easing = CubicBezierEasing(0.16f, 1f, 0.3f, 1f))) }
        }
    }
    Canvas(Modifier.size(size).plays(film)) {
        val fade = film.fade.value
        onPlate(plate) {
            film.leaving?.takeIf { fade < 1f }?.let { (old, stopped) -> layer(1 - fade) { draw(old, stopped, plate) } }
            if (fade < 1f) layer(fade) { draw(film.shown, film.seconds, plate) } else draw(film.shown, film.seconds, plate)
        }
    }
}

/** Runs [film] while this part is in view and the app is in front. */
@Composable
private fun Modifier.plays(film: Film): Modifier {
    var seen by remember { mutableStateOf(false) }
    val life = LocalLifecycleOwner.current
    if (seen) LaunchedEffect(film, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { film.run() } }
    return onVisibilityChanged(minFractionVisible = 0f, viewportBounds = LocalCardList.current?.view) { seen = it }
}

/** The line at the lower edge of a card's bar. It goes to and fro, because nobody knows how much is left, and stands in the middle when nothing moves. */
@Composable
internal fun WorkLine(modifier: Modifier = Modifier) {
    val track = LocalNousTheme.current.barSoft.copy(alpha = 0.2f)
    val film = remember { Film(Picture.NOUS) }
    Canvas(modifier.fillMaxWidth().height(3.dp).plays(film)) {
        drawRect(track)
        val long = size.width * 0.26f
        drawRoundRect(AMBER, Offset((size.width - long) * (film.seconds?.let { swing(it, 1.7f) } ?: 0.5f), 0f), Size(long, size.height), CornerRadius(size.height / 2))
    }
}

/** The end of one reply, where the moving sign gives way to the still one. */
internal class SignPlace { var film: Film? = null }

/** The sign of a reply that has ended: the N as in the app's icon. Where the moving sign stood a moment ago, that one turns into it, from the same left edge. */
@Composable
internal fun StillSign(place: SignPlace? = null, size: Dp = 24.dp) {
    val plate = LocalNousTheme.current.sign
    val before = remember { place?.film }
    val fade = remember { Animatable(if (before == null) 1f else 0f) }
    LaunchedEffect(Unit) { fade.animateTo(1f, tween(200, easing = CubicBezierEasing(0.16f, 1f, 0.3f, 1f))); place?.film = null }
    Canvas(Modifier.size(size)) {
        val now = fade.value
        if (before == null || now == 1f) onPlate(plate) { draw(Picture.NOUS, null, plate) }
        else scale(1 + (1 - now) * (40f / 24 - 1), Offset(0f, this.size.height / 2)) {
            onPlate(plate) { layer(1 - now) { draw(before.shown, before.seconds, plate) }; layer(now) { draw(Picture.NOUS, null, plate) } }
        }
    }
}

internal class Film(first: Picture) {
    var shown by mutableStateOf(first); private set
    /** Since the shown picture began; null while nothing moves. */
    var seconds by mutableStateOf<Float?>(null); private set
    /** The picture before, and the moment it stopped at. */
    var leaving by mutableStateOf<Pair<Picture, Float?>?>(null); private set
    val fade = Animatable(1f)
    private var began: Long? = null

    fun next(picture: Picture) {
        leaving = shown to seconds
        shown = picture
        if (seconds != null) seconds = 0f
        began = null
    }

    suspend fun run() {
        began = null   // it goes on where it rested
        val scale = currentCoroutineContext()[MotionDurationScale]
        snapshotFlow { scale?.scaleFactor == 0f }.collectLatest { still ->
            if (still) seconds = null
            else while (true) withInfiniteAnimationFrameMillis { ms ->
                val from = began ?: (ms - ((seconds ?: 0f) * 1_000).toLong()).also { began = it }
                seconds = (ms - from) / 1_000f
            }
        }
    }
}

private val INK = Color(0xffeef2f3)
private val AMBER = Color(0xfff2b84b)
private val N = PathParser().parsePathString("M34 33H47L63 53H64V74H63L47 54V74H34Z").toPath()
private val RIBBON = PathParser().parsePathString("M63 33H76V78L69.5 68L63 78Z").toPath()
private val PROMPT = PathParser().parsePathString("M35 42L47 54L35 66").toPath()
private val LINE = Stroke(5f, cap = StrokeCap.Round, join = StrokeJoin.Round)
private val SWING = CubicBezierEasing(0.45f, 0f, 0.55f, 1f)
private val GROW = CubicBezierEasing(0.3f, 0f, 0.3f, 1f)

/** Draws in the units of the app's icon, of which the plate is the middle 72. */
private fun DrawScope.onPlate(plate: Color, picture: DrawScope.() -> Unit) = withTransform({ scale(size.width / 72, size.height / 72, Offset.Zero); translate(-18f, -18f) }) {
    drawRoundRect(plate, Offset(18f, 18f), Size(72f, 72f), CornerRadius(15f))
    picture()
}

/** As one picture, so that what lies on top of something hides it while both fade. */
private fun DrawScope.layer(alpha: Float, picture: DrawScope.() -> Unit) {
    drawContext.canvas.saveLayer(Rect(18f, 18f, 90f, 90f), Paint().also { it.alpha = alpha })
    picture()
    drawContext.canvas.restore()
}

private fun DrawScope.line(x: Float, y: Float, length: Float, color: Color = INK) = drawLine(color, Offset(x, y), Offset(x + length, y), LINE.width, StrokeCap.Round)

/** There and back, 0 to 1 to 0, [half] seconds each way. */
private fun swing(t: Float, half: Float) = (t / half % 2).let { SWING.transform(if (it < 1) it else 2 - it) }

/** A picture [t] seconds after it began, or complete and still when that is null. */
private fun DrawScope.draw(picture: Picture, t: Float?, plate: Color) {
    fun part(whole: Float) = t!! / whole % 1
    when (picture) {
        Picture.NOUS -> {
            drawPath(N, INK)
            // The ribbon hangs from its upper edge.
            val lean = if (t == null) 0f else tan((-7 + 14 * swing(t, 1.3f)) * PI.toFloat() / 180); val long = if (t == null) 1f else 0.97f + 0.07f * swing(t, 1.3f)
            val hang = Matrix().apply { this[1, 0] = lean * long; this[1, 1] = long; this[3, 0] = -33 * lean * long; this[3, 1] = 33 - 33 * long }
            withTransform({ transform(hang) }) { drawPath(RIBBON, AMBER) }
        }
        Picture.SEARCH -> {
            val faint = INK.copy(alpha = 0.55f)
            line(34f, 41f, 40f, faint); line(34f, 54f, 40f, faint); line(34f, 67f, 26f, faint)
            val s = if (t == null) null else swing(t, 2.4f)
            translate(if (s == null) 0f else -13 + 26 * s, if (s == null) 0f else -5 + 12 * s) {
                drawCircle(plate, 10f, Offset(52f, 51f))
                drawCircle(AMBER, 10f, Offset(52f, 51f), style = LINE)
                drawLine(AMBER, Offset(60f, 59f), Offset(67f, 66f), LINE.width, StrokeCap.Round)
            }
        }
        Picture.READ -> {
            line(46f, 41f, 28f); line(46f, 54f, 28f); line(46f, 67f, 18f)
            val row = if (t == null) 0 else part(3f).let { if (it < 0.33f) 0 else if (it < 0.66f) 1 else 2 }
            drawRect(AMBER, Offset(32f, 36f + 13 * row), Size(8f, 10f))
        }
        Picture.RUN -> {
            drawPath(PROMPT, INK, style = LINE)
            if (t == null || part(1.1f) < 0.5f) line(54f, 66f, 18f, AMBER)
        }
        Picture.WRITE -> {
            for ((i, length) in listOf(40f, 40f, 28f).withIndex()) {
                val y = 41f + 13 * i
                line(34f, y, length, INK.copy(alpha = 0.28f))
                val done = if (t == null) 1f else GROW.transform(((part(2.7f) - 0.3f * i) / 0.3f).coerceIn(0f, 1f))
                if (done > 0) line(34f, y, minOf(length, 40 * done), if (i == 2) AMBER else INK)
            }
        }
        Picture.CHART -> {
            for ((i, high) in listOf(16f, 27f, 40f).withIndex()) {
                val p = if (t == null) 0.7f else part(2.7f); val from = 0.15f * i
                val grown = if (p < 0.85f) GROW.transform(((p - from) / 0.3f).coerceIn(0f, 1f)) else 1 - GROW.transform((p - 0.85f) / 0.15f)
                val h = high * (0.15f + 0.85f * grown)
                drawRect(if (i == 2) AMBER else INK, Offset(34f + 15 * i, 74 - h), Size(10f, h))
            }
        }
    }
}
