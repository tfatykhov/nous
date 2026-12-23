package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.double
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class ChatChartTest {
    private fun json(text: String) = Json.parseToJsonElement(text).jsonObject
    private fun of(text: String) = ChatChart.of(json(text))
    private fun line(values: String) = """{"kind":"line","title":"T","unit":"","labels":["A","B"],"series":[{"name":"N","values":$values}]}"""

    @Test fun the_shared_cases_are_read_as_the_server_writes_them() {
        val cases = Json.parseToJsonElement(File(RepoFiles.chatCases, "charts.json").readText()).jsonArray.map { it.jsonObject }
            .filter { (it["part"] as? JsonObject)?.get("type")?.stringOrNull == "chart" }
        assertTrue(cases.size >= 10)
        for (case in cases) {
            val name = case.getValue("name").jsonPrimitive.content
            val chart = ChatChart.of(case.getValue("part").jsonObject.getValue("chart").jsonObject)!!
            assertEquals(case.getValue("sentence").jsonPrimitive.content, chart.sentence, name)
            assertEquals(Markdown.parse(case.getValue("table").jsonPrimitive.content, tables = true).last(), chart.numbers, name)
            val axis = case.getValue("axis").jsonArray.map { it.jsonPrimitive.double }
            if (chart is ChatChart.Plot) {
                assertEquals(axis.isNotEmpty(), chart.drawable, name)
                val values = chart.series.flatMap { it.values }.filterNotNull()
                if (chart.drawable) assertEquals(axis, Chart.axis(if (chart.bars) values + 0.0 else values).map { it.toDouble() }, name)
            }
        }
    }

    @Test fun what_cannot_be_read_is_no_chart() {
        for (bad in listOf("{}", """{"kind":"pie","title":"T"}""", """{"kind":"line","title":"T"}""", line("[1]"), line("[1,[2]]"),
            """{"kind":"bar","title":"T","unit":"","labels":["A"],"series":[]}""")) assertNull(of(bad), bad)
    }

    @Test fun a_chart_has_at_most_four_lines() {
        fun lines(n: Int) = of("""{"kind":"line","title":"T","unit":"","labels":["A"],"series":[${List(n) { """{"name":"N$it","values":[$it]}""" }.joinToString()}]}""")
        assertEquals(4, (lines(4) as ChatChart.Plot).series.size)
        assertNull(lines(5))
    }

    @Test fun numbers_without_an_end_or_too_far_apart_are_not_drawn() {
        assertEquals(listOf(1.0, null), (of(line("[1,1e999]")) as ChatChart.Plot).series[0].values)
        val far = of(line("[1e308,-1e308]"))!!
        assertFalse(far.drawable)
        assertEquals(2, far.numbers.cells.size)
    }

    @Test fun only_a_whole_date_becomes_a_day() {
        assertEquals("Dec 9", ChatChart.day("2026-12-09"))
        for (label in listOf("2026-13-09", "Week 12-26", "2026-12", "")) assertEquals(label, ChatChart.day(label))
    }
}
