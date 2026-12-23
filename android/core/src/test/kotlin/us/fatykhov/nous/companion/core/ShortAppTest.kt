package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

class ShortAppTest {
    private val figures = """{"id":"figures","component":"StatRow","children":[]}"""
    private fun section(id: String, more: String = "") = """{"id":"$id","component":"Section"$more}"""

    /** An app with a header and a footer; [root] is what its root says beside its id. */
    private fun app(root: String, vararg parts: String): SurfaceState {
        val all = listOf("""{"id":"root",$root}""", """{"id":"header","component":"AppHeader"}""", """{"id":"footer","component":"AppFooter"}""") + parts
        val store = SurfaceStore()
        store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"a","catalogId":"c","components":[${all.joinToString()}]}}""").jsonObject)
        return store.surfaces.getValue("a")
    }

    private fun column(vararg ids: String) = """"component":"Column","children":[${ids.joinToString { "\"$it\"" }}]"""

    @Test fun the_parts_stand_between_the_header_and_the_footer() {
        val a = app(column("header", "figures", "one", "two", "footer"), figures, section("one"), section("two"))
        assertEquals(listOf("header", "figures", "one", "two", "footer"), appChildren(a))
        assertEquals(listOf("header", "footer"), appChildren(app(column("header", "footer"))))
    }

    @Test fun a_part_that_is_not_here_yet_counts() {
        assertEquals(listOf("header", "later", "footer"), appChildren(app(column("header", "later", "footer"))))
    }

    @Test fun an_app_with_any_other_root_is_not_taken_apart() {
        val one = section("one")
        for (root in listOf(
            column(), column("header"), column("one", "footer"), column("header", "one"), column("gone", "footer"),
            """"component":"Row","children":["header","one","footer"]""",
            """"component":"Column"""",
            """"component":"Column","children":{"componentId":"one","path":"/rows"}""",
            """"component":"Column","children":["header",{"id":"one"},"footer"]""",
        )) assertNull(appChildren(app(root, one)), root)
        assertNull(appChildren(app(column("header", "footer")).copy(components = emptyMap())))
    }

    @Test fun the_figures_are_from_nous_when_every_section_says_so() {
        val own = ""","provenance":"model""""
        val whole = column("header", "figures", "one", "two", "footer")
        assertTrue(Shell.onlyModelFigures(app(whole, figures, section("one", own), section("two", own))))
        assertFalse(Shell.onlyModelFigures(app(whole, figures, section("one", own), section("two"))))
        assertFalse(Shell.onlyModelFigures(app(whole, figures, section("one", own), section("two", ""","provenance":"tool""""))))
        assertFalse(Shell.onlyModelFigures(app(column("header", "figures", "footer"), figures)), "no section, nothing said")
        // An app that was rebuilt keeps the sections it no longer shows.
        assertTrue(Shell.onlyModelFigures(app(column("header", "one", "footer"), section("one", own), section("old"))))
    }
}
