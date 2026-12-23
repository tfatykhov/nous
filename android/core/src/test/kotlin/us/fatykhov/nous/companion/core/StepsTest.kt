package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.io.File
import kotlin.test.Test
import kotlin.test.assertEquals

class StepsTest {
    @Test fun words_and_times_are_those_of_the_shared_cases() {
        for (case in Json.parseToJsonElement(File(RepoFiles.chatCases, "steps.json").readText()).jsonArray.map { it.jsonObject }) {
            val name = case.getValue("name").jsonPrimitive.content
            val steps = Steps.of(case["steps"], at = 0)!!
            val lines = steps.items.map { listOf(it.words, Steps.time(it.seconds)) }
            val live = steps.items.last().running
            assertEquals(case.getValue("lines").jsonArray.map { line -> line.jsonArray.map { it.jsonPrimitive.content } },
                if (live) lines else lines + listOf(listOf("Thinking and writing", Steps.time(steps.rest))), name)
            if (live) assertEquals(case.getValue("time").jsonPrimitive.content, Steps.time(steps.seconds), name)
            else assertEquals(case.getValue("summary").jsonPrimitive.content, steps.summary, name)
        }
    }

    @Test fun an_unknown_kind_and_state_are_a_plain_line() {
        val step = Steps.of(Json.parseToJsonElement("""{"seconds":3,"later":1,"items":[{"kind":"dance","label":"Danced","state":"resting","seconds":2}]}"""), at = 0)!!.items.single()
        assertEquals(Step("dance", "Danced", null, "resting", 2.0, 1), step)
        assertEquals("Danced", step.words)
    }
}
