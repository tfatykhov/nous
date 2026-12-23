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
    private val UNORDERED = JsRegex.compile("""^\s*[-*+]\s+(.*)$""")
    private val ORDERED = JsRegex.compile("""^\s*(\d+)[.)]\s+(.*)$""")
    private val HEADING = JsRegex.compile("""^(#{1,6})\s+(.*)$""")
    private val FENCE = JsRegex.compile("""^\s*```(.*)$""")

    fun isSafeUrl(url: String): Boolean = JsRegex.compile("""^(https?:|mailto:)""", RegexOption.IGNORE_CASE).containsMatchIn(url.trim())

    fun parseInline(src: String): List<Inline> {
        val out = mutableListOf<Inline>()
        val buffer = StringBuilder()
        fun flush() { if (buffer.isNotEmpty()) { out.add(Inline.Text(buffer.toString())); buffer.setLength(0) } }
        fun next(c: Char, from: Int) = src.indexOf(c, from).let { if (it < 0) src.length else it }
        // The next `]` and `)`, or the end of the text. Kept until passed, so the time grows evenly with the length.
        var bracket = -1
        var paren = -1
        var i = 0
        while (i < src.length) {
            if (src[i] == '`') {
                val end = src.indexOf('`', i + 1)
                if (end > i) { flush(); out.add(Inline.Code(src.substring(i + 1, end))); i = end + 1; continue }
            }
            if (src[i] == '[') {
                if (bracket < i) bracket = next(']', i)
                if (paren < bracket) paren = next(')', bracket)
                if (paren < src.length && src[bracket + 1] == '(') {
                    flush()
                    val label = parseInline(src.substring(i + 1, bracket))
                    val href = src.substring(bracket + 2, paren).trim()
                    if (isSafeUrl(href)) out.add(Inline.Link(href, label)) else out.addAll(label)
                    i = paren + 1; continue
                }
            }
            if (src.startsWith("***", i)) {
                val end = src.indexOf("***", i + 3)
                if (end > i + 3) { flush(); out.add(Inline.Strong(listOf(Inline.Em(parseInline(src.substring(i + 3, end)))))); i = end + 3; continue }
            }
            if (src.startsWith("**", i)) {
                val end = src.indexOf("**", i + 2)
                if (end > i + 2) { flush(); out.add(Inline.Strong(parseInline(src.substring(i + 2, end)))); i = end + 2; continue }
            }
            if (src[i] == '*') {
                val end = src.indexOf('*', i + 1)
                if (end > i + 1) { flush(); out.add(Inline.Em(parseInline(src.substring(i + 1, end)))); i = end + 1; continue }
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
            val fence = FENCE.find(line)
            if (fence != null) {
                flushParagraph()
                val body = mutableListOf<String>()
                i += 1
                while (i < lines.size && !FENCE.containsMatchIn(lines[i])) { body.add(lines[i]); i += 1 }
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
                    // The first number counts. One with more than 9 digits is ignored: counting on from it could overflow.
                    if (ordered && items.isEmpty()) start = m.groupValues[1].toIntOrNull()?.takeIf { it < 1_000_000_000 } ?: 1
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
