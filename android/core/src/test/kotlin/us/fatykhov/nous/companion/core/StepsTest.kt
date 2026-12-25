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
        for (case in listOf("steps.json", "step-failures.json").flatMap { Json.parseToJsonElement(File(RepoFiles.chatCases, it).readText()).jsonArray }.map { it.jsonObject }) {
            val name = case.getValue("name").jsonPrimitive.content
            val steps = Steps.of(case["steps"], at = 0)!!
            val lines = steps.items.map { listOf(it.words, Steps.time(it.seconds)) }
            val live = steps.items.last().running
            assertEquals(case.getValue("lines").jsonArray.map { line -> line.jsonArray.map { it.jsonPrimitive.content } },
                if (live) lines else lines + listOf(listOf("Thinking and writing", Steps.time(steps.rest))), name)
            if (live) assertEquals(case.getValue("time").jsonPrimitive.content, Steps.time(steps.seconds), name)
            else {
                assertEquals(case.getValue("summary").jsonPrimitive.content, steps.summary, name)
                assertEquals(case["failed"]?.jsonPrimitive?.content, steps.failed, name)
            }
        }
    }

    @Test fun a_step_that_did_not_work_is_named_by_its_label_and_several_are_counted() {
        fun failed(vararg labels: String) = Steps(9.0, listOf(Step("k", "Thought", "To begin", "done", 1.0, 1)) + labels.map { Step("k", it, "To find a cabin", "failed", 1.0, 1) }, 0)
        assertEquals("1 step did not work: Searched the web.", failed("Searched the web").failed); assertEquals(1, failed("x").firstFailed)
        assertEquals("1 step did not work: Read the last ten years.", failed("Read the last ten years.").failed, "one full stop, also for a label that has its own")
        assertEquals("Read a page. It did not work.", Step("k", "Read a page.", null, "failed", 1.0, 1).words)
        for (end in listOf("Is it open?", "Look!", "Thinking…")) { assertEquals("$end It did not work.", Step("k", end, null, "failed", 1.0, 1).words); assertEquals("1 step did not work: $end", failed(end).failed) }
        for (none in listOf("", "  ")) assertEquals("1 step did not work.", failed(none).failed)
        assertEquals("2 steps did not work.", failed("a", "b").failed); assertEquals(1, failed("a", "b").firstFailed)
        assertEquals(null, failed().failed); assertEquals(-1, failed().firstFailed)
    }

    @Test fun an_unknown_kind_and_state_are_a_plain_line() {
        val step = Steps.of(Json.parseToJsonElement("""{"seconds":3,"later":1,"items":[{"kind":"dance","label":"Danced","state":"resting","seconds":2}]}"""), at = 0)!!.items.single()
        assertEquals(Step("dance", "Danced", null, "resting", 2.0, 1), step)
        assertEquals("Danced", step.words)
        for (none in listOf("null", "7", "\" \"")) assertEquals("Danced. It did not work.", Steps.of(Json.parseToJsonElement("""{"seconds":3,"items":[{"kind":"dance","label":"Danced","state":"failed","failure":$none,"seconds":2}]}"""), at = 0)!!.items.single().words)
    }

    private fun reply(steps: String) = ChatMessage(7, "assistant", "app", "running", null, null, null, "", null, emptyList(), steps = Steps.of(Json.parseToJsonElement("""{"seconds":3,"items":[$steps]}"""), at = 0))
    private fun step(kind: String, views: String, detail: String = "null") = """{"kind":"$kind","label":"L","detail":$detail,"state":"done","seconds":2,"views":$views}"""

    @Test fun a_view_is_the_last_thing_that_was_used_with_all_its_pictures() {
        val browser = step("browser", """[{"run":"0123456789ab","count":2},{"run":"../up","count":1},{"run":"cd","count":1},7]""")
        Live.of(reply("$browser,${step("think", "[]")}"))!!.run {
            assertEquals("Nous's browser", title); assertEquals(1.6f, ratio)
            assertEquals(listOf(Sight("0123456789ab", 1, false), Sight("0123456789ab", 2, false), Sight("cd", 1, false)), sights)
        }
        Live.of(reply("$browser,${step("service", """[{"run":"screen-1","count":0,"source":"computer"}]""", "\"Opens the mail\"")}"))!!.run {
            assertEquals("Nous's computer", title); assertEquals(16 / 9f, ratio); assertEquals(emptyList(), sights); assertEquals("Opens the mail", reason)
        }
        assertEquals(1.25f, Live.of(reply(step("service", """[{"run":"screen-1","count":1,"source":"computer","width":1500,"height":1200}]""")))!!.ratio)
        assertEquals(null, Live.of(reply(step("service", "[]"))))
    }

    @Test fun of_a_very_long_run_the_newest_pictures_are_offered() {
        val sights = Live.of(reply(step("browser", "[{\"run\":\"ab\",\"count\":${Int.MAX_VALUE}}]")))!!.sights
        assertEquals(200, sights.size); assertEquals(Int.MAX_VALUE, sights.last().n)
        assertEquals((1..200).toList(), Live.of(reply(step("browser", "[{\"run\":\"ab\",\"count\":200}]")))!!.sights.map { it.n })
    }
}
