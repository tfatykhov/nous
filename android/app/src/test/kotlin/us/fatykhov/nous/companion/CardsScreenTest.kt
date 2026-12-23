package us.fatykhov.nous.companion

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.SemanticsNodeInteraction
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasScrollAction
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.MockWebServer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress

/** The Cards screen: what needs the person stands there whole and is answered in its place, everything else is a row. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class CardsScreenTest {
    @get:Rule val rule = createComposeRule()
    private val nous = MockWebServer().apply { start(InetAddress.getByName("127.0.0.1"), 0) }
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Inbox)
    private var textSize by mutableFloatStateOf(1f)
    private var dark by mutableStateOf(false)

    @Before fun connected() {
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        ctx.getSystemService(NotificationManager::class.java)
            .createNotificationChannel(NotificationChannel(PushManager.CHANNEL_APPROVALS, "Approvals", NotificationManager.IMPORTANCE_HIGH))
        graph = AppGraph(ctx)
        graph.settings.baseUrl = "http://127.0.0.1:${nous.port}"
        graph.store.connection = Connection.LIVE
    }

    @After fun close() = nous.close()

    private fun show() = rule.setContent {
        DeviceConfigurationOverride(DeviceConfigurationOverride.DarkMode(dark) then DeviceConfigurationOverride.FontScale(textSize)) { CompanionApp(graph, route) { route = it } }
    }

    // ------------------------------------------------- cards as Nous sends them

    private fun receive(envelope: String) = graph.store.apply(null, Json.parseToJsonElement(envelope).jsonObject)

    private fun card(id: String, title: String, priority: Int, data: String, vararg parts: String, nonce: String = "n") = receive(
        """{"createSurface":{"surfaceId":"$id","catalogId":"c","dataModel":$data,"components":[${parts.joinToString(",")}],
        "metadata":{"extensions":{"com_nous_nonce":"$nonce","com_nous_priority":$priority,"com_nous_title":"$title"}}}}""")

    private fun text(id: String, words: String) = """{"id":"$id","component":"Text","text":"$words"}"""

    private fun button(id: String, words: String, event: String, context: String = "{}", variant: String = "default") =
        """{"id":"$id","component":"Button","variant":"$variant","child":"${id}_l","action":{"event":{"name":"$event","context":$context}}},""" + text("${id}_l", words)

    private fun gate(id: String) = "nous:escalation:approval_gate:$id"

    /** An approval. All of them name their parts alike, so only the card tells one answer from the other. */
    private fun approval(id: String, title: String, vararg options: String, summary: String = "", risk: String = "", nonce: String = "n") = card(
        gate(id), title, 2, """{"summary":"$summary","risk":"$risk"}""",
        """{"id":"root","component":"Column","align":"stretch","children":["panel",${options.indices.joinToString("") { "\"opt_$it\"," }}"defer"]}""",
        """{"id":"panel","component":"ApprovalPanel","title":"$title","summary":{"path":"/summary"},"risk":{"path":"/risk"}}""",
        *options.mapIndexed { i, words -> button("opt_$i", words, "approval.choose", """{"optionId":"$i"}""", if ("(recommended)" in words) "primary" else "default") }.toTypedArray(),
        button("defer", "Ask me later", "approval.defer", variant = "borderless"), nonce = nonce)

    private fun question(id: String, words: String) = card(
        "nous:continuation:intention_question:$id", "Question from Nous", 2, """{"answer":"","question":"```\n$words\n```","intent":"```\nPlan the dinner\n```"}""",
        """{"id":"root","component":"Column","align":"stretch","children":["header","q","for","intent","field","send"]}""",
        text("header", "## Question from Nous"), """{"id":"q","component":"Text","text":{"path":"/question"}}""",
        """{"id":"for","component":"Text","text":"For:","variant":"caption"}""", """{"id":"intent","component":"Text","text":{"path":"/intent"}}""",
        """{"id":"field","component":"TextField","label":"Your answer","variant":"longText","value":{"path":"/answer"}}""",
        button("send", "Send answer", "intention.answer", """{"questionId":"$id","text":{"path":"/answer"}}""", "primary"))

    private fun app(id: String, title: String, composedAt: String = "2026-12-22T14:02:00Z") = card(
        "nous:refine:micro_app:$id", title, 0, """{"meta":{"composedAt":"$composedAt"}}""", text("root", "Inside of $title"))

    // -------------------------------------------------------- what stands there

    private fun words(words: String) = rule.onNodeWithText(words)
    private fun bounds(words: String) = words(words).getUnclippedBoundsInRoot()
    private val isHeading = SemanticsMatcher.keyIsDefined(SemanticsProperties.Heading)

    private fun SemanticsNodeInteraction.layout() = mutableListOf<TextLayoutResult>().also { fetchSemanticsNode().config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()

    /** No text between the bars is cut off or squeezed until a word breaks. */
    private fun assertAllTextIsWhole() {
        val texts = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult) and hasAnyAncestor(hasScrollAction()), useUnmergedTree = true).fetchSemanticsNodes()
        assertTrue("nothing is shown", texts.isNotEmpty())
        for (node in texts) {
            val shown = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
            val text = shown.layoutInput.text.text
            assertFalse("cut off below: $text", shown.didOverflowHeight)
            for (line in 0 until shown.lineCount) assertTrue("cut off at the side: $text", shown.getLineRight(line) - shown.getLineLeft(line) <= node.size.width + 1f)
            for (line in 0 until shown.lineCount - 1) {
                val end = shown.getLineEnd(line)
                assertFalse("broken inside a word: $text", text[end - 1].isLetterOrDigit() && text[end].isLetterOrDigit())
            }
        }
    }

    // ----------------------------------------------------------------- the list

    @Test fun needs_you_is_priority_2_and_the_rest_are_rows() {
        val intentions = "nous:continuation:intention_active:1"
        app("1", "Lisbon trip budget")
        card(intentions, "Active intentions", 0, "{}", text("root", "Cancel stops everything under that intention."))
        graph.store.updatedAt[intentions] = "2026-12-22T14:04:00Z"
        approval("1", "Send the December newsletter?", "Send it", "Don't send", summary = "It is ready for 214 readers.")
        app("2", "Energy use", composedAt = "2026-12-20T18:30:00Z")
        show()
        val down = listOf("Needs you", "Send the December newsletter?", "It is ready for 214 readers.", "Don't send", "Also from Nous", "Active intentions", "Apps", "Lisbon trip budget", "Energy use")
        assertEquals(down, down.sortedBy { bounds(it).top })
        listOf("Needs you", "Also from Nous", "Apps").forEach { words(it).assert(isHeading) }
        listOf("Updated Dec 22 14:04 UTC", "Updated Dec 22 14:02 UTC", "Updated Dec 20 18:30 UTC").forEach { words(it).assertHasClickAction() }
        words("Inside of Energy use").assertDoesNotExist()
        rule.onNodeWithContentDescription("Cards, 1 needs you").assertExists()
    }

    @Test fun a_row_is_one_stop_and_its_time_goes_below_when_the_text_is_large() {
        app("1", "Lisbon trip budget")
        show()
        val name = "Lisbon trip budget"; val time = "Updated Dec 22 14:02 UTC"
        fun part(words: String) = rule.onNodeWithText(words, useUnmergedTree = true).getUnclippedBoundsInRoot()
        words(name).assertHeightIsAtLeast(48.dp)
        assertEquals("one stop", listOf(name, time), words(name).fetchSemanticsNode().config[SemanticsProperties.Text].map { it.text })
        assertTrue("side by side", part(time).left > part(name).right)
        rule.runOnIdle { textSize = 2f }
        assertTrue("below", part(time).top >= part(name).bottom)
        assertAllTextIsWhole()
        words(name).performClick()
        rule.runOnIdle { assertEquals(Route.Surface("nous:refine:micro_app:1"), route) }
    }

    @Test fun a_group_without_cards_is_not_there_and_an_empty_list_says_so() {
        show()
        val nothing = rule.onNodeWithText("Nothing needs you right now", substring = true)
        nothing.assertExists()
        listOf("Needs you", "Also from Nous", "Apps").forEach { words(it).assertDoesNotExist() }
        rule.runOnIdle { graph.store.connection = Connection.CONNECTING }
        nothing.assertDoesNotExist()
        words("Connecting…").assertExists()
        rule.runOnIdle { graph.store.connection = Connection.LIVE; app("1", "Energy use") }
        words("Apps").assertExists()
        listOf("Needs you", "Also from Nous", "Connecting…").forEach { words(it).assertDoesNotExist() }
        nothing.assertDoesNotExist()
    }

    // ------------------------------------------------------- the parts of a card

    @Test fun an_approval_is_a_title_its_text_and_its_risk() {
        approval("1", "Send the December newsletter?", "Send it", summary = "It is ready for 214 readers.", risk = "Sending cannot be undone.")
        route = Route.Surface(gate("1"))
        show()
        words("Send the December newsletter?").assert(isHeading)
        words("It is ready for 214 readers.").assertExists()
        assertEquals("the risk is not an alarm", words("It is ready for 214 readers.").layout().layoutInput.style.color, words("Risk: Sending cannot be undone.").layout().layoutInput.style.color)
        words("ESCALATION").assertDoesNotExist()
    }

    /** Nous fences a text that a person wrote, so that nothing in it counts as Markdown. It is no code because of that. */
    @Test fun a_question_is_written_like_any_text() {
        question("1", "Which *evening* suits the dinner?")
        route = Route.Surface("nous:continuation:intention_question:1")
        show()
        words("Question from Nous").assert(isHeading)
        assertNotEquals(FontFamily.Monospace, words("Which *evening* suits the dinner?").layout().layoutInput.style.fontFamily)
    }

    @Test fun figures_stand_in_equal_columns_and_are_read_with_their_name() {
        fun figure(id: String, value: String, label: String) = """{"id":"$id","component":"StatTile","value":"$value","label":"$label"}"""
        card("s", "Lisbon trip budget", 0, "{}", """{"id":"root","component":"StatRow","children":["a","b","c"]}""", figure("a", "€1,840", "spent"), figure("b", "€760", "left"), figure("c", "5", "days to go"))
        route = Route.Surface("s")
        show()
        val (spent, left, days) = listOf("€1,840", "€760", "5").map(::bounds)
        assertTrue("side by side", spent.right < left.left && left.right < days.left && spent.top == left.top && left.top == days.top)
        assertEquals("equally wide", spent.width.value, days.width.value, 1f)
        assertEquals("one stop", listOf("5", "days to go"), words("5").fetchSemanticsNode().config[SemanticsProperties.Text].map { it.text })
        rule.runOnIdle { textSize = 2f }
        assertAllTextIsWhole()
        assertTrue("what does not fit beside goes below", bounds("5").top >= bounds("€1,840").bottom)
    }
}
