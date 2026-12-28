package us.fatykhov.nous.companion

import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.os.SystemClock
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.graphics.toPixelMap
import androidx.compose.ui.input.InputMode
import androidx.compose.ui.input.InputModeManager
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.platform.LocalInputModeManager
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.SemanticsNodeInteraction
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertTextEquals
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasScrollAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.test.requestFocus
import androidx.compose.ui.test.swipeUp
import androidx.compose.ui.test.then
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.Themes
import java.net.InetAddress
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CopyOnWriteArrayList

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
    }.also { still() }

    /** Lets time pass, as when a person looks at the list before pressing. */
    private fun still() { rule.waitForIdle(); SystemClock.sleep(600) }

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

    @Test fun a_row_says_that_nous_works_on_its_card() {
        app("1", "Lisbon trip"); app("2", "Balcony garden")
        show()
        val at = java.time.Instant.now().toString()
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"nous:refine:micro_app:1","path":"/meta/pendingAction","value":{"id":"x","label":"Show by day","at":"$at","timeout_s":300}}}""") }
        rule.onNode(hasText("Lisbon trip") and hasText("Nous is working")).assertExists()
        rule.onNode(hasText("Balcony garden") and hasText("Updated", substring = true)).assertExists()
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"nous:refine:micro_app:1","path":"/meta/pendingAction","value":null}}""") }
        rule.onNodeWithText("Nous is working").assertDoesNotExist()
    }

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

    /** The list and the count in the bar follow one rule. */
    @Test fun needs_you_starts_at_priority_1() {
        card("nous:refine:check_audit:1", "Findings", 1, "{}", text("root", "Two notes to look at."))
        card("nous:continuation:intention_active:1", "Active intentions", 0, "{}", text("root", "Inside of a row."))
        show()
        val down = listOf("Needs you", "Two notes to look at.", "Also from Nous", "Active intentions")
        assertEquals(down, down.sortedBy { bounds(it).top })
        words("Inside of a row.").assertDoesNotExist()
        rule.onNodeWithContentDescription("Cards, 1 needs you").assertExists()
    }

    /** An app with a deadline has priority 1. Its title and its time stand in the bar of the open app, so whole in the list it would have neither. */
    @Test fun an_app_with_priority_1_stays_a_row_under_apps() {
        card("nous:refine:micro_app:1", "Lisbon trip budget", 1, "{}", text("root", "Inside of the app."))
        show()
        val down = listOf("Apps", "Lisbon trip budget")
        assertEquals(down, down.sortedBy { bounds(it).top })
        listOf("Needs you", "Inside of the app.").forEach { words(it).assertDoesNotExist() }
        rule.onNodeWithContentDescription("Cards, 1 needs you").assertDoesNotExist()
    }

    @Test fun what_needs_you_stands_whole_and_the_rest_are_rows() {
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
        listOf("Updated Dec 22 14:04", "Updated Dec 22 14:02", "Updated Dec 20 18:30").forEach { words(it).assertHasClickAction() }
        words("Inside of Energy use").assertDoesNotExist()
        rule.onNodeWithContentDescription("Cards, 1 needs you").assertExists()
    }

    @Test fun a_row_is_one_stop_and_its_time_goes_below_when_the_text_is_large() {
        app("1", "Lisbon trip budget")
        show()
        val name = "Lisbon trip budget"; val time = "Updated Dec 22 14:02"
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

    /** Whole cards stand side by side here, and every letter changes the store that all of them read. */
    @Test fun typing_in_one_card_draws_no_text_of_the_others_again() {
        var draws = 0
        val words = Json.parseToJsonElement("""{"id":"panel","component":"Text","text":{"path":"/summary"}}""").jsonObject
        val counted = object : Map<String, JsonElement> by words {
            override fun get(key: String): JsonElement? { if (key == "variant") draws++; return words[key] }   // it has none, and only a text that is drawn asks for it
            override fun equals(other: Any?) = words == other
            override fun hashCode() = words.hashCode()
        }
        question("1", "Which evening suits the dinner?")
        approval("2", "Which story should lead the page?", "Harbour at night", summary = "The page waits for it.")
        graph.store.apply(null, JsonObject(mapOf("updateComponents" to JsonObject(mapOf("surfaceId" to JsonPrimitive(gate("2")), "components" to JsonArray(listOf(JsonObject(counted))))))))
        show()
        words("The page waits for it.").assertExists()
        assertEquals(1, draws)
        rule.onNode(hasSetTextAction()).performTextInput("Friday")
        words("Friday").assertExists()
        assertEquals(1, draws)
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

    // -------------------------------------------------------------- the answers

    /** Every press that came to Nous, as card, event and context. */
    private val presses = CopyOnWriteArrayList<Triple<String, String, JsonObject>>()
    /** What Nous says to a press, by card. */
    private val replies = ConcurrentHashMap<String, Pair<Int, String>>()

    private fun answering() { nous.dispatcher = object : Dispatcher() {
        override fun dispatch(request: RecordedRequest): MockResponse {
            val action = Json.parseToJsonElement(request.body!!.utf8()).jsonObject["action"]!!.jsonObject
            val card = action["surfaceId"]!!.jsonPrimitive.content
            presses += Triple(card, action["name"]!!.jsonPrimitive.content, action["context"]!!.jsonObject)
            val (code, body) = replies[card] ?: (200 to """{"ok":true,"message":"recorded","resolved":true}""")
            return MockResponse.Builder().code(code).body(body).build()
        }
    } }

    /** A reply comes from another thread, and only an idle screen takes it up. */
    private fun await(done: () -> Boolean) = rule.waitUntil(5_000) { rule.waitForIdle(); done() }
    private fun awaitText(words: String) = await { rule.onAllNodesWithText(words, substring = true).fetchSemanticsNodes().isNotEmpty() }

    @Test fun buttons_sit_in_halves_and_a_long_one_takes_the_row() {
        approval("1", "Send the December newsletter?", "Send it (recommended)", "Don't send")
        show()
        val (send, dont, later) = listOf("Send it (recommended)", "Don't send", "Ask me later").map(::bounds)
        assertTrue("the long one has a row of its own", send.left == dont.left && send.right == later.right && send.bottom < dont.top)
        assertTrue("two halves", dont.top == later.top && dont.right < later.left)
        assertEquals(dont.width.value, later.width.value, 1f)
        rule.runOnIdle { textSize = 2f }
        assertAllTextIsWhole()
        assertTrue("one under another at 200%", bounds("Ask me later").top > bounds("Don't send").bottom)
    }

    @Test fun ask_me_later_comes_last_and_has_a_row_if_no_half_is_free() {
        approval("1", "Which story should lead the page?", "Harbour at night", "Old town stairs")
        show()
        val (harbour, stairs, later) = listOf("Harbour at night", "Old town stairs", "Ask me later").map(::bounds)
        assertTrue("two halves", harbour.top == stairs.top && harbour.right < stairs.left)
        assertTrue("then the quiet one", later.top > stairs.bottom && later.left == harbour.left && later.right == stairs.right)
    }

    /** Nous sends the buttons of an approval one under another, those of a proposal in a row. */
    @Test fun buttons_that_come_in_a_row_sit_in_halves_too() {
        card("nous:continuation:intention_proposal:1", "Plan the dinner?", 2, "{}", """{"id":"root","component":"Column","children":["ask","row"]}""", text("ask", "Shall I plan it?"),
            """{"id":"row","component":"Row","children":["yes","no","never"]}""", button("yes", "Yes", "a", variant = "primary"), button("no", "No", "b"), button("never", "Never ask me about dinners again", "c", variant = "borderless"))
        show()
        val (yes, no, never) = listOf("Yes", "No", "Never ask me about dinners again").map(::bounds)
        assertTrue("two halves", yes.top == no.top && yes.right < no.left)
        assertEquals(yes.width.value, no.width.value, 1f)
        assertTrue("the long one has a row of its own", never.top > no.bottom && never.left == yes.left && never.right == no.right)
    }

    /** The answer is on its way: the sign for it finds room beside the words, so no button grows or moves. */
    @Test fun a_press_moves_no_button_and_a_refusal_is_told_below_them() {
        approval("1", "Which story should lead the page?", "Harbour at night", "Old town stairs")
        show()
        val answers = listOf("Harbour at night", "Old town stairs", "Ask me later")
        val before = answers.map(::bounds)
        words("Harbour at night").performClick()   // Nous does not answer yet
        rule.onNodeWithTag("busy", useUnmergedTree = true).assertExists()
        assertEquals(before, answers.map(::bounds))
        answers.forEach { words(it).assertIsNotEnabled() }
        nous.enqueue(MockResponse.Builder().code(409).body("""{"error":{"message":"This choice was taken back a moment ago, so nothing was recorded."}}""").build())
        val refusal = "This choice was taken back a moment ago, so nothing was recorded."
        awaitText(refusal)
        assertTrue("below all buttons", bounds(refusal).top >= before.last().bottom)
        assertTrue("over more than a half", bounds(refusal).width > before.first().width)
        answers.forEach { words(it).assertIsEnabled() }
        assertEquals(before, answers.map(::bounds))
    }

    /** Two fingers can lift before the screen is drawn again, so the pause of the buttons alone comes too late. */
    @Test fun two_presses_at_once_send_one_answer() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        show()
        val press = listOf("Send it", "Don't send").map { words(it).fetchSemanticsNode().config[SemanticsActions.OnClick].action!! }
        rule.runOnIdle { press.forEach { it() } }
        await { graph.sending.isEmpty() && presses.isNotEmpty() }
        assertEquals(listOf("0"), presses.map { it.third["optionId"]!!.jsonPrimitive.content })
    }

    // --------------------------------------------------------- after the answer

    private fun later() = """{"ok":true,"message":"deferred, the card stays","resolved":false}"""

    @Test fun answered_card_stays_until_you_leave() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        approval("2", "Which story should lead the page?", "Harbour at night", "Old town stairs")
        show()
        words("Send it").performClick()
        awaitText("You answered: Send it.")
        rule.onNodeWithText("Nous has your answer. ", substring = true).assertExists()
        assertTrue("in its place", bounds("Send the December newsletter?").top < bounds("Which story should lead the page?").top)
        words("Don't send").assertDoesNotExist()
        rule.onNodeWithContentDescription("Cards, 1 needs you").assertExists()
        rule.runOnIdle { receive("""{"deleteSurface":{"surfaceId":"${gate("1")}"}}""") }   // the stream says it too
        words("You answered: Send it.").assertExists()
        rule.runOnIdle { route = Route.Settings }
        rule.runOnIdle { route = Route.Inbox }
        words("Which story should lead the page?").assertExists()
        words("Send the December newsletter?").assertDoesNotExist()
        assertEquals(listOf(gate("1") to "approval.choose"), presses.map { it.first to it.second })
    }

    @Test fun the_answer_drops_recommended() {
        answering()
        approval("1", "Send the December newsletter?", "Send it (recommended)", "Don't send")
        show()
        words("Send it (recommended)").performClick()
        awaitText("You answered: Send it.")
    }

    @Test fun a_typed_answer_is_told_as_it_was_typed() {
        answering()
        question("1", "Which evening suits the dinner?")
        show()
        rule.onNode(hasSetTextAction()).performTextInput("Friday at seven.")
        words("Send answer").performClick()
        awaitText("You answered: Friday at seven.")
        words("Question from Nous").assert(isHeading)
        assertEquals("Friday at seven.", presses.single().third["text"]!!.jsonPrimitive.content)
    }

    /** The field showed dots, so its text may not stand on the screen or be spoken afterwards. */
    @Test fun an_answer_typed_into_a_hidden_field_is_not_told() {
        answering()
        card(gate("1"), "Open the archive", 2, """{"answer":""}""",
            """{"id":"root","component":"Column","children":["field","send"]}""",
            """{"id":"field","component":"TextField","label":"Pass phrase","variant":"obscured","value":{"path":"/answer"}}""",
            button("send", "Open it", "archive.open", """{"text":{"path":"/answer"}}"""))
        show()
        rule.onNode(hasSetTextAction()).performTextInput("tulip")
        words("Open it").performClick()
        awaitText("You answered:")
        words("You answered: Open it.").assertExists()
        rule.onNode(SemanticsMatcher.expectValue(SemanticsProperties.ContentDescription, listOf("Nous has your answer: Open it"))).assertExists()
        assertEquals("tulip", presses.single().third["text"]!!.jsonPrimitive.content)
    }

    /** Nous refuses, or the card just stays open: nothing is kept as an answer, and the card still waits. */
    @Test fun only_an_answer_that_nous_took_is_kept() {
        answering()
        for ((id, reply) in listOf("1" to (409 to """{"error":{"message":"It has expired."}}"""), "2" to (200 to later()))) {
            replies[gate(id)] = reply
            approval(id, "Question $id", "Yes $id", "No $id")
        }
        show()
        words("Yes 1").performClick()
        awaitText("It has expired.")
        still()
        words("Yes 2").performClick()
        await { presses.size == 2 && graph.sending.isEmpty() }
        for (words in listOf("Yes 1", "No 1", "Yes 2", "No 2")) words(words).assertIsEnabled()
        rule.runOnIdle { assertEquals(emptyMap<String, Any>(), graph.store.answered) }
        rule.onNodeWithText("You answered", substring = true).assertDoesNotExist()
    }

    /** The alert asked for this answer. "Ask me later" is none, so that alert stays. */
    @Test fun an_answer_that_nous_took_ends_its_alert() {
        answering()
        replies[gate("2")] = 200 to later()
        val ctx = ApplicationProvider.getApplicationContext<Context>()
        for (id in listOf("1", "2")) {
            approval(id, "Question $id", "Yes $id", "No $id")
            Notifications.post(Home(ctx), gate(id), "Question $id", "Nous asks", priority = 2, expiresAt = null)
        }
        show()
        words("Yes 1").performClick()
        awaitText("You answered: Yes 1.")
        still()
        rule.onAllNodesWithText("Ask me later").onFirst().performClick()
        await { presses.size == 2 && graph.sending.isEmpty() }
        assertEquals(listOf(gate("2")), ctx.getSystemService(NotificationManager::class.java).activeNotifications.map { it.tag })
    }

    @Test fun a_button_that_this_phone_cannot_follow_says_so() {
        card(gate("1"), "Open the map", 2, "{}", """{"id":"root","component":"Button","child":"l","action":{"functionCall":{"call":"@index","args":{}}}}""", text("l", "Open it"))
        show()
        words("Open it").performClick()
        words("This device could not do that.").assertExists()
    }

    /** The person has gone on before Nous replies. The next look at the list says how it went, once. */
    @Test fun a_reply_after_leaving_is_there_on_return() {
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        show()
        words("Send it").performClick()   // Nous does not answer yet
        rule.runOnIdle { route = Route.Settings }
        rule.waitForIdle()   // the list is gone
        nous.enqueue(MockResponse.Builder().body("""{"ok":true,"message":"recorded","resolved":true}""").build())
        await { graph.sending.isEmpty() }
        rule.runOnIdle { route = Route.Inbox }
        words("You answered: Send it.").assertExists()
        rule.runOnIdle { route = Route.Settings }
        rule.runOnIdle { route = Route.Inbox }
        words("You answered: Send it.").assertDoesNotExist()
    }

    /** A card is much shorter after the answer, so its place would be above the screen. */
    @Test fun the_answered_card_is_in_view() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send", summary = "It is ready for 214 readers. ".repeat(60))
        approval("2", "Which story should lead the page?", "Harbour at night", "Old town stairs", summary = "The page waits for it. ".repeat(60))
        show()
        words("Send it").performScrollTo().performClick()
        awaitText("You answered: Send it.")
        words("You answered: Send it.").assertIsDisplayed()
        words("Send the December newsletter?").assertIsDisplayed()
    }

    /** One place says what a press did. It is there before, or a screen reader would not speak it, and it is no stop while it is silent. */
    @Test fun what_a_press_did_is_said_once_and_politely() {
        answering()
        replies[gate("1")] = 409 to """{"error":{"message":"It has expired."}}"""
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        approval("2", "Which story should lead the page?", "Harbour at night", "Old town stairs")
        show()
        fun speaking() = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNode()   // fails if there are two
        fun said() = speaking().config.getOrNull(SemanticsProperties.ContentDescription)
        val before = speaking()
        assertEquals(LiveRegionMode.Polite, before.config[SemanticsProperties.LiveRegion])
        assertTrue("seen by a screen reader", before.size.width > 0 && before.size.height > 0)
        assertNull(said())
        words("Send it").performClick()
        awaitText("It has expired.")
        assertEquals(listOf("It has expired."), said())
        still()
        words("Harbour at night").performClick()
        awaitText("You answered: Harbour at night.")
        assertEquals(listOf("Nous has your answer: Harbour at night"), said())
        assertEquals("the same place", before.id, speaking().id)
    }

    /** Or a screen reader would keep silent when Nous refuses twice in the same words. */
    @Test fun a_new_press_takes_the_last_words_back() {
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        show()
        words("Send it").performClick()
        nous.enqueue(MockResponse.Builder().code(409).body("""{"error":{"message":"It has expired."}}""").build())
        awaitText("It has expired.")
        still()
        words("Send it").performClick()   // Nous does not answer yet
        words("It has expired.").assertDoesNotExist()
        assertNull(rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNode().config.getOrNull(SemanticsProperties.ContentDescription))
    }

    @Test fun the_keyboard_stays_at_the_answered_card() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        lateinit var input: InputModeManager
        rule.setContent { input = LocalInputModeManager.current; CompanionApp(graph, route) { route = it } }
        still()
        rule.runOnIdle { assertTrue(input.requestInputMode(InputMode.Keyboard)) }
        words("Send it").requestFocus()
        words("Send it").performKeyInput { pressKey(Key.Enter) }
        awaitText("You answered: Send it.")
        words("You answered: Send it.").assertIsFocused()
    }

    // --------------------------------------------------------------- close all

    private val closeAll get() = rule.onNodeWithContentDescription("Close all apps")
    private fun inDialog(words: String) = rule.onNode(hasText(words) and hasAnyAncestor(isDialog()))

    @Test fun close_all_asks_first() {
        answering()
        app("1", "Lisbon trip budget")
        show()
        closeAll.assertDoesNotExist()   // one app has its own way to close
        rule.runOnIdle { app("2", "Energy use") }
        val question = "Close all 2 apps for good?"
        closeAll.performClick()
        inDialog(question).assertExists()
        inDialog("Lisbon trip budget, Energy use. Nous would have to build them again.").assertExists()
        inDialog("Keep them").performClick()
        words(question).assertDoesNotExist()
        closeAll.performClick()
        rule.runOnIdle { assertEquals("only asked so far", emptyList<Any>(), presses); app("3", "Packing list") }
        inDialog("Close all").performClick()
        words(question).assertDoesNotExist()
        await { presses.size == 2 }
        assertEquals("not the app that came while it asked", setOf("nous:refine:micro_app:1", "nous:refine:micro_app:2"), presses.map { it.first }.toSet())
        assertEquals(setOf("app.close"), presses.map { it.second }.toSet())
    }

    @Test fun close_all_needs_the_connection_and_tells_a_refusal() {
        answering()
        for (id in listOf("1", "2")) { app(id, "App $id"); replies["nous:refine:micro_app:$id"] = 409 to """{"error":{"message":"It is being built."}}""" }
        show()
        closeAll.performClick()
        rule.runOnIdle { graph.store.connection = Connection.CONNECTING }
        rule.onNode(isDialog()).assertDoesNotExist()
        closeAll.assertIsNotEnabled()
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        rule.onNode(isDialog()).assertDoesNotExist()   // it does not come back by itself
        closeAll.performClick()
        inDialog("Close all").performClick()
        awaitText("It is being built.")
    }

    /** Nous made one of the apps anew while the question stood there: nobody has seen that one. */
    @Test fun close_all_leaves_an_app_that_was_replaced_meanwhile() {
        answering()
        app("1", "Lisbon trip budget"); app("2", "Energy use")
        show()
        closeAll.performClick()
        rule.runOnIdle { card("nous:refine:micro_app:2", "Energy use", 0, "{}", text("root", "Made anew"), nonce = "2") }
        inDialog("Close all").performClick()
        await { presses.isNotEmpty() && graph.sending.isEmpty() }
        still()
        assertEquals(listOf("nous:refine:micro_app:1"), presses.map { it.first })
    }

    @Test fun close_all_twice_sends_everything_once() {
        app("1", "Lisbon trip budget"); app("2", "Energy use")
        show()
        repeat(2) {
            closeAll.performClick()
            inDialog("Close all").performClick()   // Nous does not answer yet
            await { nous.requestCount >= 2 }
            still()
        }
        rule.runOnIdle { assertEquals(2, graph.sending.size) }
        repeat(4) { nous.enqueue(MockResponse.Builder().body("""{"ok":true,"message":"app closed","resolved":true}""").build()) }
        await { graph.sending.isEmpty() }
        assertEquals(2, nous.requestCount)
    }

    @Test fun close_all_tells_when_an_app_stays_open() {
        answering()
        for (id in listOf("1", "2")) { app(id, "App $id"); replies["nous:refine:micro_app:$id"] = 200 to """{"ok":true,"message":"","resolved":false}""" }
        show()
        closeAll.performClick()
        inDialog("Close all").performClick()
        awaitText("Nous did not close every app. Press again to retry.")
    }

    // -------------------------------------------------------- a list that moves

    private val moved = "This card just moved or changed. Check it and press again."
    private fun takeAway(id: String) = rule.runOnIdle { receive("""{"deleteSurface":{"surfaceId":"${gate(id)}"}}""") }
    private fun assertNothingSent() = rule.runOnIdle { assertEquals(emptyList<Any>(), presses + graph.sending.keys) }
    private fun long(id: String) = approval(id, "Question $id", "Yes $id", "No $id", summary = "Words of $id. ".repeat(120))

    @Test fun a_new_card_comes_last_and_moves_none() {
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        show()
        val before = bounds("Send it")
        rule.runOnIdle { card(gate("2"), "Pay the invoice?", 3, "{}", """{"id":"root","component":"ApprovalPanel","title":"Pay the invoice?"}""") }
        assertEquals(before, bounds("Send it"))
        assertTrue("more urgent, and still last", bounds("Pay the invoice?").top > bounds("Ask me later").bottom)
    }

    /** The card under the finger goes, and the next one takes its place with its buttons at the same spot. */
    @Test fun a_finger_that_is_down_answers_no_other_card() {
        answering()
        for (id in listOf("1", "2")) approval(id, "Question $id", "Yes $id", "No $id")
        show()
        val place = bounds("Yes 1")
        val at = words("Yes 1").fetchSemanticsNode().boundsInRoot.center
        rule.onRoot().performTouchInput { down(at) }
        takeAway("1")
        assertEquals("the same spot", place, bounds("Yes 2"))
        rule.onRoot().performTouchInput { up() }
        assertNothingSent()
    }

    @Test fun a_card_that_nous_replaces_under_the_finger_is_not_answered() {
        answering()
        approval("1", "Send it to 214 readers?", "Send it", "Don't send")
        show()
        words("Send it").performTouchInput { down(center) }
        rule.runOnIdle { approval("1", "Send it to everyone?", "Send it", "Don't send", nonce = "2") }
        rule.onRoot().performTouchInput { up() }
        assertNothingSent()
    }

    /** The list moves just before the finger comes down: it lands on a button it was not meant for. */
    @Test fun a_button_that_just_moved_takes_no_answer() {
        answering()
        for (id in listOf("1", "2")) approval(id, "Question $id", "Yes $id", "No $id")
        show()
        takeAway("1")
        words("Yes 2").performClick()
        assertNothingSent()
        words(moved).assertExists()
        still()
        words("Yes 2").performClick()
        awaitText("You answered: Yes 2.")
        words(moved).assertDoesNotExist()
        assertEquals(listOf(gate("2")), presses.map { it.first })
    }

    /** The buttons were grey until now, and the card may have waited since long ago. */
    @Test fun buttons_that_only_now_came_alive_take_no_answer_at_first() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        graph.store.connection = Connection.CONNECTING
        show()
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        words("Send it").performClick()
        assertNothingSent()
        words(moved).assertExists()
    }

    /** The line can come below the edge of the screen. To bring it up would move the buttons that the person is about to press again. */
    @Test fun a_press_that_did_not_count_moves_nothing() {
        answering()
        long("1"); long("2")
        show()
        words("Yes 1").performScrollTo()
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"${gate("1")}","components":[${text("opt_0_l", "Oui 1")}]}}""") }
        val before = bounds("Oui 1")
        words("Oui 1").performClick()
        words(moved).assertExists()
        assertEquals(before, bounds("Oui 1"))
        assertNothingSent()
    }

    /** The refusal comes below the edge, so the page slides up to it, and with it every button. Compose itself takes a touch then as one that stops the page. */
    @Test fun while_the_page_slides_no_press_counts() {
        answering()
        replies[gate("1")] = 409 to """{"error":{"message":"It has expired. ${"Nothing was recorded. ".repeat(12)}"}}"""
        long("1"); long("2")
        show()
        words("Yes 1").performScrollTo()
        still()
        val before = bounds("Yes 1").top
        rule.mainClock.autoAdvance = false
        words("Yes 1").performClick()
        val end = System.currentTimeMillis() + 5_000
        while (bounds("Yes 1").top == before && System.currentTimeMillis() < end) { rule.mainClock.advanceTimeByFrame(); Thread.sleep(2) }
        assertTrue("it slides", bounds("Yes 1").top < before)
        SystemClock.sleep(600)   // so the press is not held for a change just before it
        val sliding = bounds("Yes 1").top
        words("Yes 1").performClick()
        repeat(5) { rule.mainClock.advanceTimeByFrame() }
        assertEquals("the finger stops the page", sliding, bounds("Yes 1").top)
        rule.mainClock.autoAdvance = true
        still()
        assertEquals(1, presses.size)
    }

    @Test fun a_button_with_new_words_takes_no_answer_at_first() {
        answering()
        approval("1", "Send the December newsletter?", "Send it", "Don't send")
        show()
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"${gate("1")}","components":[${text("opt_0_l", "Delete it")}]}}""") }
        words("Delete it").performClick()
        assertNothingSent()
        words(moved).assertExists()
    }

    /** The end of the list goes, so the screen cannot stay scrolled as far as it was. */
    @Test fun buttons_that_moved_because_the_list_got_shorter_take_no_answer() {
        answering()
        long("1"); long("2")
        show()
        words("No 2").performScrollTo()
        val before = bounds("Yes 1")
        takeAway("2")
        assertNotEquals("the screen went back", before, bounds("Yes 1"))
        words("Yes 1").performClick()
        assertNothingSent()
    }

    @Test fun after_scrolling_by_hand_a_press_counts_at_once() {
        answering()
        long("1"); long("2")
        show()
        val before = bounds("Yes 1").top
        rule.onNode(hasScrollAction()).performTouchInput { swipeUp(bottom - 10f, (bottom - 10f - (before.value - 400f)).coerceAtLeast(10f), 1_000) }   // until it stands in the middle of the screen
        assertTrue("scrolled", bounds("Yes 1").top < before)
        words("Yes 1").performClick()
        awaitText("You answered: Yes 1.")
    }

    /** The person has gone on to the next card when the reply comes. */
    @Test fun an_answer_does_not_pull_the_list_back() {
        long("1"); long("2")
        show()
        words("Yes 1").performScrollTo().performClick()   // Nous does not answer yet
        words("No 2").performScrollTo()
        nous.enqueue(MockResponse.Builder().body("""{"ok":true,"message":"recorded","resolved":true}""").build())
        await { "Nous has your answer: Yes 1" in rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.LiveRegion)).fetchSemanticsNode().config.getOrNull(SemanticsProperties.ContentDescription).orEmpty() }
        words("No 2").assertIsDisplayed()
    }

    // ------------------------------------------------------------- how it looks

    private fun Color.contrast(other: Color): Float { val (dark, light) = listOf(luminance(), other.luminance()).sorted(); return (light + 0.05f) / (dark + 0.05f) }

    /** Every text of the list against what is really drawn beneath it. The screen is as high as the list. */
    @Config(qualifiers = "+h2000dp")
    @Test fun every_text_can_be_read_by_day_and_in_the_dark() {
        approval("1", "Send the December newsletter?", "Send it (recommended)", "Don't send", summary = "It is ready for 214 readers.", risk = "Sending cannot be undone.")
        question("2", "Which evening suits the dinner?")
        for (id in listOf("1", "2")) app(id, "App $id")
        graph.store.createdAt[gate("1")] = "2026-12-22T13:40:00Z"
        graph.store.keepAnswered(gate("3"), Answered("Which story should lead the page?", "Harbour at night", "2026-12-22T14:05:00Z"))
        show()
        val grounds = listOf(false, true).map { night ->
            rule.runOnIdle { dark = night }
            val texts = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult) and hasAnyAncestor(hasScrollAction()), useUnmergedTree = true)
            val picture = rule.onRoot().captureToImage().toPixelMap()
            val shown = texts.fetchSemanticsNodes().indices.map { texts[it] }.filter { it.layout().layoutInput.text.isNotEmpty() }
            assertTrue("only ${shown.size} texts", shown.size > 20)
            shown.map { text ->
                val style = text.layout().layoutInput; val place = text.fetchSemanticsNode().boundsInRoot
                val ground = picture[place.left.toInt() + 1, place.top.toInt() + 1]
                assertTrue("'${style.text}' is ${style.style.color} on $ground, night: $night", style.style.color.contrast(ground) >= 4.5f)
                ground
            }
        }
        assertTrue("dark by night", grounds[1].first().luminance() < 0.1f && grounds[0].first().luminance() > 0.7f)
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

    /** Only the list knows since when. A card that came while the app was open has no such line, and no time is made up. */
    /** A screen reader would stop at a heading that says nothing. */
    @Test fun an_approval_without_a_title_has_no_empty_heading() {
        approval("1", "", "Send it", "Don't send", summary = "It is ready.")
        show()
        words("It is ready.").assertExists()
        rule.onAllNodes(isHeading and hasText("", substring = false)).assertCountEquals(0)
    }

    @Test fun an_approval_says_since_when_it_waits_or_nothing() {
        approval("1", "Send the December newsletter?", "Send it", summary = "It is ready for 214 readers.")
        approval("2", "Which story should lead the page?", "Harbour at night")
        graph.store.createdAt[gate("1")] = "2026-12-22T13:40:00+00:00"
        show()
        val since = rule.onNodeWithText("Waiting since", substring = true)   // fails if there are two
        since.assertTextEquals("Waiting since Dec 22 13:40")
        assertTrue(since.getUnclippedBoundsInRoot().top >= bounds("It is ready for 214 readers.").bottom)
        assertTrue(since.getUnclippedBoundsInRoot().bottom <= bounds("Send it").top)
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

    @Test fun four_figures_stand_as_four_or_as_two_and_two() {
        fun figure(id: String, value: String) = """{"id":"$id","component":"StatTile","value":"$value","label":"$id"}"""
        fun rows(vararg values: String): List<Int> {
            card("s", "Trip", 0, "{}", """{"id":"root","component":"StatRow","children":["a","b","c","d"]}""", *values.mapIndexed { i, v -> figure("abcd"[i].toString(), v) }.toTypedArray())
            rule.waitForIdle()
            return values.groupBy { bounds(it).top }.toSortedMap().values.map { it.size }
        }
        route = Route.Surface("s")
        card("s", "Trip", 0, "{}", """{"id":"root","component":"StatRow","children":[]}""")
        show()
        assertEquals(listOf(4), rows("1", "2", "3", "4"))
        assertEquals(listOf(2, 2), rows("€1,840", "€760", "€520", "5"))
    }

    /** A colour alone does not reach everyone, so without a change the judgement stands there as a word. */
    @Test fun a_judgement_colours_the_change_or_a_word_and_not_the_figure() {
        fun figure(id: String, value: String, more: String) = """{"id":"$id","component":"StatTile","value":"$value","label":"used"$more}"""
        card("s", "Energy use", 0, "{}", """{"id":"root","component":"StatRow","children":["a","b","c"]}""",
            figure("a", "214 kWh", ""","intent":"good","delta":"18 less""""), figure("b", "3", ""","intent":"warn""""), figure("c", "7", ""","delta":"as before""""))
        route = Route.Surface("s")
        show()
        fun ink(words: String) = rule.onNodeWithText(words, useUnmergedTree = true).layout().layoutInput.style.color
        val day = Themes.nousDefault
        assertEquals(listOf(day.ok, day.warn, day.muted), listOf("18 less", "warning", "as before").map(::ink))
        assertEquals(listOf(day.text, day.text, day.text), listOf("214 kWh", "3", "7").map(::ink))
    }

    /** It would be higher than a layout can say, and that closed the app. */
    @Test fun a_very_long_text_in_a_figure_does_not_close_the_app() {
        card("s", "Notes", 0, "{}", """{"id":"root","component":"StatRow","children":["a","b"]}""",
            """{"id":"a","component":"StatTile","value":"1","label":"${"note\\n".repeat(15_000)}"}""", """{"id":"b","component":"StatTile","value":"2","label":"short"}""")
        route = Route.Surface("s")
        show()
        rule.onNodeWithText("2", useUnmergedTree = true).assertIsDisplayed()
    }
}
