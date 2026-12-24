package us.fatykhov.nous.companion.ui

import android.graphics.drawable.Drawable
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.BoxWithConstraintsScope
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.material3.minimumInteractiveComponentSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.keepScreenOn
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.min
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Save
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing

internal fun ChatFile.saveable() = Saveable(FileSource.of(this), name, openAs ?: mediaType.ifEmpty { "application/octet-stream" }, openAs)

/** What Nous attached to a reply, or, when it is [mine], the owner to a message: then a picture stands at the right. [below]: it follows the row of another file, whose line is enough for both. */
@Composable
internal fun ReplyFile(file: ChatFile, graph: AppGraph, mine: Boolean = false, below: Boolean = false) {
    val saveable = remember(file) { file.saveable() }
    Column(Modifier.fillMaxWidth(), Arrangement.spacedBy(6.dp), if (mine) Alignment.End else Alignment.Start) {
        when (file.kind) {
            ChatFile.Kind.IMAGE -> ReplyPicture(file, saveable, graph, mine)
            ChatFile.Kind.VIDEO -> {
                val still = remember(file) { FileSource.still(file) }
                val look = still?.let { rememberLook(graph, it, stillRoom()) }
                val play = { graph.view(Viewing(saveable, file.description, VideoPlayer(graph.appContext), still)) }
                // Without its picture it is a row like any other file.
                val shown = look != null && look.trouble == null
                if (shown) VideoStill(file, look.picture, mine, play)
                FileRow(saveable, file.info, graph, mine, below || shown) { if (!shown) PlayButton("Play video: ${file.description}", play) }
            }
            ChatFile.Kind.FILE -> if (file.isSound) SoundRow(file, saveable, graph, mine, below) else FileRow(saveable, file.info, graph, mine, below)
        }
        if (!file.caption.isNullOrEmpty()) Text(file.caption!!, style = NousType.small, color = LocalNousTheme.current.muted)
    }
}

/** The same for both ways to hold the device, so that turning it reads nothing again. */
@Composable
internal fun stillRoom() = with(LocalDensity.current) { remember(density) { Room(Dimens.line.roundToPx(), 320.dp.roundToPx()) } }

private fun BoxWithConstraintsScope.roomOf(file: ChatFile) = roomOf(file.width!!, file.height!!)

internal fun BoxWithConstraintsScope.roomOf(w: Int, h: Int): DpSize {
    val ratio = (w / h.toFloat()).coerceIn(0.2f, 5f)
    val width = min(min(maxWidth, w.dp), 320.dp * ratio)
    return DpSize(width, width / ratio)
}

/** A picture out of the video, in the room a picture would have, with the sign to play and how long it is. */
@Composable
private fun VideoStill(file: ChatFile, picture: Drawable?, mine: Boolean, play: () -> Unit) = BoxWithConstraints(Modifier.fillMaxWidth(), if (mine) Alignment.TopEnd else Alignment.TopStart) {
    val length = file.seconds?.let { clock(it * 1_000L) }
    PlayStill(Modifier.minimumInteractiveComponentSize().size(roomOf(file)), picture, "Play video: ${file.description}" + length?.let { ", $it" }.orEmpty(), length, onClick = play)
}

/** The picture of a video as its button. In the [corner] stands how long it is, or who shows it. */
@Composable
internal fun PlayStill(modifier: Modifier, picture: Drawable?, spoken: String, corner: String?, scale: ContentScale = ContentScale.Fit, onClick: () -> Unit) {
    val t = LocalNousTheme.current; val night = Themes.night
    Box(
        modifier.clip(RoundedCornerShape(Dimens.tile)).background(t.surfaceHover).clickable(role = Role.Button, onClick = onClick).semantics { contentDescription = spoken },
        contentAlignment = Alignment.Center,
    ) {
        if (picture != null) PictureView(picture, null, Modifier.fillMaxSize(), scale)
        Box(Modifier.size(Dimens.touch).background(t.accent, CircleShape), contentAlignment = Alignment.Center) { Triangle(t.onAccent) }
        // On any picture, by day too: light words on their own dark ground.
        if (corner != null) Text(
            corner, Modifier.align(Alignment.BottomEnd).padding(8.dp).background(night.bg.copy(alpha = 0.8f), CircleShape).padding(horizontal = 10.dp, vertical = 3.dp).clearAndSetSemantics { },
            style = NousType.pill, color = night.text,
        )
    }
}

/** At the width of the reply, at most 320 high and never larger than the picture is. The room is there before it comes. */
@Composable
private fun ReplyPicture(file: ChatFile, saveable: Saveable, graph: AppGraph, mine: Boolean) = BoxWithConstraints(Modifier.fillMaxWidth(), if (mine) Alignment.TopEnd else Alignment.TopStart) {
    val t = LocalNousTheme.current
    val (width, height) = roomOf(file)
    val look = rememberLook(graph, saveable.source, stillRoom())
    val shape = RoundedCornerShape(Dimens.tile)
    val picture = look.picture
    val trouble = look.trouble
    if (trouble != null) Column(Modifier.fillMaxWidth().heightIn(min = height), Arrangement.Center, if (mine) Alignment.End else Alignment.Start) {
        if (trouble == Trouble.GONE) Text("No longer kept", style = NousType.small, color = t.muted)
        else {
            Text(if (trouble == Trouble.NO_ROOM) NO_ROOM else "This picture could not be loaded.", style = NousType.small, color = t.muted)
            TextButton("Try again", look::again)
        }
    } else Box(
        Modifier.minimumInteractiveComponentSize().size(width, height).clip(shape).background(if (picture == null) t.surfaceHover else Color.Transparent)
            .clickable(enabled = picture != null, onClickLabel = "Open the picture", role = Role.Image) { graph.view(Viewing(saveable, file.description)) }
            .semantics { contentDescription = if (mine) "You: ${file.spoken}" else file.spoken },
    ) { if (picture != null) PictureView(picture, null, Modifier.fillMaxSize()) }
}

/** Whether part [i] is a file that ends with a line. */
internal fun List<ChatPart>.rowAt(i: Int) = (getOrNull(i) as? ChatPart.File)?.file?.let { it.kind != ChatFile.Kind.IMAGE && it.caption.isNullOrEmpty() } == true

/** An audio file plays where it stands: the row of a file with Play before its name and, once it was opened, the line of its time below. */
@Composable
private fun SoundRow(file: ChatFile, saveable: Saveable, graph: AppGraph, mine: Boolean, below: Boolean) {
    val sound = remember(graph, saveable) { graph.sounds.of(saveable.source) }
    val player = sound.player
    val loading = graph.sounds.now === sound && player.state == VideoPlayer.State.WAITING
    val broken = player.state == VideoPlayer.State.BROKEN; val gone = sound.trouble == Trouble.GONE
    val stops = loading || player.playing
    val coming = graph.copies.coming[saveable.source.key]
    val info = when {
        broken || sound.trouble != null -> file.info
        player.length > 0 -> "${clock(player.position)} of ${clock(player.length)}"
        loading -> if (coming == null || coming == 0L) "Loading" else "${ChatFile.size(coming)} loaded"
        else -> file.info
    }
    FileRow(saveable, info, graph, mine, below, gone, under = {
        if (broken || sound.trouble != null) Text(
            if (broken) "This audio cannot be played here." else if (sound.trouble == Trouble.NO_ROOM) NO_ROOM else "This audio could not be loaded.",
            Modifier.padding(bottom = 10.dp).semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = LocalNousTheme.current.text,
        ) else if (player.length > 0) PositionLine(player, "Position in ${file.description}")
    }) { if (!broken) PlayButton("${if (stops) "Pause" else "Play"} audio: ${file.description}", { if (stops) graph.sounds.pause(sound) else graph.sounds.play(sound) }, stops) }
    if (player.playing) LaunchedEffect(player) { while (true) { player.tell(); delay(200) } }
}

/** While a sound plays, the screen stays on: with it off the app is left, and the sound ends. */
@Composable
internal fun AwakeForSound(graph: AppGraph) { if (graph.sounds.now?.player?.playing == true) Box(Modifier.keepScreenOn()) }

/** The name with its end always in view, what it is, and the way to Downloads. */
@Composable
private fun FileRow(file: Saveable, info: String, graph: AppGraph, mine: Boolean, below: Boolean, lost: Boolean = false, under: @Composable () -> Unit = {}, first: @Composable () -> Unit = {}) {
    val t = LocalNousTheme.current
    val save = graph.downloads[file.source]
    val gone = lost || (save as? Save.Failed)?.trouble == Trouble.GONE
    Column(Modifier.widthIn(max = 560.dp).fillMaxWidth()) {
        if (!below) Hairline()
        Row(Modifier.fillMaxWidth().padding(vertical = 6.dp), horizontalArrangement = Arrangement.spacedBy(12.dp), verticalAlignment = Alignment.CenterVertically) {
            if (!gone) first()
            Column(Modifier.weight(1f).semantics(mergeDescendants = true) {}) {
                if (mine) Box(Modifier.size(1.dp).semantics { contentDescription = "You:" })
                Text(file.name, style = NousType.rowValue, color = t.text, maxLines = 1, overflow = TextOverflow.MiddleEllipsis)
                Text(if (gone) "No longer kept" else info, style = NousType.small, color = t.muted)
            }
            if (!gone) SaveButton(file, graph)
        }
        if (!gone) under()
        SaveWords(file, graph)
        Hairline()
    }
}

/** "Save", and "Open" once it is there. */
@Composable
internal fun SaveButton(file: Saveable, graph: AppGraph) {
    val save = graph.downloads[file.source]
    if (save is Save.Done && save.copy != null) { TextButton("Open", spoken = "Open ${file.name}") { graph.downloads.open(file) }; return }
    val label = when { save == Save.Running -> "Saving"; save is Save.Failed -> "Try again"; else -> "Save" }
    if (Build.VERSION.SDK_INT >= 29) TextButton(label, enabled = save != Save.Running, spoken = "$label ${file.name}") { graph.downloads.save(file) }
    else {
        // Android 8 and 9 let the person choose the place on a page of their own.
        val place = rememberLauncherForActivityResult(remember(file.type) { ActivityResultContracts.CreateDocument(file.type) }) { if (it != null) graph.downloads.saveTo(file, it) }
        TextButton(label, enabled = save != Save.Running, spoken = "$label ${file.name}") { try { place.launch(file.name) } catch (_: android.content.ActivityNotFoundException) {} }
    }
}

/** What became of saving. Said when it changes. */
@Composable
internal fun SaveWords(file: Saveable, graph: AppGraph) {
    val coming = graph.copies.coming[file.source.key]
    val words = when (val save = graph.downloads[file.source]) {
        null -> return
        Save.Running -> if (coming == null) return else "${ChatFile.size(coming)} loaded"
        is Save.Done -> if (save.noApp) "No app on this device opens this." else if (Build.VERSION.SDK_INT >= 29) "Saved to Downloads." else "Saved."
        is Save.Failed -> when (save.trouble) { Trouble.GONE -> return; Trouble.NO_ROOM -> NO_ROOM; Trouble.NOT_HERE -> "This file cannot be saved here."; else -> "It could not be saved." }
    }
    Text(words, Modifier.padding(bottom = 10.dp).semantics { if (coming == null) liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = LocalNousTheme.current.muted)
}

internal const val NO_ROOM = "No room on this device."

@Composable
internal fun TextButton(label: String, onClick: () -> Unit) = TextButton(label, true, label, onClick)

@Composable
internal fun TextButton(label: String, enabled: Boolean = true, spoken: String = label, onClick: () -> Unit) =
    NousButton(onClick, Modifier.semantics { contentDescription = spoken }, enabled = enabled, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) { Text(label) }

/** A round button with the triangle everybody knows, or the two bars while it [stops] what plays. */
@Composable
internal fun PlayButton(spoken: String, onClick: () -> Unit, stops: Boolean = false) {
    val t = LocalNousTheme.current
    Box(
        Modifier.size(Dimens.touch).clip(CircleShape).background(t.accent).clickable(role = Role.Button, onClick = onClick).semantics { contentDescription = spoken },
        contentAlignment = Alignment.Center,
    ) { if (stops) Bars(t.onAccent) else Triangle(t.onAccent) }
}

@Composable
private fun Bars(ink: Color) = Canvas(Modifier.size(18.dp)) { for (x in listOf(0.14f, 0.58f)) drawRect(ink, Offset(size.width * x, 0f), Size(size.width * 0.28f, size.height)) }

@Composable
private fun Triangle(ink: Color) =
    Canvas(Modifier.size(18.dp)) { drawPath(Path().apply { moveTo(size.width * 0.18f, 0f); lineTo(size.width, size.height / 2); lineTo(size.width * 0.18f, size.height); close() }, ink) }
