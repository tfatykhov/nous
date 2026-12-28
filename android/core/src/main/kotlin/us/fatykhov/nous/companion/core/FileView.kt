package us.fatykhov.nous.companion.core

import java.nio.ByteBuffer
import java.nio.CharBuffer
import java.nio.charset.Charset
import java.nio.charset.CodingErrorAction

/** How the app shows a file. [OUTSIDE]: not at all, only another app can. */
enum class FileView {
    MARKDOWN, PAGE, TEXT, JSON, TABLE, PDF, PICTURE, VIDEO, SOUND, OUTSIDE;

    /** Its content is words that can be read as they are. */
    val isText get() = this == MARKDOWN || this == PAGE || this == TEXT || this == JSON || this == TABLE

    companion object {
        private val TYPES = mapOf(
            "text/markdown" to MARKDOWN, "text/x-markdown" to MARKDOWN, "text/html" to PAGE, "application/xhtml+xml" to PAGE, "image/svg+xml" to PAGE,
            "application/json" to JSON, "application/xml" to TEXT, "application/yaml" to TEXT, "application/x-yaml" to TEXT, "application/javascript" to TEXT,
            "text/csv" to TABLE, "text/tab-separated-values" to TABLE, "application/pdf" to PDF,
            "image/png" to PICTURE, "image/jpeg" to PICTURE, "image/webp" to PICTURE, "image/gif" to PICTURE,
        )
        private val ENDINGS: Map<String, FileView> = buildMap {
            fun put(view: FileView, endings: String) = endings.split(' ').forEach { put(it, view) }
            put(MARKDOWN, "md markdown mdown mkd"); put(PAGE, "html htm xhtml svg"); put(JSON, "json geojson ipynb webmanifest"); put(TABLE, "csv tsv"); put(PDF, "pdf")
            put(PICTURE, "png jpg jpeg webp gif"); put(VIDEO, "mp4 m4v webm mov mkv 3gp"); put(SOUND, "mp3 m4a ogg wav flac")
            put(TEXT, "txt text log xml yaml yml toml ini cfg conf properties env jsonl ndjson diff patch srt vtt ics vcf eml tex rst " +
                "py js mjs cjs ts tsx jsx kt kts java c h cc cpp hpp cs go rs rb php swift scala lua pl r sh bash zsh ps1 bat cmd sql css scss less svelte vue gradle tf proto graphql dockerfile makefile gitignore")
        }

        /** Files of words that have no ending. */
        private val WHOLE = setOf("dockerfile", "makefile")

        private val TOLD = mapOf(
            "txt" to "text/plain", "log" to "text/plain", "md" to "text/markdown", "html" to "text/html", "htm" to "text/html", "csv" to "text/csv", "tsv" to "text/tab-separated-values",
            "json" to "application/json", "xml" to "text/xml", "svg" to "image/svg+xml", "pdf" to "application/pdf", "zip" to "application/zip",
            "mp3" to "audio/mpeg", "m4a" to "audio/mp4", "ogg" to "audio/ogg", "wav" to "audio/wav", "flac" to "audio/flac", "mp4" to "video/mp4", "webm" to "video/webm",
            "png" to "image/png", "jpg" to "image/jpeg", "jpeg" to "image/jpeg", "webp" to "image/webp", "gif" to "image/gif",
            "docx" to "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "xlsx" to "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "pptx" to "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

        /** The media type that goes with the ending of [name], or null. */
        fun typeOf(name: String): String? = TOLD[name.substringAfterLast('.', "").lowercase()]

        /** Whether [type] says nothing: then the ending of the name does. */
        fun vague(type: String) = type.isEmpty() || type == "application/octet-stream" || type == "binary/octet-stream"

        /** By what the server says it is. It calls many a text "plain", so there the ending is asked too. */
        fun of(name: String, mediaType: String): FileView {
            val type = mediaType.substringBefore(';').trim().lowercase()
            val byName = ENDINGS[name.substringAfterLast('.', name.takeIf { it.lowercase() in WHOLE }.orEmpty()).lowercase()]
            return when {
                vague(type) -> byName ?: OUTSIDE
                type == "text/plain" -> byName?.takeIf { it.isText } ?: TEXT
                type in TYPES -> TYPES.getValue(type)
                type.startsWith("video/") -> VIDEO
                type.startsWith("audio/") -> SOUND
                type.endsWith("+json") -> JSON
                type.startsWith("text/") || type.endsWith("+xml") -> TEXT
                else -> OUTSIDE
            }
        }
    }
}

/**
 * A web page as it can be shown before the person allows it more: with its scripts off, and without what opens a connection that no
 * web view asks the app about. Those are early connections (`<link rel=preconnect>`) and frames, which can hold such a link in letters
 * that are read only later. Both become a `<meta>` that says nothing: that too has no end tag and may stand in the head.
 * The [text] is always UTF-8, because there are ways of writing in which "<link" can be hidden.
 */
class StillPage private constructor(
    val text: String,
    /** Whether it has any, or can have: only its beginning was read when it is [cut]. */
    val scripts: Boolean, val cut: Boolean,
    /** Whether something was taken out. */
    val less: Boolean,
    /** From where its scripts, styles, sound and video come, the first of them. */
    val hosts: Set<String>,
) {
    companion object {
        private val REACHING = JsRegex.compile("<(?:link|iframe|frame)(?=[\\s/>])", RegexOption.IGNORE_CASE)
        private val SCRIPT = JsRegex.compile("<script[\\s/>]|<[^<>]*[\\s/\"']on[a-z]{3,30}\\s{0,9}=", RegexOption.IGNORE_CASE)
        private val FROM = JsRegex.compile("<(?:script|link|video|audio|source|track)[\\s/][^<>]{0,500}?(?:src|href)\\s{0,9}=\\s{0,9}[\"']?(?:https?:)?//([a-z0-9.-]{1,255})", RegexOption.IGNORE_CASE)
        private val LETTERS = JsRegex.compile("charset\\s{0,9}=\\s{0,9}[\"']?([\\w-]{1,40})", RegexOption.IGNORE_CASE)

        fun of(bytes: ByteArray, cut: Boolean): StillPage {
            val named = LETTERS.find(String(bytes, 0, minOf(bytes.size, 2_048), Charsets.ISO_8859_1))?.groupValues?.get(1)?.takeIf { !it.startsWith("utf", ignoreCase = true) }
            val text = FileText.read(bytes, cut, named?.let { try { Charset.forName(it) } catch (_: IllegalArgumentException) { null } } ?: FileText.WINDOWS)
            val hosts = sortedSetOf<String>()
            val from = FROM.toPattern().matcher(text)   // one for all: with `findAll` Android copies the whole page for each hit
            while (hosts.size < 20 && from.find()) hosts += from.group(1)!!.lowercase()
            val still = REACHING.replace(text, "<meta")
            return StillPage(still, cut || SCRIPT.containsMatchIn(text), cut, still != text, hosts)
        }
    }
}

/** Reads what is in a file of words. Nothing in here can fail, whatever the file holds. */
object FileText {
    internal val WINDOWS: Charset = Charset.forName("windows-1252")


    /** Whether [bytes] are UTF-8. With [cut] they are only the beginning, which can end in the middle of a letter. */
    fun isUtf8(bytes: ByteArray, cut: Boolean): Boolean = decoded(bytes, Charsets.UTF_8, cut) != null

    /** The words, with one kind of line end. What is not UTF-8 is read as [other] says, or as Windows writes it, where every byte is some letter. */
    fun read(bytes: ByteArray, cut: Boolean, other: Charset = WINDOWS): String {
        fun starts(vararg mark: Int) = bytes.size >= mark.size && mark.indices.all { bytes[it] == mark[it].toByte() }
        val words = when {
            starts(0xEF, 0xBB, 0xBF) -> String(bytes, 3, bytes.size - 3, Charsets.UTF_8)
            starts(0xFF, 0xFE) || starts(0xFE, 0xFF) -> String(bytes, Charsets.UTF_16)
            else -> decoded(bytes, Charsets.UTF_8, cut) ?: String(bytes, other)
        }
        return words.replace("\r\n", "\n").replace('\r', '\n').replace('\u0000', ' ')
    }

    private fun decoded(bytes: ByteArray, charset: Charset, cut: Boolean): String? {
        val out = CharBuffer.allocate(bytes.size)
        val decoder = charset.newDecoder().onMalformedInput(CodingErrorAction.REPORT).onUnmappableCharacter(CodingErrorAction.REPORT)
        if (decoder.decode(ByteBuffer.wrap(bytes), out, !cut).isError) return null
        return out.flip().toString()
    }

    /** In parts that are drawn one by one: whole lines, up to [most] letters. Only a line that is longer is broken. */
    fun parts(text: String, most: Int = 3_000): List<String> = buildList {
        var from = 0
        while (from < text.length) {
            if (text.length - from <= most) { add(text.substring(from)); break }
            val line = text.lastIndexOf('\n', from + most)
            if (line >= from) { add(text.substring(from, line)); from = line + 1 }
            else {
                val to = from + if (text[from + most - 1].isHighSurrogate()) most - 1 else most
                add(text.substring(from, to)); from = to
            }
        }
    }

    /**
     * JSON with every value on a line of its own. It goes letter by letter, so a file that is cut off or nested without end is no
     * trouble, and no figure is changed. With anything in it that is not JSON, such as a comment, it stays as it is, and also when
     * it would become far longer, which only a file made for that does.
     */
    fun indented(json: String): String {
        val out = StringBuilder(json.length * 2)
        var depth = 0; var inText = false; var i = 0
        fun line() { out.append('\n'); repeat(minOf(depth, 40)) { out.append("  ") } }
        while (i < json.length) {
            if (out.length > 200_000 + 8 * json.length) return json
            val c = json[i]
            when {
                inText -> { out.append(c); if (c == '\\' && i + 1 < json.length) out.append(json[++i]) else if (c == '"') inText = false }
                c == '"' -> { inText = true; out.append(c) }
                c == '{' || c == '[' -> {
                    out.append(c)
                    var next = i + 1
                    while (next < json.length && json[next].isWhitespace()) next++
                    if (next < json.length && json[next] == (if (c == '{') '}' else ']')) { out.append(json[next]); i = next } else { depth++; line() }
                }
                c == '}' || c == ']' -> { depth = maxOf(0, depth - 1); line(); out.append(c) }
                c == ',' -> { out.append(c); if (depth > 0) line() }
                c == ':' -> out.append(": ")
                c.isWhitespace() -> if (depth == 0 && c == '\n') out.append(c)   // one value on each line
                c.isLetterOrDigit() || c == '-' || c == '+' || c == '.' -> out.append(c)
                else -> return json
            }
            i++
        }
        return out.toString()
    }

    /** [columns]: how many the longest row has. Of each row only the first [MOST_COLUMNS] cells are kept. */
    class Rows(val rows: List<List<String>>, val columns: Int)

    const val MOST_COLUMNS = 100

    /** The rows of a table in words. The names of the columns are the first. What stands between the cells is found in the first line. */
    fun rows(text: String, name: String): Rows {
        val between = if (name.endsWith(".tsv", ignoreCase = true)) '\t' else {
            var quoted = false; val seen = HashMap<Char, Int>()
            for (c in text) { if (c == '"') quoted = !quoted else if (!quoted) { if (c == '\n') break; if (c in ",;\t|") seen[c] = (seen[c] ?: 0) + 1 } }
            seen.maxByOrNull { it.value }?.key ?: ','
        }
        val rows = mutableListOf<List<String>>(); var row = mutableListOf<String>()
        val cell = StringBuilder(); var quoted = false; var i = 0; var cells = 0; var columns = 0
        fun endCell() { cells++; if (row.size < MOST_COLUMNS) row.add(cell.toString().trim()); cell.setLength(0) }
        fun endRow() { endCell(); if (row.any { it.isNotEmpty() }) { rows.add(row); columns = maxOf(columns, cells) }; row = mutableListOf(); cells = 0 }
        while (i < text.length) {
            val c = text[i]
            when {
                quoted -> if (c != '"') cell.append(c) else if (text.getOrNull(i + 1) == '"') { cell.append(c); i++ } else quoted = false
                c == '"' && cell.isBlank() -> { cell.setLength(0); quoted = true }
                c == between -> endCell()
                c == '\n' -> endRow()
                else -> cell.append(c)
            }
            i++
        }
        if (cell.isNotEmpty() || row.isNotEmpty()) endRow()
        return Rows(rows, columns)
    }
}
