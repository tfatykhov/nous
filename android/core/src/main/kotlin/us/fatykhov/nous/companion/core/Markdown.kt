package us.fatykhov.nous.companion.core

/**
 * Markdown-lite for the basic catalog's Text component — a port of
 * `markdown.ts`. Emphasis is `*…*` only (never `_…_`: snake_case survives);
 * links are parsed because conformance fixture 35 renders one, and gated
 * on the same scheme allowlist `openUrl` uses (spec R13).
 */
sealed interface Inline {
    data class Text(val value: String) : Inline
    data class Strong(val children: List<Inline>) : Inline
    data class Em(val children: List<Inline>) : Inline
    data class Code(val value: String) : Inline
    data class Link(val href: String, val children: List<Inline>) : Inline
}

sealed interface Block {
    data class Heading(val level: Int, val children: List<Inline>) : Block
    data class Paragraph(val children: List<Inline>) : Block
    data class ListBlock(val ordered: Boolean, val items: List<List<Inline>>, val start: Int = 1) : Block
    data class CodeBlock(val value: String, val lang: String? = null) : Block
}

object Markdown {
    // `(?!\s)`: the spaces are taken whole, so the time grows evenly with the length.
    private val UNORDERED = JsRegex.compile("""^\s*[-*+]\s+(?!\s)(.*)$""")
    // Ten digits or more are no number of a list: such a line is shown as it is.
    private val ORDERED = JsRegex.compile("""^\s*(\d{1,9})[.)]\s+(?!\s)(.*)$""")
    private val HEADING = JsRegex.compile("""^(#{1,6})\s+(?!\s)(.*)$""")
    private val FENCE = JsRegex.compile("""^\s*```(.*)$""")
    // In code, and between two digits ("30*20*10"), a star is a star. {1,99}: bounded, so that Android reads a row of any length.
    private val PLAIN_STARS = JsRegex.compile("""`[^`]*`|(?<=\d)\*{1,99}(?=\d)""")

    fun isSafeUrl(url: String): Boolean = JsRegex.compile("""^(https?:|mailto:)""", RegexOption.IGNORE_CASE).containsMatchIn(url.trim())

    /** A further backtick makes the line text with code in it: "```npm i```". FENCE stays wider, the server escapes every line it matches (card_text). */
    private fun fenceOf(line: String) = FENCE.find(line)?.takeIf { '`' !in it.groupValues[1].trimStart('`') }

    private inline fun String.until(from: Int, stop: (Char) -> Boolean): Int { var at = from; while (at < length && !stop(this[at])) at += 1; return at }
    private fun String.starsEnd(from: Int) = until(from) { it != '*' }
    private fun String.spaceAt(at: Int) = at == length || this[at].isWhitespace()

    /** Where the star [mark] at [at] closes, or -1. A star after a space closes nothing: it is plain, or it opens something itself. */
    private fun String.closing(mark: String, at: Int): Int {
        var end = indexOf(mark, at + mark.length)
        while (end > 0 && spaceAt(end - 1)) {
            var after = starsEnd(end)
            if (!spaceAt(after)) {
                // A longer mark, bold inside italic, is passed over as a whole. The same mark once more leaves this one open.
                val inner = if (after - end in mark.length + 1..3) closing(substring(end, after), end) else -1
                if (inner < 0) return -1
                after += inner - end
            }
            end = indexOf(mark, after)
        }
        return end
    }

    /** Where the address at [from] ends. It may hold one pair of brackets: `Foo_(bar)`. */
    private fun String.addressEnd(from: Int): Int {
        fun part(at: Int) = until(at) { it.isWhitespace() || it in "()<>\"`" }
        val open = part(from)
        if (getOrNull(open) != '(') return open
        val close = part(open + 1)
        return if (getOrNull(close) == ')') part(close + 1) else open
    }

    /** [inLabel]: [src] is the label of a link; an address in it is no link of its own. */
    fun parseInline(src: String, inLabel: Boolean = false): List<Inline> {
        val marks = PLAIN_STARS.replace(src) { ".".repeat(it.value.length) }   // `src` without its code and its plain stars
        val out = mutableListOf<Inline>()
        val buffer = StringBuilder()
        fun flush() { if (buffer.isNotEmpty()) { out.add(Inline.Text(buffer.toString())); buffer.setLength(0) } }
        fun next(c: Char, from: Int) = src.indexOf(c, from).let { if (it < 0) src.length else it }
        // The next `]` and `)`, or the end of the text. Kept until passed, so the time grows evenly with the length.
        var bracket = -1
        var paren = -1
        var stars = -1   // where the stars at `i` end, kept in the same way
        var i = 0
        while (i < src.length) {
            if (src[i] == '`') {
                val end = src.indexOf('`', i + 1)
                if (end > i) { flush(); out.add(Inline.Code(src.substring(i + 1, end))); i = end + 1; continue }
            }
            if (src[i] == '[') {
                if (bracket < i) bracket = next(']', i)
                if (paren < bracket) paren = next(')', bracket)
                if (paren < src.length && src[bracket + 1] == '(' && marks[paren] == ')') {   // a link does not end inside code
                    if (buffer.endsWith('!')) buffer.setLength(buffer.length - 1)   // a picture, shown as a link
                    flush()
                    val address = src.addressEnd(bracket + 2)
                    val end = if (src.getOrNull(address) == ')') address else paren
                    val text = src.substring(i + 1, bracket)
                    val label = parseInline(text, inLabel = true)
                    val href = src.substring(bracket + 2, end).trim()
                    if (isSafeUrl(href)) out.add(Inline.Link(href, label.ifEmpty { listOf(Inline.Text(href)) }))
                    else { out.addAll(label); if (href != "" && href != text.trim('`')) buffer.append(if (label.isEmpty()) "($href)" else " ($href)") }
                    i = end + 1; continue
                }
            }
            if (src[i] == 'h' && !inLabel && (src.startsWith("http://", i) || src.startsWith("https://", i))) {
                // A full stop, question mark or quotation mark behind the address belongs to the sentence.
                val href = src.substring(i, src.addressEnd(i)).trimEnd { !it.isLetterOrDigit() && it !in "/)=&#+-_~" }
                if (href.substringAfter("//") != "") { flush(); out.add(Inline.Link(href, listOf(Inline.Text(href)))); i += href.length; continue }
            }
            if (src[i] == '*') {
                if (stars <= i) stars = src.starsEnd(i)
                if (src.spaceAt(stars) || marks[i] != '*') { buffer.append(src, i, stars); i = stars; continue }   // a star before a space opens nothing, nor does a plain one
            }
            if (src.startsWith("***", i)) {
                val end = marks.closing("***", i)
                if (end > i + 3) { flush(); out.add(Inline.Strong(listOf(Inline.Em(parseInline(src.substring(i + 3, end), inLabel))))); i = end + 3; continue }
            }
            if (src.startsWith("**", i)) {
                val end = marks.closing("**", i)
                if (end > i + 2) { flush(); out.add(Inline.Strong(parseInline(src.substring(i + 2, end), inLabel))); i = end + 2; continue }
            }
            if (src[i] == '*' && !buffer.endsWith('*')) {   // a star behind a plain star opens nothing
                val end = marks.closing("*", i)
                if (end > i + 1) { flush(); out.add(Inline.Em(parseInline(src.substring(i + 1, end), inLabel))); i = end + 1; continue }
            }
            buffer.append(src[i]); i += 1
        }
        flush()
        return out
    }

    fun parse(src: String): List<Block> {
        val lines = src.split(JsRegex.compile("\r?\n"))
        val blocks = mutableListOf<Block>()
        val paragraph = mutableListOf<String>()
        fun flushParagraph() {
            if (paragraph.isEmpty()) return
            blocks.add(Block.Paragraph(parseInline(paragraph.joinToString("\n"))))
            paragraph.clear()
        }
        var i = 0
        while (i < lines.size) {
            val line = lines[i]
            val fence = fenceOf(line)
            if (fence != null) {
                flushParagraph()
                val body = mutableListOf<String>()
                val ticks = "```" + fence.groupValues[1].takeWhile { it == '`' }
                i += 1
                // Only backticks end it, at least as many as began it: "```bash" in between is a line of the block.
                while (i < lines.size && !lines[i].trim().let { it.startsWith(ticks) && it.all { c -> c == '`' } }) { body.add(lines[i]); i += 1 }
                i += 1
                val lang = fence.groupValues[1].trim()
                blocks.add(Block.CodeBlock(body.joinToString("\n"), lang.ifEmpty { null }))
                continue
            }
            val heading = HEADING.find(line)
            if (heading != null) {
                flushParagraph()
                blocks.add(Block.Heading(heading.groupValues[1].length, parseInline(heading.groupValues[2].trim())))
                i += 1; continue
            }
            if (UNORDERED.matches(line) || ORDERED.matches(line)) {
                flushParagraph()
                val ordered = !UNORDERED.matches(line)
                val items = mutableListOf<List<Inline>>()
                var start = 1
                while (i < lines.size) {
                    val m = (if (ordered) ORDERED else UNORDERED).find(lines[i]) ?: break
                    if (ordered) {
                        val number = m.groupValues[1].toInt()
                        if (items.isEmpty()) start = number
                        // Numbers are shown as written: one that does not count on starts a list of its own. Only "1. 1. 1." counts by itself.
                        else if (number != start + items.size && (number != start || !lines[i - 1].startsWith(lines[i].removeSuffix(m.groupValues[2])))) break
                    }
                    items.add(parseInline(m.groupValues.last())); i += 1
                }
                blocks.add(Block.ListBlock(ordered, items, start))
                continue
            }
            if (line.isBlank()) { flushParagraph(); i += 1; continue }
            paragraph.add(line); i += 1
        }
        flushParagraph()
        return blocks
    }
}
