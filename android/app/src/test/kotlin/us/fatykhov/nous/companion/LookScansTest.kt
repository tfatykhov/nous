package us.fatykhov.nous.companion

import android.app.NotificationManager
import android.content.Context
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Checkbox
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.positionInRoot
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsNode
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.text.LinkAnnotation
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.withLink
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.SyncEngine
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.ActionError
import us.fatykhov.nous.companion.ui.AskFirst
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.Themes
import java.io.File
import kotlin.math.roundToInt

private val NO_CODE = Regex("""\s*(import |//|/\*|\*( |/|$)).*""")
/** The one font beside the theme's, for code and figures. */
private val MONO = Regex("""\bfontFamily\s*=\s*(\w+\.)*mono\b""")
private val TEXT_LOOK = Regex("""\bfont(Size|Weight|Family)\s*=(?!=)|\bFont(Weight|Family)\b|\.sp\b""")

private fun setsText(line: String) = !NO_CODE.matches(line) && TEXT_LOOK.containsMatchIn(line.substringBefore(" //").replace(MONO, ""))

/** `Dimens.touch`, written out: a smaller number there must not make this test green. */
private const val LEAST = 48

/**
 * Width and height that belong to this element for the finger: what takes the press and, up to 48 dp, the room that its own modifiers
 * keep free around it, as Material does for its tick box. Not counted is what Compose adds by itself to everything small as long as
 * nothing else to press is near: with that nothing would ever be too small, and between neighbours it is not there.
 */
private fun SemanticsNode.touch(): Pair<Int, Int> {
    val room = layoutInfo.getModifierInfo().first().coordinates
    val at = positionInRoot - room.positionInRoot()
    fun side(own: Int, before: Float, whole: Int): Int {
        val missing = (LEAST - own).coerceAtLeast(0) / 2f   // at each end
        return (own + before.coerceIn(0f, missing) + (whole - own - before).coerceIn(0f, missing)).roundToInt()
    }
    return side(size.width, at.x, room.size.width) to side(size.height, at.y, room.size.height)
}

/** Its test tag and what a person reads or hears: enough to find it in the code. */
private fun SemanticsNode.words(): String {
    val said: List<CharSequence> = config.getOrNull(SemanticsProperties.ContentDescription) ?: config.getOrNull(SemanticsProperties.Text)
        ?: listOfNotNull(config.getOrNull(SemanticsProperties.EditableText))
    return listOfNotNull(config.getOrNull(SemanticsProperties.TestTag), "\"${said.joinToString(" ").take(60)}\"").joinToString(" ")
}

/**
 * Two rules of the look, held over the whole app: only `Theme.kt` says how large, how heavy and in which letters a text is, and
 * whatever a person can press gives the finger 48 x 48 dp, also in text at 200%.
 *
 * Not counted: a link inside a text, which is as high as its line. Not seen: a point of the memory graph, which is no element of its own,
 * Android's own dialogs, and what shows only after more presses than [everyScreen] makes. A new screen needs its own line there.
 * The window is a small phone where a pixel is a dp.
 */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w320dp-h640dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LookScansTest {
    @get:Rule val rule = createComposeRule()
    private val root = File(System.getProperty("nous.repoRoot") ?: "../..").canonicalFile
    private val context: Context = ApplicationProvider.getApplicationContext()
    private var shown by mutableStateOf<@Composable () -> Unit>({ })
    /** What is too small, and where it was seen. */
    private val small = sortedMapOf<String, MutableSet<String>>()

    @Before fun start() = rule.setContent { key(shown) { shown() } }

    @Test fun no_ui_file_sets_its_own_text_size() {
        val sources = File(root, "android/app/src/main/kotlin/us/fatykhov/nous/companion")
        val theme = File(sources, "ui/Theme.kt")
        assertTrue("$theme is not there: this looked in the wrong place", theme.isFile)
        val own = sources.walk().filter { it.extension == "kt" && it != theme }.sortedBy { it.name }.flatMap { f ->
            f.readLines().withIndex().filter { setsText(it.value) }.map { "${f.name}:${it.index + 1}" to it.value.trim().take(140) }
        }.toMap()
        assertNone("lines outside Theme.kt set the size, weight or letters of a text (take a style of NousType)", own)
    }

    @Test fun every_tappable_is_48() = everyScreen()

    @Test @Config(fontScale = 2f) fun every_tappable_is_48_in_text_at_200() {
        assertEquals("size of the text", 2f, rule.density.fontScale, 0f)
        everyScreen()
    }

    /** Both rules can fail: each finds what is wrong here, and only that. */
    @Test fun the_scans_find_what_is_wrong() {
        val wrong = listOf("Text(it, fontSize = size)", "SpanStyle(fontWeight = bold)", "val w = FontWeight.Bold", "Text(it, fontFamily = t.display)", "lineHeight = 34.sp")
        val right = listOf("Text(it, style = NousType.small)", "Text(it, fontFamily = t.mono)", "NousType.row.fontSize.toPx()", "import a.b.FontWeight", "    // was 13.sp", " * not 13.sp", "f() // was 13.sp")
        assertEquals(wrong, (wrong + right).filter(::setsText))

        show("here") {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Spacer(Modifier.height(2000.dp))   // what is out of sight counts as well
                Box(Modifier.testTag("narrow").size(40.dp, 48.dp).clickable { })
                Box(Modifier.testTag("room above only").padding(top = 20.dp).size(48.dp, 32.dp).clickable { })
                Box(Modifier.testTag("room on every side").padding(8.dp).size(32.dp).clickable { })
                Checkbox(false, { })   // 24 dp, and Material keeps 12 dp free on every side
                Text(buildAnnotatedString { withLink(LinkAnnotation.Clickable("link") { }) { append("a link") } })
            }
        }
        assertEquals(setOf("narrow \"\" is 40 x 48 dp", "room above only \"\" is 48 x 40 dp"), small.keys)
    }

    private fun everyScreen() {
        screen("connect", address = "") { Route.Inbox }
        screen("chat") { chat.draft = "Als"; Route.Chat }
        screen("settings") { credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), settings.baseUrl); Route.Settings }
        shadowOf(context.getSystemService(NotificationManager::class.java)).setNotificationsEnabled(false)   // now the screens also offer to change that
        screen("settings, not paired") { Route.Settings }
        screen("cards") { cards.forEach { receive(it) }; answer("nous:escalation:approval_gate:a"); Route.Inbox }
        screen("no connection") { store.connection = Connection.ERROR; Route.Inbox }
        screen("cards, not paired") {
            SyncEngine::class.java.getDeclaredField("refused").apply { isAccessible = true }.set(engine, Refusal.NOT_PAIRED)   // only the answer of a real server sets it
            store.connection = Connection.ERROR
            Route.Inbox
        }
        open(hasText("Open Settings") or hasText("Pair this device"), "pairing")

        for (f in cards) screen(f.name) { Route.Surface(receive(f)) }
        screen("app with more buttons") {
            val id = receive(cards.first { "f096" in it.name })
            store.apply(null, Json.parseToJsonElement("""{"updateComponents":{"surfaceId":"$id","components":[{"id":"footer","component":"AppFooter",
                "agentActions":[{"id":"a","label":"Go"}],"refineOptions":[{"id":"r","label":"All"}]}]}}""").jsonObject)
            Route.Surface(id)
        }
        screen("card that is gone") { Route.Surface("nous:agent:micro_app:gone") }
        screen("card that was answered") { answer("nous:escalation:approval_gate:a"); Route.Surface("nous:escalation:approval_gate:a") }
        for (f in json("tests/fixtures/a2ui/examples")) {
            screen(f.name) { read(f).getValue("messages").jsonArray.forEach { store.apply(null, it.jsonObject) }; Route.Surface(store.surfaces.keys.first()) }
            if (rule.onAllNodes(opensDialog).fetchSemanticsNodes().isNotEmpty()) open(opensDialog, "${f.name}, dialog")
        }

        show("a question before something is removed") { NousThemed(Themes.day) { AskFirst("Remove this device?", "Cards stop here.", "Remove", "Keep it", { }, { }) } }
        show("a refused press") { NousThemed(Themes.day) { Column { ActionError("Not sent.", Refusal.NOT_PAIRED) } } }

        assertNone("things to press are under $LEAST x $LEAST dp", small.mapValues { (_, where) -> where.take(3).joinToString() + if (where.size > 3) " and ${where.size - 3} more" else "" })
    }

    /** The first line of the message names everything that was found, since a short report shows no more; the details are below it. */
    private fun assertNone(what: String, found: Map<String, String>) =
        assertTrue("${found.size} $what: ${found.keys.joinToString()}\n" + found.entries.joinToString("\n") { (name, details) -> "$name: $details" }, found.isEmpty())

    /** The app as it starts, connected to [address] and with what [prepare] brings, which also says where it opens. */
    private fun screen(name: String, address: String = "https://nous.invalid", prepare: AppGraph.() -> Route) {
        val graph = AppGraph(context, FakeBox())
        graph.credential.clear()   // the pairing and the address are in files, and the screen before left its own
        graph.settings.baseUrl = address
        graph.store.connection = Connection.LIVE
        val first = graph.prepare()
        show(name) { var route by remember { mutableStateOf(first) }; CompanionApp(graph, route) { route = it } }
    }

    private fun show(name: String, content: @Composable () -> Unit) { rule.runOnIdle { shown = content }; look(name) }

    /** Presses the first of these, wherever it is on the page, and looks at what that opens. */
    private fun open(what: SemanticsMatcher, name: String) {
        rule.onAllNodes(what and hasClickAction()).onFirst().performSemanticsAction(SemanticsActions.OnClick)
        look(name)
    }

    /** Notes everything on the screen that is too small to press. */
    private fun look(where: String) {
        val pressable = rule.onAllNodes((hasClickAction() or SemanticsMatcher.keyIsDefined(SemanticsActions.SetProgress)) and SemanticsMatcher.keyNotDefined(SemanticsProperties.LinkTestMarker)).fetchSemanticsNodes()   // a slider has only the second
        assertTrue("$where: there is nothing to press", pressable.isNotEmpty())
        for (n in pressable) {
            val (width, height) = n.touch()
            if (width < LEAST || height < LEAST) small.getOrPut("${n.words()} is $width x $height dp") { linkedSetOf() } += where
        }
    }

    private val opensDialog = SemanticsMatcher("opens a dialog") { it.config.getOrNull(SemanticsProperties.TestTag)?.startsWith("modal-trigger:") == true }

    private fun json(folder: String) = File(root, folder).listFiles { f -> f.extension == "json" }!!.sortedBy { it.name }
    private fun read(f: File) = Json.parseToJsonElement(f.readText()).jsonObject
    /** Two apps and two cards that wait for an answer, from the tests of the web companion. */
    private val cards = json("dashboard-app/src/companion/catalog/__fixtures__")

    /** Sends the card as Nous does; gives its id. */
    private fun AppGraph.receive(f: File): String {
        val card = read(f); val app = "report" in f.name
        val id = if (app) "nous:agent:micro_app:${f.nameWithoutExtension}" else "nous:escalation:approval_gate:${f.nameWithoutExtension}"
        store.apply(null, buildJsonObject {
            putJsonObject("createSurface") {
                put("surfaceId", id); put("catalogId", "nous-core"); put("components", card.getValue("components")); put("dataModel", card.getValue("dataModel"))
                putJsonObject("metadata") { putJsonObject("extensions") { put("com_nous_priority", if (app) 0 else 2) } }
            }
        })
        return id
    }

    private fun AppGraph.answer(id: String) = store.keepAnswered(id, Answered("Turn on frame carry?", "Keep it off", "2026-12-22T14:02:00Z"))
}
