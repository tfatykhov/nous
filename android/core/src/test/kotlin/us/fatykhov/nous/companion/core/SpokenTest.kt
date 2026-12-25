package us.fatykhov.nous.companion.core

import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertTrue
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

/** What is read aloud, by the examples that the web reads too. */
class SpokenTest {
    private fun reply(vararg parts: ChatPart) = ChatMessage(1, "assistant", "companion", "done", null, null, "s", "2026-12-24T12:00:00+00:00", null, parts.toList())
    private fun text(words: String) = ChatPart.Text(words, Markdown.parse(words, tables = true, quotes = true))   // as in a reply

    @Test fun every_example_is_read_as_agreed() {
        val cases = Json.parseToJsonElement(File(RepoFiles.chatCases, "spoken.json").readText()).jsonArray.map { it.jsonObject }
        assertTrue(cases.size >= 26)
        for (case in cases) {
            val parts = case.getValue("parts").jsonArray.map { it.jsonObject }.map { part ->
                when (val type = part.getValue("type").jsonPrimitive.content) {
                    "text" -> text(part.getValue("text").jsonPrimitive.content)
                    "chart" -> ChatPart.Chart(ChatChart.Figures("Week", listOf(ChatChart.Item("Fired", "42", "", ""))))
                    "card" -> ChatPart.Surface("s", "A card", "card", "open", null)
                    "web_media" -> ChatPart.WebMedia(true, "A video", "https://example.com/v")
                    else -> ChatPart.Unknown(type)
                }
            }
            assertEquals(case.getValue("spoken").jsonArray.map { it.jsonPrimitive.content }, reply(*parts.toTypedArray()).spoken(), case.getValue("name").jsonPrimitive.content)
        }
    }

    @Test fun equal_items_are_all_read() = assertEquals(listOf("yes", "yes"), reply(text("- yes\n- yes")).spoken())

    @Test fun a_name_that_is_the_address_without_its_beginning_is_a_link_too() = assertEquals(
        listOf("Link, Link and the plan."),
        reply(text("[example.com/plan](https://example.com/plan/), [www.example.com](https://example.com) and [the plan](https://example.com/plan).")).spoken(),
    )

    @Test fun a_draft_with_an_empty_line_is_one_text() =
        assertEquals(listOf("Hello Ana,\n\nthe bowls are ready."), reply(text("```mail\nHello Ana,\n\nthe bowls are ready.\n```")).spoken())

    @Test fun a_long_text_is_cut_at_the_ends_of_sentences_and_loses_no_word() {
        val long = (1..40).joinToString(" ") { "Sentence number $it has a few words." }
        val pieces = long.pieces(200)
        assertTrue(pieces.size > 1 && pieces.all { it.length <= 200 && it.endsWith(".") })
        assertEquals(long, pieces.joinToString(" "))
        assertEquals(listOf("aaaa", "aaaa", "aa"), "aaaaaaaaaa".pieces(4))
        assertEquals(listOf("one two", "three"), "one two three".pieces(9))
        assertEquals(listOf("Short."), "Short.".pieces())
        assertEquals(emptyList(), " ".pieces())
    }
}
