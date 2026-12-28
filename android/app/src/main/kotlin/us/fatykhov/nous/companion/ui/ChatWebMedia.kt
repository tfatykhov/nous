package us.fatykhov.nous.companion.ui

import android.graphics.drawable.Drawable
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.material3.minimumInteractiveComponentSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.onVisibilityChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.FileView
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import us.fatykhov.nous.companion.data.Watching
import us.fatykhov.nous.companion.ui.catalog.TextOnButton

/** A picture or video from the web. Its host is asked for nothing before a press on the button, which names it. [key] is its place in the chat. */
@Composable
internal fun ReplyWebMedia(media: ChatPart.WebMedia, key: String, graph: AppGraph) = Column(Modifier.fillMaxWidth(), Arrangement.spacedBy(8.dp)) {
    val base = graph.settings.baseUrl
    Text(media.title, style = NousType.rowValue, color = LocalNousTheme.current.text)
    val preview = media.preview
    if (preview != null) {
        val file = remember(preview, media.title) { Saveable(FileSource.preview(preview.key), "${media.title}.jpg", "image/jpeg") }
        val look = rememberPreview(graph, file.source, stillRoom())
        if (look != null) {
            BoxWithConstraints(Modifier.fillMaxWidth()) { PictureButton(roomOf(preview.width, preview.height), look.picture, media, file, graph) }
            UnderPicture(file, media, graph)
            return@Column
        }
    }
    when (val found = remember(media, base) { if (media.video) CardMedia.video(media.url, base) else CardMedia.picture(media.url, base) }) {
        null -> OpenSite(media, graph)
        is CardMedia.Page -> PlayPage(found, media.title, graph)
        is CardMedia.File -> {
            val file = remember(found, media) { saveable(found, media) }
            val once = key to media.url
            when {
                media.video -> "Play video from ${found.url.host}".let { label -> TextOnButton(label, "$label: ${media.title}") { graph.view(Viewing(file, media.title, VideoPlayer(graph.appContext))) } }
                once !in graph.allowed -> "Show picture from ${found.url.host}".let { label -> TextOnButton(label, "$label: ${media.title}") { graph.allowed += once } }
                else -> WebPicture(media, file, graph)
            }
        }
    }
}

private val TYPES = mapOf("png" to "image/png", "jpg" to "image/jpeg", "jpeg" to "image/jpeg", "webp" to "image/webp", "gif" to "image/gif", "mp4" to "video/mp4", "webm" to "video/webm")

private fun saveable(found: CardMedia.File, media: ChatPart.WebMedia): Saveable {
    val ending = found.url.encodedPath.substringAfterLast('.', "").lowercase()
    val type = TYPES[ending]
    return Saveable(FileSource.of(found), if (type == null) media.title else "${media.title}.$ending", type.orEmpty(), if (media.video) FileView.VIDEO else FileView.PICTURE)
}

@Composable
private fun WebPicture(media: ChatPart.WebMedia, file: Saveable, graph: AppGraph) {
    val t = LocalNousTheme.current
    val look = rememberLook(graph, file.source, stillRoom())
    val picture = look.picture; val trouble = look.trouble
    when {
        picture != null -> BoxWithConstraints(Modifier.fillMaxWidth()) { PictureButton(roomOf(picture.intrinsicWidth, picture.intrinsicHeight), picture, media, file, graph) }.also { UnderPicture(file, media, graph) }
        trouble == null -> Box(Modifier.fillMaxWidth().height(120.dp).background(t.surfaceHover, RoundedCornerShape(Dimens.tile)).semantics { contentDescription = "Loading" })
        else -> Column {
            Text(if (trouble == Trouble.NOT_HERE) "Cannot be shown here." else if (trouble == Trouble.NO_ROOM) NO_ROOM else "This picture could not be loaded.", style = NousType.small, color = t.muted)
            if (trouble != Trouble.NOT_HERE) TextButton("Try again", look::again)
            OpenSite(media, graph)
        }
    }
}

/** A tap opens it large. Its room is there before it comes. */
@Composable
private fun PictureButton(room: DpSize, picture: Drawable?, media: ChatPart.WebMedia, file: Saveable, graph: AppGraph) = Box(
    Modifier.minimumInteractiveComponentSize().size(room).clip(RoundedCornerShape(Dimens.tile)).background(LocalNousTheme.current.surfaceHover)
        .clickable(onClickLabel = "Open the picture", role = Role.Image) { graph.view(Viewing(file, media.title)) }
        .semantics { contentDescription = "Picture: ${media.title}" },
) { if (picture != null) PictureView(picture, null, Modifier.fillMaxSize()) }

/** A picture that Nous keeps of something in the web, or null when none comes: then the button without one takes its place. */
@Composable
private fun rememberPreview(graph: AppGraph, source: FileSource, room: Room): Look? {
    if (source.key in graph.withoutPreview) return null
    val look = rememberLook(graph, source, room)
    if (look.trouble == null) return look
    SideEffect { graph.withoutPreview += source.key }
    return null
}

/** The button for a video of YouTube or Vimeo. Its picture comes from Nous, while the button is in view. The site is asked after the press. */
@Composable
internal fun PlayPage(page: CardMedia.Page, title: String, graph: AppGraph) {
    val label = "Play video from ${page.name}"; val spoken = if (title.isEmpty()) label else "$label: $title"
    val play = { graph.sounds.pause(); graph.watching = Watching(page, title.ifEmpty { page.name }) }
    val source = remember(page) { FileSource.preview(page.preview) }
    if (source.key in graph.withoutPreview) { TextOnButton(label, spoken, play); return }
    val room = with(LocalDensity.current) { remember(density) { Room(560.dp.roundToPx(), 315.dp.roundToPx(), cover = true) } }
    var near by remember { mutableStateOf(graph.pictures.kept(source, room) != null) }
    val look = if (near) rememberPreview(graph, source, room) else null
    PlayStill(
        Modifier.widthIn(max = 560.dp).fillMaxWidth().aspectRatio(16 / 9f).onVisibilityChanged(minFractionVisible = 0f, viewportBounds = LocalCardList.current?.view) { near = it },
        look?.picture, spoken, page.name, ContentScale.Crop, play,
    )
}

@Composable
private fun UnderPicture(file: Saveable, media: ChatPart.WebMedia, graph: AppGraph) = FlowRow(Modifier.offset(x = (-12).dp)) { FileButtons(file, graph); OpenSite(media, graph, quiet = true) }

/** The way out: for what this app does not show, or [quiet] below what it does. */
@Composable
private fun OpenSite(media: ChatPart.WebMedia, graph: AppGraph, quiet: Boolean = false) {
    val site = remember(media, graph.settings.baseUrl) { CardMedia.site(media.url, graph.settings.baseUrl) }
    if (site == null) Text("Cannot be shown here.", style = NousType.small, color = LocalNousTheme.current.muted)
    else {
        val label = "Open ${site.host}"; val open = { UrlOpener.open(graph.appContext, site.toString()) }
        if (quiet) TextButton(label, spoken = "$label: ${media.title}", onClick = open) else TextOnButton(label, "$label: ${media.title}", open)
    }
}
