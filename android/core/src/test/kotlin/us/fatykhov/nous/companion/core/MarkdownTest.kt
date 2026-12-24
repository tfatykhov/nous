package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import us.fatykhov.nous.companion.core.Inline.Code
import us.fatykhov.nous.companion.core.Inline.Em
import us.fatykhov.nous.companion.core.Inline.Link
import us.fatykhov.nous.companion.core.Inline.Strong
import us.fatykhov.nous.companion.core.Inline.Text
import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class MarkdownTest {
    @Test fun tables_are_read_as_in_the_shared_cases() {
        for (case in Json.parseToJsonElement(File(RepoFiles.chatCases, "tables.json").readText()).jsonArray.map { it.jsonObject }) {
            val name = case.getValue("name").jsonPrimitive.content
            val blocks = Markdown.parse(case.getValue("markdown").jsonPrimitive.content, tables = true, growing = case["streaming"] != null)
            val table = case["table"] as? JsonObject
            fun JsonElement.cells() = jsonArray.map { Markdown.parseInline(it.jsonPrimitive.content) }
            assertEquals(listOfNotNull(table?.let {
                Block.Table(it.getValue("header").cells(), it.getValue("alignment").jsonArray.map { a -> Block.Align.valueOf(a.jsonPrimitive.content.uppercase()) }, it.getValue("cells").jsonArray.map { row -> row.cells() })
            }), blocks.filterIsInstance<Block.Table>(), name)
            case["visible"]?.let { assertEquals(Markdown.parse(it.jsonPrimitive.content), blocks, name) }
        }
    }

    @Test fun single_underscores_are_read_as_in_the_shared_cases() {
        fun nodes(o: JsonElement): List<Inline> = o.jsonArray.map { it.jsonObject }.map { n ->
            fun words(name: String) = n.getValue(name).jsonPrimitive.content
            when (val type = words("type")) {
                "text" -> Text(words("value")); "code" -> Code(words("value")); "em" -> Em(nodes(n.getValue("children"))); "strong" -> Strong(nodes(n.getValue("children")))
                "link" -> Link(words("href"), nodes(n.getValue("children"))); else -> error(type)
            }
        }
        val cases = Json.parseToJsonElement(File(RepoFiles.chatCases, "emphasis.json").readText()).jsonArray.map { it.jsonObject }
        assertTrue(cases.size > 20)
        for (case in cases) { val text = case.getValue("input").jsonPrimitive.content; assertEquals(nodes(case.getValue("expected")), Markdown.parseInline(text), text) }
        assertEquals(listOf(Text("_a [b](https://a.b/_c")), Markdown.parseInline("_a [b](https://a.b/_c").flatten())
    }

    /** Neighbouring words and bare addresses as one text. */
    private fun List<Inline>.flatten() = listOf(Text(joinToString("") { if (it is Link) it.href else (it as Text).value }))

    @Test fun many_open_links_with_underscores_take_no_long_time() {
        val text = "_](".repeat(60_000)
        val start = System.nanoTime(); Markdown.parseInline(text)
        assertTrue(System.nanoTime() - start < 5_000_000_000)
    }

    @Test fun without_tables_their_lines_stay_as_written() {
        val lines = "| a | b |\n|---|---|\n| 1 | 2 |"
        assertEquals(listOf(Block.Paragraph(listOf(Text(lines)))), Markdown.parse(lines))
    }

    @Test fun a_growing_text_ends_with_all_its_lines() {
        val text = "Options\n| not a table"
        assertEquals(Markdown.parse("Options"), Markdown.parse(text, tables = true, growing = true))
        assertEquals(Markdown.parse(text), Markdown.parse(text, tables = true))
    }

    private val fixture35 = "# Heading 1\n\nThis is **bold** text and *italic* text.\n\n- List item 1\n- List item 2\n\n[Link to Google](https://google.com)"

    @Test fun fixture35Ast() {
        assertEquals(
            listOf(
                Block.Heading(1, listOf(Text("Heading 1"))),
                Block.Paragraph(listOf(Text("This is "), Strong(listOf(Text("bold"))), Text(" text and "), Em(listOf(Text("italic"))), Text(" text."))),
                Block.ListBlock(false, listOf(listOf(Text("List item 1")), listOf(Text("List item 2")))),
                Block.Paragraph(listOf(Link("https://google.com", listOf(Text("Link to Google"))))),
            ),
            Markdown.parse(fixture35),
        )
        assertEquals(listOf(Block.Heading(3, listOf(Text("Markdown Rendering")))), Markdown.parse("### Markdown Rendering"))
    }

    @Test fun quotes() {
        fun p(text: String) = Block.Paragraph(listOf(Text(text)))
        fun quote(vararg blocks: Block) = Block.Quote(blocks.toList())
        for ((src, blocks) in listOf(
            "> one" to listOf(quote(p("one"))),
            ">one" to listOf(quote(p("one"))),
            "   > one" to listOf(quote(p("one"))),
            "    > one" to listOf(p("    > one")),
            "He said:\n> one\n> two\nafter" to listOf(p("He said:"), quote(p("one\ntwo")), p("after")),
            "> one\n>\n> two" to listOf(quote(p("one"), p("two"))),
            "> one\n\n> two" to listOf(quote(p("one")), quote(p("two"))),
            "> - a\n> - b" to listOf(quote(Block.ListBlock(false, listOf(listOf(Text("a")), listOf(Text("b")))))),
            "> a\n> > b" to listOf(quote(p("a"), quote(p("b")))),
            "a > b" to listOf(p("a > b")),
            "```\n> one\n```" to listOf(Block.CodeBlock("> one")),
            // A fence in a quote ends with the quote.
            "> ```\n> x\nafter" to listOf(quote(Block.CodeBlock("x")), p("after")),
            ">" to listOf(quote()),
            // Limits.
            "> 100" to listOf(p("> 100")),
            "At most:\n> 5 %" to listOf(p("At most:\n> 5 %")),
            ">= 100 days" to listOf(p(">= 100 days")),
            "> 1\n> 2" to listOf(quote(p("1\n2"))),
        )) for (tables in listOf(false, true)) assertEquals(blocks, Markdown.parse(src, tables, quotes = true), src)
        // In a card it stays as written.
        for (words in listOf("> one", "Alert when the load is\n> 90 % for five minutes")) assertEquals(listOf(p(words)), Markdown.parse(words))
        assertEquals(listOf(quote(Block.Paragraph(listOf(Strong(listOf(Text("bold"))), Text(" "), Link("https://a.b", listOf(Text("link"))))))), Markdown.parse("> **bold** [link](https://a.b)", quotes = true))
        assertEquals(listOf(quote(p("| a | b |"))), Markdown.parse("> | a | b |", tables = true, quotes = true))
        assertEquals(listOf(quote()), Markdown.parse("> | a | b |", tables = true, growing = true, quotes = true))
        assertTrue((Markdown.parse("> | a | b |\n> |---|---|\n> | 1 | 2 |", tables = true, quotes = true).single() as Block.Quote).blocks.single() is Block.Table)
        assertEquals(listOf(quote(quote(quote(quote(p("${">".repeat(99_996)}")))))), Markdown.parse(">".repeat(100_000), quotes = true))
    }

    @Test fun headings() {
        for (level in 1..6) assertEquals(listOf(Block.Heading(level, listOf(Text("T")))), Markdown.parse("#".repeat(level) + " T"))
        assertTrue(Markdown.parse("#NotAHeading")[0] is Block.Paragraph)
    }

    @Test fun paragraphs() {
        assertEquals(listOf(Block.Paragraph(listOf(Text("one\ntwo")))), Markdown.parse("one\ntwo"))
        assertEquals(2, Markdown.parse("one\n\ntwo").size)
        assertEquals(emptyList(), Markdown.parse(""))
        assertEquals(emptyList(), Markdown.parse("\n\n"))
    }

    @Test fun lists() {
        for (m in listOf("-", "*", "+")) assertEquals(listOf(Block.ListBlock(false, listOf(listOf(Text("a")), listOf(Text("b"))))), Markdown.parse("$m a\n$m b"))
        assertEquals(listOf(Block.ListBlock(true, listOf(listOf(Text("first")), listOf(Text("second"))))), Markdown.parse("1. first\n2) second"))
        assertEquals(listOf(Block.ListBlock(false, listOf(listOf(Text("has "), Strong(listOf(Text("bold"))))))), Markdown.parse("- has **bold**"))
        assertEquals(listOf("ListBlock", "Paragraph"), Markdown.parse("- a\nplain").map { it::class.simpleName })
    }

    @Test fun aNumberedListStartsAtItsFirstNumber() {
        fun starts(src: String) = Markdown.parse(src).filterIsInstance<Block.ListBlock>().map { it.start }
        assertEquals(listOf(3), starts("3. c"))
        assertEquals(listOf(1, 2), starts("1. a\n\nmore about a\n\n2. b"))
        assertEquals(listOf(999_999_999), starts("999999999. a"))
    }

    @Test fun aNumberedListShowsTheNumbersAsWritten() {
        fun numbers(src: String) = Markdown.parse(src).flatMap { b -> (b as Block.ListBlock).items.indices.map { b.start + it } }
        assertEquals(listOf(24, 26, 31), numbers("24. a\n26. b\n31. c"))
        assertEquals(listOf(3, 2, 1), numbers("3. a\n2. b\n1. c"))
        assertEquals(listOf(1, 1, 2, 2, 1), numbers("1. a\n   1. b\n   2. c\n2. d\n   1. e"))
        assertEquals(listOf(1, 2, 3), numbers("1. a\n1. b\n1. c"))
    }

    @Test fun aLineWithALongNumberIsNoListItem() {
        assertEquals(listOf(Block.Paragraph(listOf(Text("20261222101500. a time")))), Markdown.parse("20261222101500. a time"))
        assertEquals(listOf("ListBlock", "Paragraph", "ListBlock"), Markdown.parse("1. a\n1000000000. b\n2. c").map { it::class.simpleName })
    }

    @Test fun fences() {
        assertEquals(listOf(Block.CodeBlock("not **bold** here")), Markdown.parse("```\nnot **bold** here\n```"))
        assertEquals(listOf(Block.CodeBlock("x = 1", "python")), Markdown.parse("```python\nx = 1\n```"))
        assertEquals(listOf(Block.CodeBlock("dangling")), Markdown.parse("```\ndangling"))
    }

    @Test fun aFenceIsATextOrCode() {
        val long = "word ".repeat(17).trim()   // 84
        for ((block, text) in listOf(
            Block.CodeBlock("Hi Ann,\n\n$long\n\nBob") to true,
            Block.CodeBlock("x".repeat(80)) to false,
            Block.CodeBlock("x".repeat(81)) to true,
            Block.CodeBlock("npm i") to false,
            Block.CodeBlock("Hi Ann", "text") to true,
            Block.CodeBlock("Hi Ann", "Email") to true,
            Block.CodeBlock("# Title", "md title=x") to true,
            Block.CodeBlock(long, "python") to false,
            Block.CodeBlock("$long\n    indented is no gap") to true,
            Block.CodeBlock("name  price\n$long", "text") to false,
            Block.CodeBlock("Hi Ann.  How are you?  Fine!  Note:  $long") to true,
            Block.CodeBlock("a\tb", "text") to false,
            Block.CodeBlock("\u250c\u2500\u2510", "text") to false,
        )) assertEquals(text, block.isText, "$block")
        assertTrue(Block.CodeBlock("name  price").aligned)
        assertFalse(Block.CodeBlock("if a:\n    b").aligned)
        assertFalse(Block.CodeBlock(" ".repeat(1_000_000)).aligned)
    }

    @Test fun aCodeBlockEndsAtAsManyBackticksAsBeganIt() {
        assertEquals(listOf(Block.CodeBlock("a\n```bash\nb"), Block.Paragraph(listOf(Text("c")))), Markdown.parse("```\na\n```bash\nb\n```\nc"))
        val blocks = Markdown.parse("````\n```bash\nnpm i\n```\n````\nafter")
        assertEquals("```bash\nnpm i\n```", (blocks[0] as Block.CodeBlock).value)
        assertEquals(listOf(Block.Paragraph(listOf(Text("after")))), blocks.drop(1))
    }

    @Test fun fenceOnOneLine() {
        assertEquals(listOf(Block.Paragraph(listOf(Text("Run:\n"), Code(""), Code("npm i"), Code(""), Text("\nThen wait.")))), Markdown.parse("Run:\n```npm i```\nThen wait."))
        assertEquals(listOf(Block.CodeBlock("```npm i```\nmore")), Markdown.parse("```\n```npm i```\nmore\n```"))
        assertEquals(listOf("CodeBlock", "Paragraph"), Markdown.parse("````\nx = 1\n````\nafter").map { it::class.simpleName })
    }

    @Test fun inline() {
        assertEquals(listOf(Text("use "), Code("a **b** c"), Text(" now")), Markdown.parseInline("use `a **b** c` now"))
        assertEquals(listOf(Strong(listOf(Text("bold and "), Code("code")))), Markdown.parseInline("**bold and `code`**"))
        assertEquals(listOf(Strong(listOf(Em(listOf(Text("both")))))), Markdown.parseInline("***both***"))
        val flat = Markdown.parseInline("**bold *and italic***").toString()
        assertTrue(flat.contains("bold") && flat.contains("and italic"))
        assertEquals(listOf(Text("2 * 3 = 6")), Markdown.parseInline("2 * 3 = 6"))
        assertEquals(listOf(Text("**unclosed")), Markdown.parseInline("**unclosed"))
        assertEquals(listOf(Text("`unclosed")), Markdown.parseInline("`unclosed"))
        assertEquals(listOf(Text("com_nous_nonce")), Markdown.parseInline("com_nous_nonce"))
        assertEquals(listOf(Text("[just brackets]")), Markdown.parseInline("[just brackets]"))
    }

    @Test fun starsNextToASpace() {
        for (plain in listOf("0 9 * * 1-5", "*.py and *.ts", "2 * 3 * 4", "30*20*10 cm", "2**10 and 2**20", "x ** 2 + y ** 2", "f(*args, **kwargs)", "f(*args, **kwargs) calls g(*args)", "**bold*", "5* a, 6* b", "*** a***", "**a **", "**a: ** b"))
            assertEquals(listOf(Text(plain)), Markdown.parseInline(plain))
        assertEquals(listOf(Em(listOf(Text("a * b")))), Markdown.parseInline("*a * b*"))
        assertEquals(listOf(Em(listOf(Text("see "), Strong(listOf(Text("this"))), Text(" now")))), Markdown.parseInline("*see **this** now*"))
        assertEquals(listOf(Text("*.log and "), Em(listOf(Text("all")))), Markdown.parseInline("*.log and *all*"))
        assertEquals(listOf(Strong(listOf(Text("a"))), Text("* b*")), Markdown.parseInline("**a*** b*"))
        assertEquals(listOf(Strong(listOf(Text("2*3"))), Text(" and "), Em(listOf(Text("4")))), Markdown.parseInline("**2*3** and *4*"))
    }

    @Test fun starsInCode() {
        assertEquals(listOf(Strong(listOf(Code("src/**/*.py"))), Text(" and "), Em(listOf(Code("count(*)"), Text(" is slow")))), Markdown.parseInline("**`src/**/*.py`** and *`count(*)` is slow*"))
        assertEquals(listOf(Text("*.py and "), Code("*.ts")), Markdown.parseInline("*.py and `*.ts`"))
    }

    @Test fun codeGoesBeforeALink() {
        assertEquals(listOf(Text("["), Code("a](https://a.b) is **b** and "), Text("c`")), Markdown.parseInline("[`a](https://a.b) is **b** and `c`"))
        assertEquals(listOf(Link("https://a.b", listOf(Code("a"))), Text(" "), Strong(listOf(Text("b")))), Markdown.parseInline("[`a`](https://a.b) **b**"))
        assertEquals(listOf(Link("https://a.b", listOf(Text("`a"))), Text(" "), Strong(listOf(Text("b")))), Markdown.parseInline("[`a](https://a.b) **b**"))
    }

    @Test fun linkAllowlist() {
        for (href in listOf("https://example.com", "http://example.com", "mailto:a@b.co"))
            assertEquals(listOf(Link(href, listOf(Text("go")))), Markdown.parseInline("[go]($href)"))
        assertEquals(listOf(Text("click"), Text(" (javascript:alert)")), Markdown.parseInline("[click](javascript:alert)"))
        for (href in listOf("data:text/html,<script>", "/local/path", "file:///etc/passwd"))
            assertFalse(Markdown.parseInline("[x]($href)").any { it is Link })
        assertEquals(listOf(Text("before "), Strong(listOf(Text("bold label"))), Text(" (javascript:x) after")), Markdown.parseInline("before [**bold label**](javascript:x) after"))
        assertFalse(Markdown.parseInline("[x](  javascript:alert)").any { it is Link })
    }

    @Test fun addresses() {
        fun bare(href: String) = Link(href, listOf(Text(href)))
        assertEquals(listOf(Text("See "), bare("https://a.b/c?d=1"), Text(".")), Markdown.parseInline("See https://a.b/c?d=1."))
        assertEquals(listOf(Text("(at "), bare("http://a.b"), Text("), <"), bare("https://a.b/c_(d)"), Text(">, {[x "), bare("https://a.b"), Text("]}")), Markdown.parseInline("(at http://a.b), <https://a.b/c_(d)>, {[x https://a.b]}"))
        for (end in listOf("!", "?", ":", ";", "'", "\u201d", "\u00bb", "\u2026", "?!")) assertEquals(listOf(bare("https://a.b/c"), Text(end)), Markdown.parseInline("https://a.b/c$end"))
        for (whole in listOf("https://a.b/c/", "https://a.b/?q=", "https://a.b/c++", "https://a.b/c_")) assertEquals(listOf(bare(whole)), Markdown.parseInline(whole))
        assertEquals(listOf(Text("https://... or http://")), Markdown.parseInline("https://... or http://"))
        assertEquals(listOf(Link("https://a.b/c_(d)", listOf(Text("c"))), Text(" (e)")), Markdown.parseInline("[c](https://a.b/c_(d)) (e)"))
        assertEquals(listOf(Link("https://a.b", listOf(Strong(listOf(Text("https://c.d")))))), Markdown.parseInline("[**https://c.d**](https://a.b)"))
        assertEquals(listOf(Text("Oh"), Link("https://a.b/c.png", listOf(Text("a cat")))), Markdown.parseInline("Oh![a cat](https://a.b/c.png)"))
        for (noLabel in listOf("![]", "[]")) assertEquals(listOf(bare("https://a.b/c.png")), Markdown.parseInline("$noLabel(https://a.b/c.png)"))
        assertEquals(listOf(Text("(/c.png)")), Markdown.parseInline("![](/c.png)"))
        assertEquals(listOf(Text("a.py")), Markdown.parseInline("[a.py](a.py)"))
        assertEquals(listOf(Code("a.py")), Markdown.parseInline("[`a.py`](a.py)"))
        assertEquals(listOf(Text("empty")), Markdown.parseInline("[empty]()"))
    }

    @Test fun a_reply_is_copied_as_it_is_read() {
        fun words(text: String) = ChatPart.Text(text, Markdown.parse(text, tables = true, quotes = true))
        fun reply(vararg parts: ChatPart) = ChatMessage(2, "assistant", "companion", "done", 1, null, null, "", null, parts.toList()).copied()
        assertEquals(
            "Two clays\n\nClay\tDays\nStone\t3\n\nThe estuary\nhttps://images.example.org/tide.jpg\n\nSee you",
            reply(
                words("Two **clays**\n\n| Clay | Days |\n|---|---|\n| Stone | 3 |"), ChatPart.Surface("s", "Budget", "micro_app", "open", null), words(" "),
                ChatPart.WebMedia(false, "The estuary", "https://images.example.org/tide.jpg"), ChatPart.Unknown("odd"), words("See you"),
            ),
        )
        assertEquals("", reply(ChatPart.Surface("s", "Budget", "micro_app", "open", null)))
    }

    @Test fun a_quote_is_copied_as_on_the_web() {
        for (case in Json.parseToJsonElement(java.io.File(RepoFiles.chatCases, "quotes.json").readText()).jsonArray.map { it.jsonObject }) {
            val quote = Markdown.parse(case.getValue("markdown").jsonPrimitive.content, quotes = true).single() as Block.Quote
            assertEquals(case.getValue("copy").jsonPrimitive.content, quote.blocks.copied())
        }
    }

    @Test fun what_is_copied_has_the_words_without_the_marks() {
        val quote = Markdown.parse("""
            > ## The *kiln*
            > It is **free** from `Tuesday` on,
            > see [the plan](https://example.org/plan).
            >
            > - the large bowls
            > - the **tiles**
            >
            > 3. Load
            > 4. Fire
            >
            > > a > b
        """.trimIndent(), quotes = true)
        assertEquals("The kiln\n\nIt is free from Tuesday on,\nsee the plan (https://example.org/plan).\n\n- the large bowls\n- the tiles\n\n3. Load\n4. Fire\n\na > b", quote.copied())
        assertEquals("https://example.org", listOf(Block.Paragraph(listOf(Link("https://example.org", listOf(Text("https://example.org")))))).copied())
    }
}
