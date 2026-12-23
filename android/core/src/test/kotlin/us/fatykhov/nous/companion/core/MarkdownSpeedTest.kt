package us.fatykhov.nous.companion.core

import us.fatykhov.nous.companion.core.Inline.Link
import us.fatykhov.nous.companion.core.Inline.Text
import kotlin.test.Test
import kotlin.test.assertEquals

class MarkdownSpeedTest {
    /**
     * The time to read a text grows evenly with its length, so these take a fraction of a second together.
     * The limit leaves room for a slow computer.
     */
    @Test(timeout = 10_000)
    fun theTimeGrowsEvenlyWithTheLength() {
        fun long(unit: String) = unit.repeat(4_000_000 / unit.length)
        for (text in listOf(long("word "), long("["), long("[a](b"))) assertEquals(listOf(Text(text)), Markdown.parseInline(text))
        val brackets = long("[a] ")
        assertEquals(
            listOf(Text(brackets), Link("https://b.c", listOf(Text("(d)"))), Link("https://e.f", listOf(Text("g")))),
            Markdown.parseInline("$brackets[(d)](https://b.c)[g](https://e.f)"),
        )
    }
}
