package us.fatykhov.nous.companion

import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.SemanticsNodeInteractionsProvider
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.SurfaceStore
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Tags
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.catalog.Registry
import java.io.File

private val INTERNAL_NAME = Regex("""[a-z]\S*|[a-z-]+:\S.*""")

/**
 * Spoken names that look like code: one word that starts in lower case ("stamp", "skipPrevious", "tab:0"),
 * or a kind with more behind it ("nous-placeholder:waiting for title").
 */
internal fun SemanticsNodeInteractionsProvider.internalNames(): List<String> =
    onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.ContentDescription), useUnmergedTree = true).fetchSemanticsNodes()
        .flatMap { it.config[SemanticsProperties.ContentDescription] }.filter { INTERNAL_NAME.matches(it) }

/**
 * Spec §10.3/§10.4: the conformance examples that use ONLY ported components
 * must render with no fallback and no placeholder node, and their literal
 * strings must reach the semantics tree (the expected text is derived from
 * the fixture, not written by the renderer's author).
 */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class RenderFixturesTest {
    @get:Rule val rule = createComposeRule()

    private val root = File(System.getProperty("nous.repoRoot") ?: "../..").canonicalFile
    private val json = Json { ignoreUnknownKeys = true }

    private fun fallbackNodes() = rule.onAllNodes(SemanticsMatcher("fallback/placeholder") { n ->
        val tag = n.config.getOrNull(SemanticsProperties.TestTag) ?: ""
        tag.startsWith(Tags.FALLBACK) || tag.startsWith(Tags.PLACEHOLDER)
    }, useUnmergedTree = true)

    /** A name or a text. The name of a tick box, or of the row around it, may be empty: a card can leave out the label, and then only the state is heard. */
    private val hasWords = SemanticsMatcher("has words") { n ->
        val c = n.config
        val said: List<CharSequence> = c.getOrNull(SemanticsProperties.ContentDescription).orEmpty() +
            c.getOrNull(SemanticsProperties.Text).orEmpty() + listOfNotNull(c.getOrNull(SemanticsProperties.EditableText))
        said.any { it.isNotBlank() } || (n.children + n).any { SemanticsProperties.ToggleableState in it.config && SemanticsProperties.ContentDescription in it.config }
    }

    /** Draws every example that uses only ported components, one after the other. */
    private fun forEachExample(check: (f: File, store: SurfaceStore, id: String) -> Unit) {
        val files = File(root, "tests/fixtures/a2ui/examples").listFiles { f -> f.extension == "json" }!!.sortedBy { it.name }
        var checked = 0
        // setContent may run once per rule: the host is a state slot the loop swaps, so every fixture recomposes into one tree.
        val current = androidx.compose.runtime.mutableStateOf<SurfaceHost?>(null)
        rule.setContent {
            val h = current.value
            if (h != null) NousThemed(Themes.nousDefault) { CompositionLocalProvider(LocalSurfaceHost provides h) { Render("root", null, 0, emptyList()) } }
        }
        for (f in files) {
            val doc = json.parseToJsonElement(f.readText()).jsonObject
            val store = SurfaceStore()
            doc["messages"]!!.jsonArray.forEachIndexed { i, m -> store.apply((i + 1).toLong(), m.jsonObject) }
            val id = store.surfaces.keys.first()
            val comps = store.surfaces[id]!!.components.values.mapNotNull { it["component"]?.let { c -> (c as? kotlinx.serialization.json.JsonPrimitive)?.content } }
            if (!comps.all { it in Registry.names }) continue   // PR 4/5 vocabulary: skipped, not hidden
            checked += 1
            val graph = AppGraph(ApplicationProvider.getApplicationContext())
            graph.store.apply(null, json.parseToJsonElement(f.readText()).jsonObject["messages"]!!.jsonArray[0].jsonObject)
            doc["messages"]!!.jsonArray.forEachIndexed { i, m -> graph.store.apply((i + 1).toLong(), m.jsonObject) }
            rule.runOnIdle { current.value = SurfaceHost(graph, id) }
            rule.waitForIdle()
            check(f, store, id)
        }
        assertTrue("no fixture used only ported components — the sweep proved nothing", checked >= 10)
    }

    @Test fun no_internal_name_is_spoken() = forEachExample { f, _, _ ->
        assertEquals("${f.name}: internal names", emptyList<String>(), rule.internalNames())
        // With the names gone, everything that can be pressed still has something to say.
        // A link in a text has no words of its own: TalkBack gets it with the text, not as a part.
        val linkInText = SemanticsMatcher.keyIsDefined(SemanticsProperties.LinkTestMarker)
        assertEquals("${f.name}: controls without a word", 0, rule.onAllNodes(hasClickAction() and !hasWords and !linkInText).fetchSemanticsNodes().size)
    }

    /** A part that speaks by itself has no words until something happens. A value, a row or a chart never speaks. */
    @Test fun a_card_says_nothing_by_itself() = forEachExample { f, _, _ ->
        val speaking = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion), useUnmergedTree = true).fetchSemanticsNodes()
        assertEquals("${f.name}: spoken without a cause", emptyList<CharSequence>(), speaking.flatMap { n ->
            n.config.getOrNull(SemanticsProperties.ContentDescription).orEmpty() + n.config.getOrNull(SemanticsProperties.Text).orEmpty()
        }.filter { it.isNotEmpty() })
    }

    @Test fun portedOnlyExamplesRenderCleanly() {
        forEachExample { f, store, id ->
            assertEquals("${f.name}: fallback/placeholder nodes", 0, fallbackNodes().fetchSemanticsNodes().size)
            // Every literal Text `text` prop REACHABLE FROM ROOT must be visible. updateComponents merges by
            // id and never deletes (R7), so an incremental fixture (31) leaves replaced placeholders as
            // orphans the web never renders either.
            val surface = store.surfaces[id]!!
            val reachable = HashSet<String>()
            val walker = us.fatykhov.nous.companion.core.Walker(Registry.names)
            fun visit(cid: String, scope: us.fatykhov.nous.companion.core.Scope?) {
                if (!reachable.add(cid)) return
                val comp = surface.components[cid] ?: return
                val kind = (comp["component"] as? kotlinx.serialization.json.JsonPrimitive)?.content
                for (key in walker.CHILD_KEYS) {
                    // A Modal's `content` is composed only once opened (web: `{#if isOpen}`), so it is not visible text.
                    if (kind == "Modal" && key == "content") continue
                    val v = comp[key] ?: continue
                    val kids = when (key) {
                        "children" -> walker.children(surface, v, scope)
                        "tabs" -> (v as? kotlinx.serialization.json.JsonArray)?.mapNotNull { (it as? kotlinx.serialization.json.JsonObject)?.get("child")?.let { c -> (c as? kotlinx.serialization.json.JsonPrimitive)?.content } }?.map { us.fatykhov.nous.companion.core.Child.Static(it) } ?: emptyList()
                        else -> ((v as? kotlinx.serialization.json.JsonPrimitive)?.takeIf { it.isString }?.content)?.let { listOf(us.fatykhov.nous.companion.core.Child.Static(it)) } ?: emptyList()
                    }
                    for (k in kids) when (k) {
                        is us.fatykhov.nous.companion.core.Child.Static -> visit(k.componentId, scope)
                        is us.fatykhov.nous.companion.core.Child.Template -> visit(k.componentId, k.scope)
                        is us.fatykhov.nous.companion.core.Child.Omitted -> {}
                    }
                }
            }
            visit("root", null)
            for ((cid, c) in surface.components) {
                if (cid !in reachable) continue
                if ((c["component"] as? kotlinx.serialization.json.JsonPrimitive)?.content != "Text") continue
                val lit = (c["text"] as? kotlinx.serialization.json.JsonPrimitive)?.takeIf { it.isString }?.content ?: continue
                // Markdown-lite markers are consumed by the renderer (heading `#`, list `-`/`*`/`+`/`1.`), so strip them
                // like Markdown.parse does before probing; skip interpolations and inline markup entirely.
                val probe = lit.lineSequence().first().trim()
                    .replace(Regex("""^#{1,6}\s+"""), "").replace(Regex("""^([-*+]|\d+[.)])\s+"""), "").trim()
                    .takeIf { it.isNotEmpty() && !it.contains('$') && !it.contains('*') && !it.contains('`') && !it.contains('[') } ?: continue
                // At least one: a fixture may legitimately repeat a literal (00_incremental has four "Book now" buttons).
                assertTrue("${f.name}: text '$probe' not rendered",
                    rule.onAllNodesWithText(probe, substring = true, useUnmergedTree = true).fetchSemanticsNodes().isNotEmpty())
            }
        }
    }
}
