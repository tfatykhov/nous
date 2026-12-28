package us.fatykhov.nous.companion.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class FileViewTest {
    @Test fun a_page_is_still_until_it_is_allowed_more() {
        fun still(page: String, letters: java.nio.charset.Charset = Charsets.UTF_8) = StillPage.of(page.toByteArray(letters), cut = false)
        for (tag in listOf("<link rel=preconnect href=https://a.example>", "<LINK\nrel=x>", "<link/rel=x>", "<iframe srcdoc=\"&lt;link rel=preconnect>\">", "<frame src=x>"))
            assertTrue(!Regex("<(link|i?frame)\\b", RegexOption.IGNORE_CASE).containsMatchIn(still(tag).text), tag)
        assertEquals("<linked><p>a < link</p><frameset>", still("<linked><p>a < link</p><frameset>").text)
        // An escape of this old way of writing vanishes when it is read, and would leave a link behind.
        assertEquals("<li\u001B(Bnk rel=x>", still("<li\u001B(Bnk rel=x>").text, "always UTF-8, where it is no link")
        assertTrue("<link" !in still("<meta charset=iso-2022-jp>\u00e9<li\u001B(Bnk rel=x>", Charsets.ISO_8859_1).text)
        assertEquals("Привет", StillPage.of("<meta charset=\"windows-1251\">Привет".toByteArray(charset("windows-1251")), false).text.substringAfter('>'))
        assertEquals("für", StillPage.of("<meta charset=nonsense>für".toByteArray(charset("windows-1252")), false).text.substringAfter('>'))
        assertEquals(setOf("cdn.example.com", "fonts.example.org"), still("<script src=\"https://CDN.example.com/a.js\"></script><link rel=stylesheet href='//fonts.example.org/a'><a href=https://no.example>").hosts)
        assertEquals(setOf("a.example", "b.example"), still("<video controls src=https://a.example/v.mp4></video><audio><source src='//b.example/s.mp3'></audio>").hosts)
        for (page in listOf("<script>a()</script>", "<body onload=\"a()\">", "<svg/onload=a()>")) assertTrue(still(page).scripts, page)
        for (page in listOf("<p>on time = good</p>", "<h1>Tea</h1>", "<p class=\"a\">")) assertTrue(!still(page).scripts, page)
        still("<link href=\"data:text/css,p{}\">").run { assertTrue(less); assertEquals(emptySet(), hosts) }; assertTrue(!still("<h1>Tea</h1>").less)
        assertTrue(StillPage.of("<h1>Tea".toByteArray(), cut = true).scripts, "nobody has seen the rest")
        assertEquals(20, still((1..5_000).joinToString("") { "<script src=//a$it.example></script>" }).hosts.size)
        still("<".repeat(200_000)); still("<script ".repeat(50_000)); still("<a ".repeat(100_000))
    }

    private fun view(name: String, type: String = "application/octet-stream") = FileView.of(name, type)

    @Test fun the_ending_says_what_the_server_does_not() {
        val wanted = mapOf(
            FileView.MARKDOWN to "notes.md NOTES.MD", FileView.PAGE to "page.html a.htm sign.svg", FileView.TEXT to "a.txt b.log c.xml d.yaml e.yml f.py g.kt Dockerfile .gitignore",
            FileView.JSON to "a.json", FileView.TABLE to "a.csv b.tsv", FileView.PDF to "a.pdf", FileView.PICTURE to "a.PNG", FileView.VIDEO to "a.mov", FileView.SOUND to "a.mp3",
            FileView.OUTSIDE to "a.docx b.xlsx c.zip d.apk noending md.zip",
        )
        for ((view, names) in wanted) for (name in names.split(' ')) { assertEquals(view, view(name), name); assertEquals(view, view(name, ""), name) }
        assertEquals(FileView.OUTSIDE, view(""))
    }

    @Test fun what_the_server_knows_counts_and_plain_text_is_looked_at_again() {
        assertEquals(FileView.MARKDOWN, view("notes.md", "text/plain")); assertEquals(FileView.TABLE, view("a.csv", "text/plain; charset=utf-8"))
        assertEquals(FileView.TEXT, view("a.docx", "text/plain"), "plain text is no document"); assertEquals(FileView.TEXT, view("noending", "text/plain"))
        assertEquals(FileView.PDF, view("report", "application/pdf")); assertEquals(FileView.PICTURE, view("page.html", "image/png"))
        assertEquals(FileView.TEXT, view("a", "text/x-python")); assertEquals(FileView.JSON, view("a", "application/ld+json")); assertEquals(FileView.VIDEO, view("a", "video/quicktime"))
        assertEquals(FileView.OUTSIDE, view("a.md", "application/zip"))
    }

    private fun read(vararg bytes: Int, cut: Boolean = false) = FileText.read(ByteArray(bytes.size) { bytes[it].toByte() }, cut)

    @Test fun words_in_any_writing_are_read() {
        assertEquals("Grüße, 日本", FileText.read("Grüße, 日本".toByteArray(), false))
        assertEquals("ü", read(0xEF, 0xBB, 0xBF, 0xC3, 0xBC), "with a mark"); assertEquals("hi", read(0xFF, 0xFE, 0x68, 0, 0x69, 0)); assertEquals("hi", read(0xFE, 0xFF, 0, 0x68, 0, 0x69))
        assertEquals("aü€", read(0x61, 0xFC, 0x80), "as Windows writes it")
        assertEquals("a\nb\nc", FileText.read("a\r\nb\rc".toByteArray(), false))
        assertEquals("a", read(0x61, 0xC3, cut = true), "cut in the middle of a letter"); assertEquals("aÃ", read(0x61, 0xC3))
        assertEquals("", read())
        val any = java.util.Random(1)
        repeat(500) { n -> for (cut in listOf(true, false)) FileText.read(ByteArray(n).also(any::nextBytes), cut) }
        assertTrue(FileText.isUtf8("ü".toByteArray(), false)); assertFalse(FileText.isUtf8(byteArrayOf(0xFC.toByte(), 0x61), true))
    }

    @Test fun parts_hold_every_letter_and_none_is_too_long() {
        val lines = (1..500).joinToString("\n") { "line $it" }
        assertEquals(lines, FileText.parts(lines, 100).joinToString("\n")); assertTrue(FileText.parts(lines, 100).all { it.length <= 100 })
        val long = "😀".repeat(200)
        val broken = FileText.parts("a$long", 100)
        assertEquals("a$long", broken.joinToString("")); assertTrue(broken.all { it.length <= 100 && !it.last().isHighSurrogate() })
        assertEquals(listOf("\n\na"), FileText.parts("\n\na")); assertEquals(emptyList(), FileText.parts(""))
        assertEquals("x\n\n\ny", FileText.parts("x\n\n\ny", 2).joinToString("\n"), "empty lines stay")
    }

    @Test fun json_gets_its_lines_and_keeps_every_figure() {
        assertEquals("{\n  \"a\": [\n    1.50,\n    -2e+3\n  ],\n  \"b\": {},\n  \"c\": \"x, {y}: \\\"z\\\"\"\n}", FileText.indented("""{"a":[1.50,-2e+3],"b":{ },"c":"x, {y}: \"z\""}"""))
        val whole = FileText.indented("""{"a":[1,2]}"""); assertEquals(whole, FileText.indented(whole), "once more changes nothing")
        assertEquals("{\n  \"a\": 1\n}\n{\n  \"a\": 2\n}", FileText.indented("{\"a\":1}\n{\"a\":2}"))
        assertEquals("{\n  \"a\": [\n    tru", FileText.indented("""{"a":[tru"""), "cut off")
        for (other in listOf("{\n  // why\n  \"a\": 1\n}", "{'a': 1}", "<html>")) assertEquals(other, FileText.indented(other))
        "[".repeat(100_000).let { assertEquals(it, FileText.indented(it), "made to fill the memory") }
    }

    @Test fun a_table_is_read_with_its_quotes_and_any_mark_between_the_cells() {
        assertEquals(listOf(listOf("Name", "Note"), listOf("Tea, green", "say \"hi\"\ntwice"), listOf("Rye", "")), FileText.rows("Name,Note\n\"Tea, green\",\"say \"\"hi\"\"\ntwice\"\nRye,\n\n", "a.csv").rows)
        assertEquals(listOf(listOf("a", "b"), listOf("1,5", "2")), FileText.rows("a;b\n1,5;2", "a.csv").rows)
        assertEquals(listOf(listOf("a,b", "c")), FileText.rows("a,b\tc", "a.tsv").rows); assertEquals(listOf(listOf("one")), FileText.rows("one", "a.csv").rows)
        assertEquals(emptyList(), FileText.rows("", "a.csv").rows); assertEquals(listOf(listOf("a", "b\nc,d")), FileText.rows("a,\"b\nc,d", "a.csv").rows, "a quote that never ends")
        assertEquals(listOf(listOf("5\" pipe", "x")), FileText.rows("5\" pipe,x", "a.csv").rows)
        FileText.rows("a,".repeat(100_000) + "\n1,2", "a.csv").run { assertEquals(100_001, columns); assertEquals(listOf(FileText.MOST_COLUMNS, 2), rows.map { it.size }) }
    }
}
