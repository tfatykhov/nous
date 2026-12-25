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
import kotlin.test.assertNull
import kotlin.test.assertTrue

class RangeStripTest {
    private val shared = Json.parseToJsonElement(File(RepoFiles.root, "tests/fixtures/a2ui/range-strip.json").readText()).jsonObject
    private val field = shared["field"]!!.jsonPrimitive.content
    private fun cases(key: String) = shared[key]!!.jsonArray.map { it.jsonObject }.also { assertTrue(it.isNotEmpty()) }
    private fun JsonObject.name() = this["name"]!!.jsonPrimitive.content

    @Test fun the_shared_cases_stand_where_the_web_draws_them() {
        for (case in cases("strips")) {
            val strip = RangeStrip.of(case["row"]!!.jsonObject[field])!!
            for ((key, got) in listOf("from" to strip.from, "to" to strip.to, "dot" to strip.dot)) assertEquals(case[key]!!.jsonPrimitive.double, got, 0.0006, "${case.name()}: $key")
            assertEquals(case["tone"]!!.jsonPrimitive.content, strip.tone.key, case.name())
        }
    }

    @Test fun numbers_that_make_no_strip_draw_none() {
        for (case in cases("no_strip")) assertNull(RangeStrip.of(case["row"]!!.jsonObject[field]), case.name())
    }
}
