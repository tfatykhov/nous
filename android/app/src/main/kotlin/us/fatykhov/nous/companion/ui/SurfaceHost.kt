package us.fatykhov.nous.companion.ui

import androidx.compose.runtime.Composable
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.runtime.structuralEqualityPolicy
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import us.fatykhov.nous.companion.core.EvalContext
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Scope
import us.fatykhov.nous.companion.core.SurfaceState
import us.fatykhov.nous.companion.core.SurfaceStore
import us.fatykhov.nous.companion.core.SyncEngine
import us.fatykhov.nous.companion.data.AppGraph
import java.time.ZoneId

/** Everything a renderer needs, provided once per surface. */
class SurfaceHost(val graph: AppGraph, val surfaceId: String) {
    val store: SurfaceStore get() = graph.store
    val engine: SyncEngine get() = graph.engine
    val functions: Functions get() = graph.functions
    val surface: SurfaceState? get() = store.surfaces[surfaceId]
    fun ctx(scope: Scope?, pressed: Boolean = false) = EvalContext(surface?.dataModel ?: JsonObject(emptyMap()), scope, pressed)
    /** A value at this moment. Parts use the function below. */
    fun resolve(v: JsonElement?, scope: Scope?, pressed: Boolean): JsonElement? = try { functions.resolveDynamic(v, ctx(scope, pressed)) } catch (_: Exception) { null }
    /** A value that a part shows. Only an object can be a path or a function; anything else is the value itself. */
    @Composable fun resolve(v: JsonElement?, scope: Scope?): JsonElement? = if (v !is JsonObject) v else rememberShown(this, v, scope) { resolve(v, scope, pressed = false) }
    @Composable fun text(v: JsonElement?, scope: Scope?): String = Functions.toDisplayString(resolve(v, scope))
}

/** The phone's zone. When it changes, everything on the screen is drawn again: the times there were written for the old one. */
val LocalZone = staticCompositionLocalOf<ZoneId> { ZoneId.systemDefault() }

/**
 * What a part takes from the store. [read] runs with every change of the store, but the part is drawn again only when the
 * result differs. Two objects whose keys only change their order count as equal.
 */
@Composable
fun <T> rememberShown(vararg keys: Any?, read: () -> T): T = remember(*keys, LocalZone.current) { derivedStateOf(structuralEqualityPolicy(), read) }.value

val LocalSurfaceHost = compositionLocalOf<SurfaceHost> { error("no SurfaceHost") }
