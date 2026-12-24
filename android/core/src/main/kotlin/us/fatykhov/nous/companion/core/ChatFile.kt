package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.math.BigDecimal
import java.math.RoundingMode

/** A picture, video or document that Nous attached to a reply ("Files" in docs/reference/companion-chat.md). It never changes under its [id]. */
data class ChatFile(
    val kind: Kind,
    /** A UUID, so it is safe in an address and as the name of a file. */
    val id: String,
    val name: String, val mediaType: String, val size: Long,
    /** In pixels, both or neither. Only for the room to keep free: what is drawn is measured again. */
    val width: Int?, val height: Int?,
    val caption: String?,
    /** The length of a video. */
    val seconds: Int? = null,
    /** A video of which the server has a still picture. It then has its measures too. */
    val preview: Boolean = false,
) {
    enum class Kind { IMAGE, VIDEO, FILE }

    /** What it shows, in words. */
    val description: String get() = caption?.ifEmpty { null } ?: name

    val spoken: String get() = when (kind) { Kind.IMAGE -> "Picture"; Kind.VIDEO -> "Video"; Kind.FILE -> "File" } + ": $description"

    /** "PDF, 1.2 MB". */
    val info: String get() = "${KINDS[mediaType] ?: "File"}, ${size(size)}"

    /** What another app may be told that it is, or null: then it is only saved. A program, a web page or an unknown file is never opened from here. */
    val openAs: String? get() = mediaType.takeIf { it in KINDS } ?: ENDINGS[name.substringAfterLast('.', "").lowercase()]

    /** Played where it stands. A file from before the server knew sounds is one by its ending; the player finds out if that is wrong. */
    val isSound: Boolean get() = kind == Kind.FILE && (if (mediaType == "application/octet-stream") openAs.orEmpty() else mediaType).startsWith("audio/")

    /** As the server writes it, for [of]. */
    fun toJson(): JsonObject = buildJsonObject {
        put("type", kind.name.lowercase()); put("id", id); put("name", name); put("media_type", mediaType); put("size", size)
        put("width", width); put("height", height); put("caption", caption)
        if (seconds != null) put("seconds", seconds)
        if (preview) put("preview", true)
    }

    companion object {
        private val ID = JsRegex.compile("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
        private val KINDS = mapOf(
            "image/png" to "PNG", "image/jpeg" to "JPEG", "image/webp" to "WebP", "image/gif" to "GIF", "application/pdf" to "PDF",
            "video/mp4" to "MP4", "video/webm" to "WebM",
            "audio/mpeg" to "MP3", "audio/mp4" to "M4A", "audio/wav" to "WAV", "audio/ogg" to "OGG", "audio/flac" to "FLAC",
        )

        /** For the files whose kind the server does not tell. */
        private val ENDINGS = mapOf(
            "txt" to "text/plain", "csv" to "text/csv", "mp3" to "audio/mpeg", "m4a" to "audio/mp4", "ogg" to "audio/ogg", "wav" to "audio/wav", "flac" to "audio/flac",
            "docx" to "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "xlsx" to "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "pptx" to "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

        fun size(bytes: Long): String = when {
            bytes < 1_000 -> "$bytes ${if (bytes == 1L) "byte" else "bytes"}"
            bytes < 1_000_000 -> tenths(bytes / 1_000.0) + " KB"
            else -> tenths(bytes / 1_000_000.0) + " MB"
        }

        private fun tenths(n: Double) = BigDecimal(n).setScale(1, RoundingMode.HALF_UP).stripTrailingZeros().toPlainString()

        /** Null when this app cannot read it. A picture without its measures is offered as a file, as on the web. */
        fun of(type: String, o: JsonObject): ChatFile? {
            val id = o["id"]?.stringOrNull?.takeIf { ID.matches(it) } ?: return null
            val name = o["name"]?.stringOrNull ?: return null
            val size = (o["size"] as? JsonPrimitive)?.longOrNull?.takeIf { it >= 0 } ?: return null
            val width = o["width"].above0(); val height = o["height"].above0()
            val measured = width != null && height != null
            val kind = when (type) { "image" -> if (measured) Kind.IMAGE else Kind.FILE; "video" -> Kind.VIDEO; "file" -> Kind.FILE; else -> return null }
            return ChatFile(kind, id, name, o["media_type"]?.stringOrNull.orEmpty(), size, width.takeIf { measured }, height.takeIf { measured }, o["caption"]?.stringOrNull,
                o["seconds"].above0(), kind == Kind.VIDEO && measured && (o["preview"] as? JsonPrimitive)?.booleanOrNull == true)
        }

        private fun JsonElement?.above0() = (this as? JsonPrimitive)?.intOrNull?.takeIf { it > 0 }
    }
}
