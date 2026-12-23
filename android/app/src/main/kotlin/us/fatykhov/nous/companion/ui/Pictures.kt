package us.fatykhov.nous.companion.ui

import android.graphics.drawable.AnimatedImageDrawable
import android.graphics.drawable.BitmapDrawable
import android.graphics.drawable.Drawable
import android.os.Build
import android.os.Handler
import android.os.Looper
import androidx.annotation.RequiresApi
import androidx.compose.foundation.Image
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Modifier
import androidx.compose.ui.MotionDurationScale
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.graphics.painter.BitmapPainter
import androidx.compose.ui.graphics.painter.Painter
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.onVisibilityChanged
import androidx.core.graphics.withScale
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.flow.collectLatest
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.FileTrouble
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Trouble

/** A picture on its way: [picture] once it is there, [trouble] when it will not come by itself. */
internal class Look(kept: Drawable?) {
    var picture by mutableStateOf(kept)
    var trouble by mutableStateOf<Trouble?>(null)
    var tries by mutableIntStateOf(0); private set
    fun again() { trouble = null; tries++ }
}

@Composable
internal fun rememberLook(graph: AppGraph, source: FileSource, room: Room): Look {
    val look = remember(source.key, room) { Look(graph.pictures.kept(source, room)) }
    LaunchedEffect(look, look.tries) {
        if (look.picture == null) try { look.picture = graph.pictures.read(graph.copies, source, room) } catch (e: FileTrouble) { look.trouble = e.trouble }
    }
    return look
}

/** Draws [picture]. A moving one moves while it is in view and the app in front, unless the device is set to show no animations. */
@Composable
internal fun PictureView(picture: Drawable, description: String?, modifier: Modifier = Modifier, scale: ContentScale = ContentScale.Fit) {
    if (Build.VERSION.SDK_INT >= 28 && picture is AnimatedImageDrawable) {
        val painter = remember(picture) { MovingPainter(picture) }
        var seen by remember { mutableStateOf(false) }
        val life = LocalLifecycleOwner.current
        if (seen) LaunchedEffect(painter, life) {
            life.repeatOnLifecycle(Lifecycle.State.STARTED) {
                val speed = currentCoroutineContext()[MotionDurationScale]
                snapshotFlow { speed?.scaleFactor == 0f }.collectLatest { still -> if (!still) try { picture.start(); awaitCancellation() } finally { picture.stop() } }
            }
        }
        Image(painter, description, modifier.onVisibilityChanged(minFractionVisible = 0f, viewportBounds = LocalCardList.current?.view) { seen = it }, contentScale = scale)
    } else {
        val painter = remember(picture) { BitmapPainter((picture as BitmapDrawable).bitmap.asImageBitmap()) }
        Image(painter, description, modifier, contentScale = scale)
    }
}

/** Compose does not hear of a drawable's next frame by itself. */
@RequiresApi(28)
private class MovingPainter(private val moving: AnimatedImageDrawable) : Painter(), Drawable.Callback {
    private var frame by mutableIntStateOf(0)
    private val main = Handler(Looper.getMainLooper())
    override val intrinsicSize = Size(moving.intrinsicWidth.toFloat(), moving.intrinsicHeight.toFloat())

    init { moving.setBounds(0, 0, moving.intrinsicWidth, moving.intrinsicHeight); moving.callback = this }

    override fun DrawScope.onDraw() {
        frame
        drawIntoCanvas { it.nativeCanvas.withScale(size.width / intrinsicSize.width, size.height / intrinsicSize.height) { moving.draw(this) } }
    }

    override fun invalidateDrawable(who: Drawable) { frame++ }
    override fun scheduleDrawable(who: Drawable, what: Runnable, at: Long) { main.postAtTime(what, who, at) }
    override fun unscheduleDrawable(who: Drawable, what: Runnable) = main.removeCallbacks(what, who)
}
