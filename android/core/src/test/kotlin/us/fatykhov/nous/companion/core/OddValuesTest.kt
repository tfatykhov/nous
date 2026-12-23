package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlin.test.Test
import kotlin.test.assertEquals

/** What the app makes of values that no card should have. The app's test of the same name draws them. */
class OddValuesTest {
    private fun j(s: String): JsonElement = Json.parseToJsonElement(s)

    @Test fun aSliderLimitBeyondFloatCountsAsLeftOut() {
        fun limits(props: String) = Inputs.sliderSpec(j(props) as JsonObject).let { it.min to it.max }
        assertEquals(0.0 to 100.0, limits("""{"min":1e308}"""))
        assertEquals(0.0 to 10.0, limits("""{"min":-1e308,"max":10}"""))
        assertEquals(5.0 to 100.0, limits("""{"min":5,"max":1234567890123456789012345678901234567890.5}"""))
        assertEquals(0.0 to 100.0, limits("""{"min":NaN,"max":Infinity}"""))
        assertEquals(-1e12 to 1e12, limits("""{"min":-1e12,"max":1e12}"""))
    }

    @Test fun aGraphStaysWithinTheSizeThatCanBeLaidOut() {
        val nodes = List(5_000) { DagNode("n$it", null, null) }
        assertEquals(30_000.0, Graphs.dagLayout(nodes, emptyList()).height)
        assertEquals(30_000.0, Graphs.dagLayout(nodes, nodes.zipWithNext { a, b -> DagEdge(a.name, b.name) }).width)
    }
}
