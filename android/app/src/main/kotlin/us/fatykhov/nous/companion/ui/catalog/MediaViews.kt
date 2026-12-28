package us.fatykhov.nous.companion.ui.catalog

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NO_ROOM
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.PictureView
import us.fatykhov.nous.companion.ui.PlayButton
import us.fatykhov.nous.companion.ui.PlayPage
import us.fatykhov.nous.companion.ui.FileButtons
import us.fatykhov.nous.companion.ui.TextButton
import us.fatykhov.nous.companion.ui.rememberLook
import us.fatykhov.nous.companion.ui.str

/** A picture of Nous's own comes by itself, one from another address after a press that names it. */
@Composable
fun ImageView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current; val graph = host.graph
    val url = host.text(node.props["url"], node.scope); if (url.isEmpty()) return
    val desc = host.text(node.props["description"], node.scope)
    val media = remember(url, graph.settings.baseUrl) { CardMedia.picture(url, graph.settings.baseUrl) }
    if (media == null) {
        Box(Modifier.fillMaxWidth().heightIn(min = 120.dp).background(t.surfaceHover, RoundedCornerShape(Dimens.tile)).padding(12.dp).semantics { contentDescription = desc }, contentAlignment = Alignment.Center) {
            Text(desc.ifEmpty { "image" }, style = NousType.small, color = t.muted)
        }
        return
    }
    val variant = node.props.str("variant")
    val small = when (variant) { "icon" -> 24.dp; "avatar" -> 40.dp; "smallFeature" -> 96.dp; else -> null }
    val address = media.host
    if (address != null && host.surfaceId to address !in graph.allowed) {
        val label = "Show picture from $address"
        TextOnButton(label, if (desc.isEmpty()) label else "$label: $desc") { graph.allowed += host.surfaceId to address }
        return
    }
    val fit = node.props.str("fit")
    val most = when (variant) { "header" -> 160.dp; "largeFeature" -> 340.dp; else -> 220.dp }
    val room = with(LocalDensity.current) { Room((small ?: Dimens.line).roundToPx(), (small ?: most).roundToPx(), cover = fit == "cover") }
    val look = rememberLook(graph, remember(media) { FileSource.of(media) }, room)
    val shape = if (variant == "avatar") CircleShape else RoundedCornerShape(if (small == 24.dp) 4.dp else Dimens.tile)
    val place = if (small != null) Modifier.size(small) else if (variant == "header") Modifier.fillMaxWidth().height(most) else Modifier.fillMaxWidth().heightIn(max = most)
    val picture = look.picture; val trouble = look.trouble
    when {
        picture != null -> PictureView(picture, desc.ifEmpty { null }, place.clip(shape), when (fit) {
            "cover" -> ContentScale.Crop; "fill" -> ContentScale.FillBounds; "none" -> ContentScale.None; "scaleDown" -> ContentScale.Inside; else -> ContentScale.Fit
        })
        trouble == null || small != null -> Box((if (small == null) Modifier.fillMaxWidth().height(120.dp) else place).background(t.surfaceHover, shape).semantics { contentDescription = desc })
        else -> Column(Modifier.fillMaxWidth()) {
            Text((if (desc.isEmpty()) "" else "$desc\n") + if (trouble == Trouble.NOT_HERE) "Cannot be shown here." else if (trouble == Trouble.NO_ROOM) NO_ROOM else "This picture could not be loaded.", style = NousType.small, color = t.muted)
            if (trouble == Trouble.NOT_HERE) TextButton("Open ${media.url.host}") { UrlOpener.open(graph.appContext, media.url.toString()) } else TextButton("Try again", look::again)
        }
    }
}

/** Plays on the whole screen. A press names every other address that it will ask. */
@Composable
fun VideoView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current; val graph = host.graph
    val url = host.text(node.props["url"], node.scope); if (url.isEmpty()) return
    val base = graph.settings.baseUrl
    val posterUrl = host.text(node.props["posterUrl"], node.scope)
    val media = remember(url, base) { CardMedia.video(url, base) }
    if (media == null) { Text("Video unavailable", style = NousType.small, color = t.muted); return }
    if (media is CardMedia.Page) { PlayPage(media, host.text(node.props["title"], node.scope), graph); return }
    media as CardMedia.File
    val poster = remember(posterUrl, base) { CardMedia.picture(posterUrl, base) }
    val hosts = listOfNotNull(media.host, poster?.host).distinct()
    val file = remember(media) { Saveable(FileSource.of(media), media.url.pathSegments.last(), "video/${media.url.encodedPath.substringAfterLast('.').lowercase()}") }
    val play = {
        graph.allowed += hosts.map { host.surfaceId to it }
        graph.view(Viewing(file, file.name, VideoPlayer(graph.appContext)))
    }
    if (hosts.any { host.surfaceId to it !in graph.allowed }) { TextOnButton("Play video from ${hosts.joinToString(" and ")}", null, play); return }
    Box(Modifier.widthIn(max = 560.dp).fillMaxWidth().aspectRatio(16 / 9f).clip(RoundedCornerShape(Dimens.tile)).background(t.surfaceHover), contentAlignment = Alignment.Center) {
        if (poster != null) {
            val room = with(LocalDensity.current) { Room(560.dp.roundToPx(), 315.dp.roundToPx(), cover = true) }
            rememberLook(graph, remember(poster) { FileSource.of(poster) }, room).picture?.let { PictureView(it, null, Modifier.fillMaxSize(), ContentScale.Crop) }
        }
        PlayButton("Play video", play)
    }
    FileButtons(file, graph)
}

@Composable
internal fun TextOnButton(label: String, spoken: String?, onClick: () -> Unit) =
    NousButton(onClick, if (spoken == null) Modifier else Modifier.semantics { contentDescription = spoken }) { Text(label) }
