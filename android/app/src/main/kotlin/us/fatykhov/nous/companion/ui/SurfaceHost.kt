package us.fatykhov.nous.companion.ui

import androidx.compose.runtime.compositionLocalOf
import kotlinx.serialization.json.JsonElement
import us.fatykhov.nous.companion.core.EvalContext
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Scope
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.core.SurfaceStore
import us.fatykhov.nous.companion.core.SyncEngine
import us.fatykhov.nous.companion.data.AppGraph

/** Everything a renderer needs, provided once per surface. */
class SurfaceHost(val graph: AppGraph, val surfaceId: String) {
    val store: SurfaceStore get() = graph.store
    val engine: SyncEngine get() = graph.engine
    val functions: Functions get() = graph.functions
    val surface: SurfaceState? get() = store.surfaces[surfaceId]
    fun ctx(scope: Scope?, pressed: Boolean = false) = EvalContext(surface?.dataModel ?: kotlinx.serialization.json.JsonObject(emptyMap()), scope, pressed)
    fun resolve(v: JsonElement?, scope: Scope?, pressed: Boolean = false): JsonElement? = try { functions.resolveDynamic(v, ctx(scope, pressed)) } catch (_: Exception) { null }
    fun text(v: JsonElement?, scope: Scope?): String = Functions.toDisplayString(resolve(v, scope))
}

val LocalSurfaceHost = compositionLocalOf<SurfaceHost> { error("no SurfaceHost") }
