package us.fatykhov.nous.companion.data

import okhttp3.HttpUrl
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import us.fatykhov.nous.companion.core.Endpoint

/**
 * What the address of a picture or video in a card may become, by the rules of the web's `video.ts` and `remote.ts`.
 * The address can come from the card's data, which the server never checks, so this is the only gate.
 */
sealed interface CardMedia {
    /** A file, fetched without the device token. [host] is null for Nous's own address, else the one to name before it is asked. */
    data class File(val url: HttpUrl, val host: String?) : CardMedia
    /** A video of YouTube or Vimeo: the page of its [player], and the [url] of its own page, which is opened outside the app. Both are built from the id alone. */
    data class Page(val url: String, val name: String, val player: String) : CardMedia {
        /** What Nous calls its picture of the video: the site and the id. */
        val preview get() = name.lowercase() + "-" + player.substringBefore('?').substringAfterLast('/')
    }

    companion object {
        private const val MAX_LENGTH = 2_048
        private const val OWN = "/dashboard/v2/"
        private val VIDEOS = listOf(".mp4", ".webm")
        private val PICTURES = listOf(".png", ".jpg", ".jpeg", ".webp", ".gif")
        private val YOUTUBE_ID = Regex("[A-Za-z0-9_-]{11}")
        private val VIMEO_ID = Regex("[0-9]{1,12}")
        private val YOUTUBE = setOf("www.youtube.com", "youtube.com", "m.youtube.com")
        private val VIMEO = setOf("vimeo.com", "www.vimeo.com")

        /** An address to open outside the app, or null. */
        fun site(raw: String, base: String): HttpUrl? = address(raw, base)

        /** Null for what cannot be shown, an SVG among it: Android does not draw those by itself. */
        fun picture(raw: String, base: String): File? {
            val url = address(raw, base) ?: return null
            return if (url.own(base)) file(url, base, PICTURES) else File(url, url.host).takeUnless { url.encodedPath.lowercase().endsWith(".svg") }
        }

        fun video(raw: String, base: String): CardMedia? {
            val url = address(raw, base) ?: return null
            if (url.own(base)) return file(url, base, VIDEOS)
            val parts = url.pathSegments.let { if (it.size > 1 && it.last().isEmpty()) it.dropLast(1) else it }
            return when (url.host) {
                in YOUTUBE -> youtube(if (parts == listOf("watch")) url.queryParameter("v") else parts.getOrNull(1).takeIf { parts.size == 2 && parts[0] == "shorts" })
                "youtu.be" -> youtube(parts.singleOrNull())
                in VIMEO -> parts.singleOrNull()?.takeIf(VIMEO_ID::matches)?.let { Page("https://vimeo.com/$it", "Vimeo", "https://player.vimeo.com/video/$it?dnt=1") }
                else -> file(url, base, VIDEOS)
            }
        }

        private fun youtube(id: String?) = id?.takeIf(YOUTUBE_ID::matches)?.let { Page("https://www.youtube.com/watch?v=$it", "YouTube", "https://www.youtube-nocookie.com/embed/$it") }

        private fun file(url: HttpUrl, base: String, endings: List<String>) =
            if (endings.any(url.encodedPath.lowercase()::endsWith)) File(url, url.host.takeUnless { url.own(base) }) else null

        private fun address(raw: String, base: String): HttpUrl? {
            val s = raw.trim()
            if (s.isEmpty() || s.length > MAX_LENGTH || s.any { it < ' ' || it == '\u007f' }) return null
            val url = if (s.startsWith("/")) s.takeIf(::ownPath)?.let { base.toHttpUrlOrNull()?.resolve(it) } else s.toHttpUrlOrNull()
            if (url == null || url.username.isNotEmpty() || url.password.isNotEmpty()) return null
            return url.takeIf { if (it.own(base)) it.encodedPath.startsWith(OWN) else it.isHttps }
        }

        private fun ownPath(s: String): Boolean {
            val path = s.substringBefore('?').substringBefore('#')
            if (!s.startsWith(OWN) || '\\' in s || "//" in path) return false
            // Decoded once, as the server does it. "%" without two digits is no address.
            return path.split('/').all { part ->
                val plain = part.replace(Regex("%([0-9A-Fa-f]{2})")) { it.groupValues[1].toInt(16).toChar().toString() }
                !Regex("%(?![0-9A-Fa-f]{2})").containsMatchIn(part) && plain != "." && plain != ".." && '/' !in plain && '\\' !in plain
            }
        }

        private fun HttpUrl.own(base: String) = Endpoint(scheme, host, port) == Endpoints.of(base)
    }
}
