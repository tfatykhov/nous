package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.material3.minimumInteractiveComponentSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import us.fatykhov.nous.companion.data.Watching
import us.fatykhov.nous.companion.ui.catalog.TextOnButton

/** A picture or video from the web. Nothing is asked for before a press on the button, which names the host that is asked. [key] is its place in the chat. */
@Composable
internal fun ReplyWebMedia(media: ChatPart.WebMedia, key: String, graph: AppGraph) = Column(Modifier.fillMaxWidth(), Arrangement.spacedBy(8.dp)) {
    val base = graph.settings.baseUrl
    Text(media.title, style = NousType.rowValue, color = LocalNousTheme.current.text)
    when (val found = remember(media, base) { if (media.video) CardMedia.video(media.url, base) else CardMedia.picture(media.url, base) }) {
        null -> OpenSite(media, graph)
        is CardMedia.Page -> "Play video from ${found.host}".let { label -> TextOnButton(label, "$label: ${media.title}") { graph.watching = Watching(found, media.title) } }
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
    return Saveable(FileSource.of(found), if (type == null) media.title else "${media.title}.$ending", type ?: "application/octet-stream", type)
}

@Composable
private fun WebPicture(media: ChatPart.WebMedia, file: Saveable, graph: AppGraph) {
    val t = LocalNousTheme.current; val shape = RoundedCornerShape(Dimens.tile)
    val look = rememberLook(graph, file.source, stillRoom())
    val picture = look.picture; val trouble = look.trouble
    when {
        picture != null -> BoxWithConstraints(Modifier.fillMaxWidth()) {
            val room = roomOf(picture.intrinsicWidth, picture.intrinsicHeight)
            Box(
                Modifier.minimumInteractiveComponentSize().size(room).clip(shape)
                    .clickable(onClickLabel = "Open the picture", role = Role.Image) { graph.view(Viewing(file, media.title)) }
                    .semantics { contentDescription = "Picture: ${media.title}" },
            ) { PictureView(picture, null, Modifier.fillMaxSize()) }
        }
        trouble == null -> Box(Modifier.fillMaxWidth().height(120.dp).background(t.surfaceHover, shape).semantics { contentDescription = "Loading" })
        else -> Column {
            Text(if (trouble == Trouble.NOT_HERE) "Cannot be shown here." else if (trouble == Trouble.NO_ROOM) NO_ROOM else "This picture could not be loaded.", style = NousType.small, color = t.muted)
            if (trouble != Trouble.NOT_HERE) TextButton("Try again", look::again)
            OpenSite(media, graph)
        }
    }
}

/** The way out, for what this app does not show. */
@Composable
private fun OpenSite(media: ChatPart.WebMedia, graph: AppGraph) {
    val site = remember(media, graph.settings.baseUrl) { CardMedia.site(media.url, graph.settings.baseUrl) }
    if (site == null) Text("Cannot be shown here.", style = NousType.small, color = LocalNousTheme.current.muted)
    else TextOnButton("Open ${site.host}", "Open ${site.host}: ${media.title}") { UrlOpener.open(graph.appContext, site.toString()) }
}
