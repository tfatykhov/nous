package us.fatykhov.nous.companion.ui

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.DocumentsContract
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContract
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.geometry.Rect
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.boundsInWindow
import androidx.compose.ui.layout.layout
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.platform.LocalAccessibilityManager
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.dismiss
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.paneTitle
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Constraints
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Saving
import kotlin.math.roundToInt

/** Android's own page for the name and the place of a copy. It begins in Downloads. */
private object SavePage : ActivityResultContract<Saveable, Uri?>() {
    override fun createIntent(context: Context, input: Saveable): Intent =
        Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType(input.type).putExtra(Intent.EXTRA_TITLE, input.name)
            .putExtra(DocumentsContract.EXTRA_INITIAL_URI, DocumentsContract.buildDocumentUri("com.android.providers.downloads.documents", "downloads"))
    // Any app could answer. What it names must not be a file of our own.
    override fun parseResult(resultCode: Int, intent: Intent?): Uri? = intent?.data?.takeIf { resultCode == Activity.RESULT_OK && it.scheme == "content" }
}

/** Opens Android's page for what is to be saved. Once in the app, above the screens: a row can be gone when the answer comes. */
@Composable
internal fun AskWhere(graph: AppGraph) {
    val downloads = graph.downloads
    val page = rememberLauncherForActivityResult(SavePage) { downloads.chosen(it) }
    LifecycleResumeEffect(downloads) { downloads.back(); onPauseOrDispose { } }
    LaunchedEffect(downloads.asked) { downloads.askNow { page.launch(it) } }
}

/** What stands at the lower edge of a window, such as the message field. The message stands above it. */
internal class LowerEdge { val places = mutableStateMapOf<Any, Rect>() }

internal val LocalLowerEdge = staticCompositionLocalOf { LowerEdge() }

@Composable
internal fun Modifier.atLowerEdge(): Modifier {
    val edge = LocalLowerEdge.current
    val me = remember { Any() }
    DisposableEffect(edge) { onDispose { edge.places.remove(me) } }
    return onGloballyPositioned { edge.places[me] = it.boundsInWindow() }
}

/** Tells what became of a file that is saved, on whatever screen the person is by then. It lies over the screen, so nothing moves. */
@Composable
internal fun SaveMessage(graph: AppGraph) {
    val downloads = graph.downloads
    val note = downloads.note ?: return
    val access = LocalAccessibilityManager.current
    if (note.what != Saving.RUNNING) LaunchedEffect(note) {
        delay(access?.calculateRecommendedTimeoutMillis(6_000, containsText = true, containsControls = true) ?: 6_000)
        downloads.told(note)
    }
    val t = LocalNousTheme.current
    val file = note.file
    val coming = file?.let { graph.copies.coming[it.source.key] } ?: 0
    val first = when (note.what) {
        Saving.RUNNING -> if (note.again == null) "Saving ${note.name}" else "Loading ${note.name}"
        Saving.SAVED -> "Saved: ${note.name}"
        Saving.NO_APP -> note.name
        else -> if (note.again == null) "Not saved: ${note.name}" else "Not opened: ${note.name}"
    }
    val second = when (note.what) {
        Saving.RUNNING -> if (coming == 0L) null else ChatFile.size(coming) + (file?.source?.size?.let { " of ${ChatFile.size(it)}" } ?: " loaded")
        Saving.SAVED -> null
        Saving.NOT_LOADED -> "The file could not be loaded."
        Saving.GONE -> "Nous no longer keeps it."
        Saving.NOT_HERE -> if (note.again == null) "It cannot be saved on this device." else "It cannot be loaded here."
        Saving.NO_ROOM -> NO_ROOM
        Saving.NOT_WRITTEN -> "It could not be written to that place."
        Saving.INTERRUPTED -> "The app was closed in between. Press Save once more."
        Saving.NO_APP -> "No app on this device can open it."
    }
    val action: Pair<String, () -> Unit>? = if (file == null) null else when (note.what) {
        Saving.NO_APP -> "Save" to { downloads.told(note); downloads.ask(file) }
        Saving.NOT_LOADED, Saving.NO_ROOM, Saving.NOT_WRITTEN -> "Try again" to { downloads.told(note); note.again?.invoke() ?: downloads.ask(file) }
        else -> null
    }
    val edge = LocalLowerEdge.current
    val safe = WindowInsets.safeDrawing
    val seen = remember { Animatable(0f) }
    LaunchedEffect(Unit) { seen.animateTo(1f, tween(180)) }
    Box(Modifier.fillMaxSize().layout { message, limits ->
        // Over the highest of what is down there, and as wide at most: beside the cards it belongs to the chat.
        val above = edge.places.values.filter { !it.isEmpty }.minByOrNull { it.top }
        val left = maxOf(above?.left?.roundToInt() ?: 0, safe.getLeft(this, layoutDirection)); val right = minOf(above?.right?.roundToInt() ?: limits.maxWidth, limits.maxWidth - safe.getRight(this, layoutDirection))
        val low = minOf(above?.top?.roundToInt() ?: limits.maxHeight, limits.maxHeight - safe.getBottom(this))
        val one = message.measure(Constraints(maxWidth = (right - left).coerceAtLeast(0), maxHeight = low.coerceAtLeast(0)))
        layout(limits.maxWidth, limits.maxHeight) { one.place(left + (right - left - one.width) / 2, low - one.height) }
    }) {
        val shape = RoundedCornerShape(Dimens.tile)
        Row(
            Modifier.padding(12.dp).graphicsLayer { alpha = seen.value }.widthIn(max = 560.dp).fillMaxWidth().shadow(6.dp, shape).background(t.bar, shape).border(1.dp, t.barSoft.copy(alpha = 0.3f), shape)
                .semantics { liveRegion = LiveRegionMode.Polite; paneTitle = "Message"; dismiss { downloads.told(note); true } }
                .heightIn(min = 64.dp).padding(start = 16.dp, end = 4.dp, top = 4.dp, bottom = 4.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(Modifier.weight(1f).padding(top = 4.dp, end = 12.dp, bottom = 4.dp)) {
                Text(first, style = NousType.rowValue, color = t.barInk, maxLines = 3, overflow = TextOverflow.Ellipsis)
                // How far it is changes all the time, which nobody wants to hear.
                if (second != null) Text(second, if (note.what == Saving.RUNNING) Modifier.clearAndSetSemantics { } else Modifier, style = NousType.small, color = t.barSoft)
            }
            action?.let { (word, act) -> BarButton(word, onClick = act) }
        }
    }
}
