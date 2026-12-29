package us.fatykhov.nous.companion

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.layout.layout
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.test.ComposeUiTest
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.hasAnyDescendant
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.isRoot
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.test.runComposeUiTest
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Pointer
import us.fatykhov.nous.companion.core.SurfaceStore
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.InboxScreen
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import java.io.File

private const val CHECKS = """"checks":[{"condition":{"path":"/ok"},"message":"Not yet."}]"""
private const val CUT = """{"_truncated":true,"omitted":3}"""   // how the server says that a list was shortened
private const val META = """{"meta":{"composedAt":"2026-12-22T10:00:00Z","actionError":"It failed.","pendingAction":{"id":"act","label":"Do it","at":"2026-12-22T10:00:00Z","timeout_s":1000000000,"subtask_id":"t"}}}"""
private const val SERIES = """{"series":{"kind":"series","unit":"%","points":[{"t":"2026-12-20","v":1,"w":3},{"t":"2026-12-21","v":-2},{"t":"2026-12-22","v":3}],"meta":{"reason":"r","downsampled_from":9,"focus_from":"2026-12-21"}}}"""
/** The parts inside a part. "row" and "field" are drawn once for each entry of a list. The last four are an app. */
private const val OTHERS = """[{"id":"first","component":"Text","text":"First"},{"id":"second","component":"Text","text":"Second"},{"id":"open","component":"Text","text":"Open"},{"id":"detail","component":"Text","text":{"path":"/detail"}},{"id":"row","component":"Text","text":{"path":"name"}},{"id":"field","component":"TextField","value":{"path":"name"}},{"id":"root","component":"Column","children":["head","body","foot"]},{"id":"head","component":"AppHeader"},{"id":"body","component":"Section","child":"first"},{"id":"foot","component":"AppFooter"}]"""
/** These parts take their place in the app, which is shown in the list of cards and opened: both screens read more of an app than its parts show. */
private val IN_APP = mapOf("AppHeader" to "head", "Section" to "body", "AppFooter" to "foot")

/** Whatever value arrives while a card is open, the app stays open. Every kind of part gets every odd value in every place, in its data and in its own properties. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w320dp-h470dp-xxhdpi")   // as sharp as a phone: the largest size that Compose can lay out counts in pixels
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@OptIn(ExperimentalTestApi::class)
class OddValuesTest {
    @Test fun no_part_crashes_whatever_value_arrives() {
        val took = mutableMapOf<String, Long>()
        report(samples.flatMap { (name, sample) ->
            val start = System.nanoTime()
            val everywhere = places(sample); val odd = valuesFor(name)
            // On the first card alone: more lines in every text than fit into the 262,142 pixels that Compose can lay out, and a horizontal list, where the width has no end.
            val more = mapOf("5,200 lines" to withTexts(sample, JsonPrimitive("W\n".repeat(5_200))), "in a horizontal list" to JsonObject(sample + ("list" to JsonPrimitive(true))))
                .map { (label, card) -> label to everywhere.indices.map { if (it == 0) card else sample } }
            crashes(name, sample, odd.map { (label, value) -> label to everywhere.map { changed(sample, it, value) } } + more).flatMap { (label, why) ->
                // Which place was it? Each one alone, on one card.
                val alone = if (label in odd) crashes(name, sample, everywhere.map { it to listOf(changed(sample, it, odd[label])) }) else emptyList()
                alone.map { (place, e) -> "$name $place = $label: ${told(e)}" }.ifEmpty { listOf("$name, all places = $label: ${told(why)}") }
            }.also { took[name] = (System.nanoTime() - start) / 1_000_000 }
        }, "Milliseconds: $took")
    }

    /** The store takes a message before anything is drawn. If it throws, the app loses its connection, and again with every new try. */
    @Test fun the_store_takes_every_value() = report(samples.flatMap { (name, sample) ->
        valuesFor(name).flatMap { (label, value) -> places(sample).mapNotNull { place ->
            val store = SurfaceStore()
            try { (listOf(opening("s")) + messages(name, "s", changed(sample, place, value))).forEach { store.apply(null, json(it)) }; null }
            catch (e: Throwable) { "$name $place = $label: ${told(e)}" }
        } }
    })

    /** The first test is worth nothing if a crash goes unnoticed, so here it happens on purpose. The last screen shows that the next one is clean. */
    @Test fun a_crash_is_noticed_wherever_it_happens() {
        for (where in listOf("composing", "placing", "drawing", "drawing in a dialog", "nowhere")) {
            var now by mutableStateOf(false)
            fun here(place: String) { if (now && place == where) error(where) }
            val crash = firstCrash(3, {
                Column(Modifier.fillMaxSize().background(Color.White).verticalScroll(rememberScrollState())) {
                    Spacer(Modifier.height(1000.dp))   // below the edge of the window, like most of the cards
                    here("composing")
                    Box(Modifier.size(9.dp).layout { measurable, constraints ->
                        here("placing")
                        val box = measurable.measure(constraints)
                        layout(box.width, box.height) { box.place(0, 0) }
                    }.drawBehind { here("drawing") })
                    Dialog(onDismissRequest = {}) { Box(Modifier.size(9.dp).background(Color.White).drawBehind { here("drawing in a dialog") }) }
                }
            }) { i -> runOnIdle { now = i == 1 } }
            assertEquals(where, if (where == "nowhere") null else 1 to where, crash?.let { (step, e) -> step to e.message })
        }
    }

    @Test fun every_property_has_a_sample() {
        val list = json(File(System.getProperty("nous.repoRoot") ?: "../..", "android/catalog-coverage.json").readText())
        val read = listOf("basic", "nous_core").flatMap { list[it]!!.jsonObject.entries }.filter { it.value.jsonObject["status"]!!.jsonPrimitive.content == "ported" }
            .associate { (part, entry) -> part to entry.jsonObject["props"]!!.jsonObject.filterValues { it.jsonPrimitive.content.startsWith("handled") }.keys }
        assertEquals(read, samples.entries.groupBy({ it.key.substringBefore(' ') }, { it.value["part"]!!.jsonObject.keys }).mapValues { it.value.flatten().toSet() })
    }

    /** Opens the harmless card, as often as a step has cards, and lets one step after another arrive. A crash ruins the screen, so the steps after it go to a new one. */
    private fun crashes(name: String, harmless: JsonObject, steps: List<Pair<String, List<JsonObject>>>): List<Pair<String, Throwable>> {
        if (steps.isEmpty()) return emptyList()
        val count = steps[0].second.size
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        // As in SyncEngine.cycle: a message that the store cannot take ends the connection, and the card stays on the screen.
        fun receive(message: String) { try { graph.store.apply(null, json(message)) } catch (_: Exception) { graph.store.connection = Connection.ERROR } }
        val (at, why) = firstCrash(steps.size + 1, { Cards(graph, name, count) }) { i ->
            val cards = if (i == 0) List(count) { harmless } else steps[i - 1].second
            runOnIdle {
                graph.store.connection = Connection.LIVE
                if (i == 0) repeat(count) { receive(opening(idOf(it))) }
                cards.forEachIndexed { n, card -> messages(name, idOf(n), card).forEach(::receive) }
            }
            if (i == 0 && name == "Modal") repeat(count) { onAllNodesWithText("Open")[it].performSemanticsAction(SemanticsActions.OnClick) }   // the dialog of every card
        } ?: return emptyList()
        if (at == 0) return listOf("the harmless card" to why)
        return listOf(steps[at - 1].first to why) + crashes(name, harmless, steps.drop(at))
    }

    /** Opens a screen, takes the steps in turn and draws after each. Returns the number of the step that crashed, and why. */
    private fun firstCrash(steps: Int, content: @Composable () -> Unit, step: ComposeUiTest.(Int) -> Unit): Pair<Int, Throwable>? {
        var crash: Pair<Int, Throwable>? = null
        try {
            runComposeUiTest {
                for (i in 0 until steps) try { if (i == 0) setContent(content); step(i); draw() } catch (e: Throwable) { crash = i to e; break }
            }
        } catch (e: Throwable) { if (crash == null) crash = steps - 1 to e }   // a ruined screen does not close cleanly, that is no second crash
        return crash
    }

    /** Robolectric draws only when a picture is taken. A dialog has a window and so a picture of its own. */
    private fun ComposeUiTest.draw() {
        val windows = onAllNodes(isDialog() or (isRoot() and !hasAnyDescendant(isDialog())))
        repeat(windows.fetchSemanticsNodes().size) { windows[it].captureToImage().asAndroidBitmap().recycle() }
        waitForIdle()   // throws what went wrong while drawing
    }

    @Composable private fun Cards(graph: AppGraph, name: String, count: Int) = NousThemed(Themes.nousDefault) {
        Column(Modifier.fillMaxSize().background(LocalNousTheme.current.bg).verticalScroll(rememberScrollState()).padding(16.dp)) {
            if (name in IN_APP) Box(Modifier.height(400.dp)) { InboxScreen(graph) {} }
            repeat(count) { n ->
                if (name in IN_APP) Box(Modifier.height(400.dp)) { SurfaceScreen(graph, idOf(n)) {} }
                else CompositionLocalProvider(LocalSurfaceHost provides remember { SurfaceHost(graph, idOf(n)) }) { Render("root", null, 0, emptyList()) }
            }
        }
    }

    private fun idOf(card: Int) = "nous:chat:micro_app:$card"
    private fun opening(id: String) = """{"createSurface":{"surfaceId":"$id","catalogId":"c","dataModel":{},"components":$OTHERS}}"""
    private fun messages(name: String, id: String, card: JsonObject): List<String> {
        val inList = "list" in card
        val part = (card["part"] as? JsonObject).orEmpty() + mapOf("id" to JsonPrimitive(if (inList) "inside" else IN_APP[name] ?: "root"), "component" to JsonPrimitive(name.substringBefore(' ')))
        val list = if (inList) """,{"id":"root","component":"List","direction":"horizontal","children":["inside"]}""" else ""
        return listOf("""{"updateDataModel":{"surfaceId":"$id","path":"/","value":${card["data"]}}}""", """{"updateComponents":{"surfaceId":"$id","components":[${JsonObject(part)}$list]}}""")
    }
    private fun changed(sample: JsonObject, place: String, value: JsonElement?) = Pointer.set(sample, place, value) as JsonObject
    /** The same card with [text] for every text in its data. */
    private fun withTexts(card: JsonObject, text: JsonPrimitive): JsonObject {
        fun of(e: JsonElement): JsonElement = when {
            e is JsonObject -> JsonObject(e.mapValues { of(it.value) })
            e is JsonArray -> JsonArray(e.map(::of))
            else -> if ((e as JsonPrimitive).isString) text else e
        }
        return JsonObject(card + ("data" to of(card["data"]!!)))
    }
    /** Every place in the sample, nested ones too. A path {"path":"/x"} is one place: what it leads to stands in the data. */
    private fun places(e: JsonElement, at: String = ""): List<String> = when {
        e is JsonObject && e.keys != setOf("path") -> e.flatMap { (k, v) -> listOf("$at/$k") + places(v, "$at/$k") }
        e is JsonArray -> e.flatMapIndexed { i, v -> listOf("$at/$i") + places(v, "$at/$i") }
        else -> emptyList()
    }
    /** What went wrong, and the first line of the app's own code on the way there. */
    private fun told(e: Throwable): String {
        val at = e.stackTrace.firstOrNull { it.className.startsWith("us.fatykhov.") && "OddValuesTest" !in it.className } ?: e.stackTrace.firstOrNull()
        return "${e.javaClass.simpleName} (${e.message.orEmpty().lineSequence().first().take(120)}) at $at"
    }
    /** The first line names every place and value, as the short overview of a test run shows only that line. */
    private fun report(found: List<String>, note: String = "") =
        assertTrue("${found.size} found: ${found.joinToString("; ") { it.substringBefore(": ") }}\n${found.joinToString("\n")}\n$note", found.isEmpty())
    private fun json(text: String) = Json.parseToJsonElement(text).jsonObject
    private fun valuesFor(name: String) = oddValues + tooMuch[name].orEmpty()

    private val oddValues: Map<String, JsonElement?> = mapOf<String, JsonElement?>("left out" to null) +
        listOf("null", "0", "-1", "NaN", "1e308", "-1e308", "1234567890123456789012345678901234567890.5", "true", "[]", "[null]", "[[]]", "{}", """{"call":"@index"}""", """[null,"word",7,true,[],{},{"id":7,"label":[]}]""")   // "@index" fails outside a list
            .associateWith { Json.parseToJsonElement(it) } +
        mapOf(
            "an empty text" to "", "a word" to "purple", "a number as text" to "12",   // the word is an unknown colour, tone and icon too
            "a wrong date" to "2025-02-30T10:00:00Z", "a far date" to "+999999999-12-31T23:59:59Z", "a long word" to "W".repeat(12_000),
            "line breaks and right-to-left letters" to "one\n\n\u05e9\u05dc\u05d5\u05dd \u202e\u0645\u0631\u062d\u0628\u0627\r\nthree",
        ).mapValues { JsonPrimitive(it.value) }
    /** For one kind of part only: a template that contains itself, and more nodes than fit into what Compose can lay out. */
    private val tooMuch: Map<String, Map<String, JsonElement>> = mapOf(
        "Text" to mapOf("a text that formats itself" to json("""{"call":"formatString","args":{"value":{"path":"/loop"}}}""")),
        "DagGraph" to mapOf("5,000 nodes" to JsonArray(List(5_000) { json("""{"name":"n$it"}""") })),
    )

    /** [follows] stands in the data and the part has a path to it: "title" under /title. [fixed] stands in the part itself. */
    private fun card(follows: String = "{}", fixed: String = "{}", data: String = "{}"): JsonObject {
        val values = json(follows)
        return JsonObject(mapOf(
            "part" to JsonObject(values.mapValues { json("""{"path":"/${it.key}"}""") } + json(fixed) + json("""{"weight":1}""")),
            "data" to JsonObject(values + json(data)),
        ))
    }
    /** Every kind of part with every property that it reads. A second word in the name is another form of the same kind. */
    private val samples: Map<String, JsonObject> = mapOf(
        "Text" to card("""{"text":"# Head\n\nSome *words*, `code` and a [link](https://example.com).\n\n- one\n- two"}""", """{"variant":"caption"}""", """{"loop":"${'$'}{formatString(value: /loop)}"}"""),
        "Image" to card("""{"url":"https://example.com/a.png","description":"A picture"}""", """{"fit":"cover","variant":"header"}"""),
        "Video" to card("""{"url":"https://example.com/a.mp4","posterUrl":"https://example.com/a.png"}"""),
        "Icon" to card("""{"name":{"svgPath":"M1 1h9v9z"}}"""),
        "Row" to card(fixed = """{"children":["first","second"],"justify":"spaceBetween","align":"center"}"""),
        "Column" to card(fixed = """{"children":{"componentId":"row","path":"/rows"},"justify":"center","align":"end"}""", data = """{"rows":[{"name":"a"},$CUT]}"""),
        "List" to card(fixed = """{"children":{"componentId":"field","path":"/rows"},"direction":"horizontal"}""", data = """{"rows":[{"name":"a"},{"name":"b"}]}"""),
        "Card" to card(fixed = """{"child":"first"}"""),
        "Divider" to card(fixed = """{"axis":"vertical"}"""),
        "Button" to card(fixed = """{"child":"first","variant":"primary","action":{"event":{"name":"go"}},$CHECKS}""", data = """{"ok":false}"""),
        "TextField" to card("""{"label":"Name","value":"Ada","placeholder":"Your name"}""", """{"variant":"obscured",$CHECKS}""", """{"ok":false}"""),
        "TextField longText" to card("""{"value":"Ada"}""", """{"variant":"longText"}"""),
        "CheckBox" to card("""{"label":"Yes","value":true}""", """{$CHECKS}""", """{"ok":false}"""),
        "ChoicePicker" to card("""{"label":"Which","value":["a"]}""", """{"variant":"multipleSelection","displayStyle":"chips","filterable":true,"options":[{"value":"a","label":{"path":"/name"}},{"value":"b","label":"B"}],$CHECKS}""", """{"name":"A","ok":false}"""),
        "ChoicePicker list" to card("""{"value":["a"]}""", """{"variant":"mutuallyExclusive","options":[{"value":"a","label":"A"},{"value":"b","label":"B"}]}"""),
        "Slider" to card("""{"label":"How much","value":4}""", """{"min":0,"max":10,"steps":5,$CHECKS}""", """{"ok":false}"""),
        "DateTimeInput" to card("""{"label":"When","value":"2026-12-22T10:00:00Z"}""", """{"enableDate":true,"enableTime":true,$CHECKS}""", """{"ok":false}"""),
        "Modal" to card(fixed = """{"trigger":"open","content":"detail"}""", data = """{"detail":"Inside"}"""),
        "Tabs" to card(fixed = """{"tabs":[{"title":{"path":"/title"},"child":"first"},{"title":"Two","child":"second"}]}""", data = """{"title":"One"}"""),
        // PageFrame stands alone. The card helper adds a layout weight that its catalog omits. The open page, which reads the rest, is in PageScreenTest.
        "PageFrame" to json("""{"part":{"summary":{"path":"/summary"},"version":1,"refreshSeconds":30,"queries":["rain"],"reads":["Your memory"],"asks":true,"links":[{"id":"a","label":"A","url":"https://example.com"}]},"data":{"summary":"Offline page"}}"""),
        "ApprovalPanel" to card("""{"title":"Title","summary":"Summary","risk":"Risk"}"""),
        "ActionReviewCard" to card("""{"title":"Title","did":"Did","why":"Why","cost":"Cost","compensation":{"revertible":false,"note":"Sent."}}"""),
        "StatTile" to card("""{"label":"Label","value":5,"delta":"+1"}""", """{"intent":"good"}"""),
        "StatRow" to card(fixed = """{"children":["first","detail"]}""", data = """{"detail":"Second"}"""),
        "KeyValueTable" to card("""{"rows":[{"key":"a","value":1},$CUT]}"""),
        "DecisionCard" to card("""{"decisionId":"d-1","description":"Description","confidence":0.8,"stakes":"high","category":"Category","outcome":"success"}"""),
        "ConfidenceMeter" to card("""{"value":0.5}"""),
        "Timeline" to card("""{"items":[{"at":"10:00","label":"a","detail":"b","flag":true},$CUT]}"""),
        "DagGraph" to card("""{"nodes":[{"name":"a","status":"completed"},{"name":"b","status":"running"}],"edges":[{"from":"a","to":"b"}]}"""),
        "MemoryGraph" to card("""{"nodes":[{"id":"a","type":"fact"},{"id":"b","type":"decision"}],"edges":[{"source":"a","target":"b","relation":"r","weight":0.5}]}""", """{"focusNodeId":"a"}"""),
        "AppHeader" to card("""{"title":"Title","subtitle":"Subtitle","composedAt":"2026-12-22T10:00:00Z","note":"Note"}""", """{"staleAfterS":60}""", META),
        "AppFooter" to card("""{"refineOptions":[{"id":"r","label":"Shorter"}]}""", """{"agentActions":[{"id":"act","label":"Do it"}],"showRefresh":true}""", META),
        "Section" to card("""{"caption":"Caption"}""", """{"title":"Title","child":"first","provenance":"model","layout":"hero"}""", META),
        "Sparkline" to card(fixed = """{"path":"/series","label":"Trend","tone":"ok","trendline":true}""", data = SERIES),
        "LineChart" to card(fixed = """{"path":"/series","label":"Lines","yLabel":"y","series":[{"key":"v","label":"V","tone":"ok"},{"key":"w","label":"W"}]}""", data = SERIES),
        "BarChart" to card(fixed = """{"path":"/series","label":"Bars","orientation":"horizontal","tone":"warn"}""", data = SERIES),
        "BarChart upright" to card(fixed = """{"path":"/series","orientation":"vertical"}""", data = SERIES),
        "MetricCard" to card("""{"label":"Label","value":5,"unit":"%","delta":"+1","tone":"ok","caption":"Caption","footnote":"Footnote"}""", """{"trend":"/series","trendline":true}""", SERIES),
        "ScoreCard" to card("""{"title":"Title","status":"Status","tone":"ok","value":5,"unit":"%","caption":"Caption","note":"Note","items":[{"label":"a","value":"1","tone":"ok","format":"auto"},$CUT]}""", """{"format":"auto"}"""),
        "DeltaList" to card("""{"rows":[{"label":"a","delta":"+1","from":1,"to":2,"tone":"ok"},$CUT]}""", """{"emptyText":"none"}"""),
        "DataTable" to card("""{"rows":[{"name":"a b","n":1},$CUT]}""", """{"columns":[{"key":"name","label":"Name"},{"key":"n","label":"N","align":"end","secondary":true}],"emptyText":"none"}"""),
        "ChipRow" to card("""{"items":[{"label":"a","value":1,"detail":"d","tone":"ok"},$CUT]}"""),
    )
}
