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
