package us.fatykhov.nous.companion.core

/**
 * Markdown-lite for the basic catalog's Text component — a port of
 * `markdown.ts`. Emphasis is `*…*`, or `_…_` around whole words (snake_case survives);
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
    data class CodeBlock(val value: String, val lang: String? = null) : Block {
        /** Tabs, drawn lines or gaps between words, but not the gap after a sentence: its columns fit together only in letters of one width and on whole lines. */
        val aligned: Boolean by lazy(LazyThreadSafetyMode.NONE) { ALIGNED.containsMatchIn(value) }

        /** A drafted message or another text to read, not code. The web has the same rule. */
        val isText: Boolean by lazy(LazyThreadSafetyMode.NONE) {
            (if (lang == null) value.lineSequence().any { it.length > 80 } else lang.substringBefore(' ').lowercase() in TEXTS) && !aligned
        }

        private companion object {
            val ALIGNED = JsRegex.compile("""[\t\u2500-\u257f]|[^\s.!?:] {2,}\S""")
            val TEXTS = setOf("text", "txt", "plain", "plaintext", "markdown", "md", "email")
        }
    }
    /** What stands behind ">", with blocks of its own. */
    data class Quote(val blocks: List<Block>) : Block
    /** A row has as many cells as it was written with, fewer or more than [header]. */
    data class Table(val header: List<List<Inline>>, val alignment: List<Align>, val cells: List<List<List<Inline>>>) : Block
    enum class Align { LEFT, CENTER, RIGHT }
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

    // An address, or the address of a link. That one may lack its end: so it is passed once, however many begin in the same line.
    private val ADDRESS = JsRegex.compile("""https?://[^\s<>"`]+""", RegexOption.IGNORE_CASE)
    private val ADDRESSES = JsRegex.compile("""https?://[^\s<>"`]+|\]\([^)\n]*\)?""", RegexOption.IGNORE_CASE)

    private val TILDES = JsRegex.compile("""^\s*~~~(.*)$""")
    private val RULE = JsRegex.compile("""^[-:]+$""")
    /** A figure: with a sign, a currency, a per cent sign or one unit. */
    private val NUMBER = JsRegex.compile("""^[+-]?\p{Sc}?\s*\d[\d.,]*(?:\s*(?:[%\u2030]|\p{Sc}|[\p{L}\u00b0]+(?:/\p{L}+)?))?$""")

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

    /** Where each single underscore that begins slanted words in [marks] has its end. A name with underscores in it has none, nor has an address. */
    private fun slants(marks: String): Map<Int, Int> {
        if ('_' !in marks) return emptyMap()
        val plain = { m: MatchResult -> m.value.replace('_', '.') }
        val masked = ADDRESSES.replace(marks) { if (it.value[0] != ']' || it.value.endsWith(')')) plain(it) else ADDRESS.replace(it.value, plain) }
        val pairs = HashMap<Int, Int>()
        var start = -1
        var at = masked.indexOf('_')
        while (at >= 0) {
            val end = masked.until(at) { it != '_' }
            if (end > at + 1) start = -1
            else if (start >= 0 && !masked[at - 1].isWhitespace() && masked.getOrNull(end)?.isLetterOrDigit() != true) {
                val inside = marks.substring(start + 1, at)
                if ('_' !in inside || inside.any(Char::isWhitespace)) pairs[start] = at
                start = -1
            } else if (!masked.spaceAt(end) && masked.getOrNull(at - 1)?.isLetterOrDigit() != true) start = at
            at = masked.indexOf('_', end)
        }
        return pairs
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
        val slants = slants(marks)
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
            val slant = slants[i]
            if (slant != null) { flush(); out.add(Inline.Em(parseInline(src.substring(i + 1, slant), inLabel))); i = slant + 1; continue }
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

    /** The cells of a table's line, as in nous/tables_to_lists.py. A pipe behind a backslash belongs to its cell. */
    private fun cellsOf(line: String): List<String> {
        val s = line.trim()
        val cells = mutableListOf<String>()
        val value = StringBuilder()
        var i = if (s.startsWith('|')) 1 else 0
        while (i < s.length) {
            if (s.startsWith("\\|", i)) { value.append('|'); i += 1 }
            else if (s[i] == '|') { cells.add(value.trim().toString()); value.setLength(0) }
            else value.append(s[i])
            i += 1
        }
        if (value.isNotBlank() || !s.endsWith('|')) cells.add(value.trim().toString())
        return cells
    }

    /** The table that begins at [at], and the line after it. */
    private fun tableAt(lines: List<String>, at: Int): Pair<Block.Table, Int>? {
        if ('|' !in lines[at] || '|' !in lines.getOrElse(at + 1) { "" }) return null
        val header = cellsOf(lines[at]); val rule = cellsOf(lines[at + 1])
        if (header.isEmpty() || rule.size != header.size || !rule.all { '-' in it && RULE.matches(it) }) return null
        var next = at + 2
        val cells = mutableListOf<List<String>>()
        while (next < lines.size && '|' in lines[next]) { cellsOf(lines[next]).takeIf { row -> row.any { it != "" } }?.let(cells::add); next += 1 }
        // A column of figures stands at the right. Goes over the cells there are: short rows filled up to a long header would cost width times height.
        val figures = arrayOfNulls<Boolean>(header.size)
        for (row in cells) row.forEachIndexed { i, cell -> if (i < figures.size && cell != "" && figures[i] != false) figures[i] = NUMBER.matches(cell) }
        val alignment = rule.mapIndexed { i, s ->
            if (figures[i] == true || s.endsWith(':') && !s.startsWith(':')) Block.Align.RIGHT else if (s.startsWith(':') && s.endsWith(':')) Block.Align.CENTER else Block.Align.LEFT
        }
        return Block.Table(header.map { parseInline(it) }, alignment, cells.map { row -> row.map { parseInline(it) } }) to next
    }

    private const val DEPTH = 4

    /** What a line of a quote says without its mark, or null. As in CommonMark up to three spaces may stand before ">" and one after it is the mark's; but ">=" is no mark. */
    private fun quoted(line: String): String? {
        val at = line.until(0) { it != ' ' }
        return if (at <= 3 && line.startsWith(">", at) && !line.startsWith(">=", at)) line.substring(at + 1).removePrefix(" ") else null
    }

    /** A figure alone in its line is a limit, not a quote: "> 100", "> 5 %". */
    private fun quotedAt(lines: List<String>, at: Int): Boolean {
        val text = quoted(lines[at]) ?: return false
        return !NUMBER.matches(text.trim()) || at > 0 && quoted(lines[at - 1]) != null || at + 1 < lines.size && quoted(lines[at + 1]) != null
    }

    /** [quotes]: only in a reply. In a card a line can begin with ">" and mean more than. [tables]: this text can have tables. [growing]: more of it is to come, so lines at its end that may become a table wait until they are one. */
    fun parse(src: String, tables: Boolean = false, growing: Boolean = false, quotes: Boolean = false): List<Block> = read(src.split(JsRegex.compile("\r?\n")), tables, growing, if (quotes) 0 else DEPTH)

    /** [depth]: in how many quotes these lines stand. From [DEPTH] on the mark is text, so that a line of nothing else does no harm. */
    private fun read(lines: List<String>, tables: Boolean, growing: Boolean, depth: Int): List<Block> {
        var tail = lines.size
        if (tables && growing) {
            while (tail > 0 && lines[tail - 1].isBlank()) tail -= 1
            while (tail > 0 && lines[tail - 1].trimStart().startsWith('|')) tail -= 1
        }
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
            val fence = (if (tables) TILDES.find(line) else null) ?: fenceOf(line)   // where there are tables, the server reads ~~~ as a fence too
            if (fence != null) {
                flushParagraph()
                val body = mutableListOf<String>()
                val mark = line.trimStart()[0]
                val ticks = line.trimStart().takeWhile { it == mark }
                i += 1
                // Only the same marks end it, at least as many as began it: "```bash" in between is a line of the block.
                while (i < lines.size && !lines[i].trim().let { it.startsWith(ticks) && it.all { c -> c == mark } }) { body.add(lines[i]); i += 1 }
                i += 1
                val lang = fence.groupValues[1].trim()
                blocks.add(Block.CodeBlock(body.joinToString("\n"), lang.ifEmpty { null }))
                continue
            }
            if (depth < DEPTH && quotedAt(lines, i)) {
                flushParagraph()
                val inside = mutableListOf<String>()
                while (i < lines.size) { inside.add(quoted(lines[i]) ?: break); i += 1 }
                blocks.add(Block.Quote(read(inside, tables, growing && i == lines.size, depth + 1)))
                continue
            }
            if (tables) {
                val table = tableAt(lines, i)
                if (table != null) { flushParagraph(); blocks.add(table.first); i = table.second; continue }
                if (i >= tail) break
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

/** The words to use elsewhere, without any mark: a line between two blocks, a link with its address behind it. */
fun List<Block>.copied(): String = joinToString("\n\n") { b ->
    when (b) {
        is Block.Heading -> b.children.words()
        is Block.Paragraph -> b.children.words()
        is Block.ListBlock -> b.items.withIndex().joinToString("\n") { (i, item) -> (if (b.ordered) "${b.start + i}. " else "- ") + item.words() }
        is Block.CodeBlock -> b.value
        is Block.Quote -> b.blocks.copied()
        is Block.Table -> (listOf(b.header) + b.cells).joinToString("\n") { row -> row.joinToString("\t") { it.words() } }
    }
}

private fun List<Inline>.words(): String = joinToString("") {
    when (it) {
        is Inline.Text -> it.value
        is Inline.Code -> it.value
        is Inline.Strong -> it.children.words()
        is Inline.Em -> it.children.words()
        is Inline.Link -> it.children.words().let { words -> if (words == it.href) words else "$words (${it.href})" }
    }
}

/** What is read aloud, one text for each paragraph, heading or item of a list. What only the eye can take in is named at its place. The web has the same rule. */
fun List<Block>.spoken(): List<String> = flatMap { b ->
    when (b) {
        is Block.Heading -> listOf(b.children.said())
        is Block.Paragraph -> listOf(b.children.said())
        is Block.ListBlock -> b.items.mapIndexedNotNull { i, item -> item.said().ifEmpty { null }?.let { if (b.ordered) "${b.start + i}. $it" else it } }
        is Block.CodeBlock -> listOf(if (b.lang?.substringBefore(' ')?.lowercase() in SAID) b.value.withoutPictures() else "Code on screen.")
        is Block.Quote -> b.blocks.spoken()
        is Block.Table -> listOf("Table on screen.")
    }
}

private val SAID = setOf("text", "txt", "markdown", "md", "email", "mail")
private val ADDRESS_NAME = JsRegex.compile("""^\s*(https?://|www\.)\S+\s*$""", RegexOption.IGNORE_CASE)
private val SCHEME = JsRegex.compile("""^https?://""", RegexOption.IGNORE_CASE)
private val GAPS = JsRegex.compile("""[^\S\n]+""")
private val SENTENCE_END = JsRegex.compile("""[.!?:]\s|\n""")

private fun List<Inline>.said(): String = joinToString("") { it.said() }.withoutPictures()

private fun Inline.said(): String = when (this) {
    is Inline.Text -> value
    is Inline.Code -> value
    is Inline.Strong -> children.joinToString("") { it.said() }
    is Inline.Em -> children.joinToString("") { it.said() }
    is Inline.Link -> children.joinToString("") { it.said() }.let { if (ADDRESS_NAME.containsMatchIn(it) || it.bareAddress() == href.bareAddress()) "Link" else it }
}

private fun String.bareAddress(): String = trim().replace(SCHEME, "").removeSuffix("/")

/** A voice would say the name of every little picture. A gap stays in its place, or two numbers beside it would become one. */
private fun String.withoutPictures(): String = buildString {
    var i = 0
    while (i < this@withoutPictures.length) {
        val c = this@withoutPictures.codePointAt(i)
        val picture = c in 0x1F000..0x1FAFF || c in 0x2600..0x27BF || c in 0x2B00..0x2BFF || c in 0x2300..0x23FF || c == 0x200D || c == 0xFE0F || c == 0x20E3
        appendCodePoint(if (picture) 32 else c)
        i += Character.charCount(c)
    }
}.replace(GAPS, " ").trim()

/** Cut at the ends of sentences, or else between two words: a voice takes only so much at once. */
fun String.pieces(most: Int = 500): List<String> = buildList {
    var rest = this@pieces.trim()
    while (rest.length > most) {
        val head = rest.take(most + 1)
        val end = SENTENCE_END.findAll(head).lastOrNull()?.let { it.range.first + 1 } ?: head.indexOfLast { it.isWhitespace() }.takeIf { it > 0 } ?: most
        add(rest.take(end).trim())
        rest = rest.drop(end).trim()
    }
    if (rest.isNotEmpty()) add(rest)
}
