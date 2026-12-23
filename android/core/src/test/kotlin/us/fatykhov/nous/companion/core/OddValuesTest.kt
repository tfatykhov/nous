package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFailsWith
import kotlin.test.assertFalse
import kotlin.test.assertTrue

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

    @Test fun aTextFarLongerThanAnyFigureIsProse() {
        assertTrue(Figure.isFigureValue("1".repeat(200)))
        for (long in listOf("1", "W", "1 h ")) assertFalse(Figure.isFigureValue(long.repeat(12_000)), long)
    }

    @Test fun aTextThatContainsItselfEndsAtOnce() {
        val model = j("""{"once":"${'$'}{formatString(value: /once)}","twice":"${'$'}{formatString(value: /twice)} ${'$'}{formatString(value: /twice)}"}""")
        for (text in listOf("\${formatString(value: /once)}", "\${formatString(value: /twice)}", "\${".repeat(10_000) + "/once" + "}".repeat(10_000)))
            assertFailsWith<IllegalStateException>(text.take(40)) { Functions().formatString(text, EvalContext(model)) }
    }

    @Test fun aTextThatDoublesAtEachStepEndsSoon() {
        for (end in listOf("", "x", "x".repeat(20_000))) {
            val chain = (0 until 30).associate { "t$it" to JsonPrimitive("\${formatString(value: /t${it + 1})}".repeat(2)) } + ("t30" to JsonPrimitive(end))
            assertFailsWith<IllegalStateException>("${end.length} letters") { Functions().formatString("\${formatString(value: /t0)}", EvalContext(JsonObject(chain))) }
        }
    }

    @Test fun textsWithinTextsAreFilledIn() {
        val chain = (0 until 50).associate { "t$it" to JsonPrimitive("\${formatString(value: /t${it + 1})}") } + ("t50" to JsonPrimitive("end"))
        assertEquals("end, end", Functions().formatString("\${formatString(value: /t0)}, \${formatString(value: /t0)}", EvalContext(JsonObject(chain))))
    }

    @Test fun aLongTextUsedTwiceIsFilledIn() {
        val long = "x".repeat(40_000)   // a whole card has at most 48,000
        assertEquals("$long $long", Functions().formatString("\${/t} \${/t}", EvalContext(JsonObject(mapOf("t" to JsonPrimitive(long))))))
    }

    @Test fun anIndexFarPastTheEndLeavesTheListAsItIs() {
        val model = j("""{"rows":["a"]}""")
        for (far in listOf("2000000000", "99999999999999999999")) {
            assertEquals(model, Pointer.set(model, "/rows/$far", JsonPrimitive("x")))
            assertEquals(model, Pointer.set(model, "/rows/$far/name", JsonPrimitive("x")))
        }
        assertEquals(j("""{"rows":["a",null,null,"x"]}"""), Pointer.set(model, "/rows/3", JsonPrimitive("x")))
    }
}
