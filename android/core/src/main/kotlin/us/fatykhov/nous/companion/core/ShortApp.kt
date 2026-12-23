package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonArray

private fun SurfaceState.kindOfPart(id: String): String? = components[id]?.get("component")?.stringOrNull

/**
 * The ids in an app's root as `nous/a2ui/grammar.py` builds it: the header first, the footer last, its parts between
 * them. Null when the root is anything else.
 */
fun appChildren(app: SurfaceState): List<String>? {
    val root = app.components["root"]?.takeIf { it["component"]?.stringOrNull == "Column" } ?: return null
    val ids = (root["children"] as? JsonArray)?.map { it.stringOrNull ?: return null } ?: return null
    return ids.takeIf { it.size >= 2 && app.kindOfPart(it.first()) == "AppHeader" && app.kindOfPart(it.last()) == "AppFooter" }
}

/** Whether Nous wrote the figures of every section itself, so that one line can say it for the whole app. */
fun figuresFromNous(app: SurfaceState): Boolean {
    // Through the root: a rebuilt app keeps the sections it no longer shows.
    val sections = appChildren(app).orEmpty().filter { app.kindOfPart(it) == "Section" }
    return sections.isNotEmpty() && sections.all { app.components[it]?.get("provenance")?.stringOrNull == "model" }
}
