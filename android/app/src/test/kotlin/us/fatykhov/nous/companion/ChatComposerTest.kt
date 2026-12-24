package us.fatykhov.nous.companion

import android.os.Handler
import android.os.Looper
import android.view.View
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHasNoClickAction
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertTextEquals
import androidx.compose.ui.test.getBoundsInRoot
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.test.performTextClearance
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTextInputSelection
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.test.TestCoroutineScheduler
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.ChatClosed
import us.fatykhov.nous.companion.ui.ChatNotice
import us.fatykhov.nous.companion.ui.Composer
import us.fatykhov.nous.companion.ui.EntryRow
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.open
import java.io.File
import java.io.IOException
import java.time.Instant
import kotlin.coroutines.resume

private val START = Instant.parse("2026-12-22T14:05:00Z").toEpochMilli()

private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())
private fun refused(status: Int, code: String, message: String) = res(status, """{"error":{"code":"$code","message":"$message"}}""")
private fun page(vararg messages: String) = res(200, """{"rev":"r","reset":false,"more":false,"messages":[${messages.joinToString()}]}""")
private fun message(id: Long, role: String, text: String, status: String = "done", clientId: String? = null) =
    """{"id":$id,"role":"$role","origin":"companion","status":"$status","reply_to":null,"client_id":${clientId?.let { "\"$it\"" }},"session":"s",
        "at":"2026-12-22T14:00:00+00:00","activity":${if (status == "running") """{"state":"writing"}""" else "null"},"parts":[{"type":"text","text":"$text"}]}"""
private val QUESTION = message(7, "user", "How are we doing on the trip budget?")

/** Answers as the test says; what is null is lost on the way. A read that waits for news gets it from [news]. */
private class Server : Http {
    var read: suspend () -> Http.Response? = { page(QUESTION) }
    var send: suspend () -> Http.Response? = { res(202, """{"id":900}""") }
    var stop: suspend () -> Http.Response? = { res(200, "{}") }
    /** Every request that is not a read. */
    val sent = mutableListOf<String>()
    private var next = CompletableDeferred<Http.Response?>()
    fun news(answer: Http.Response?) { val now = next; next = CompletableDeferred(); now.complete(answer) }

    /** As on a phone, no answer comes before the call that asked for it is over. */
    private suspend fun travel() = suspendCancellableCoroutine { way -> Handler(Looper.getMainLooper()).post { way.resume(Unit) } }

    override suspend fun get(path: String): Http.Response { travel(); return (if ("seen=" in path) next.await() else read()) ?: throw IOException("lost") }
    override suspend fun postJson(path: String, body: String): Http.Response {
        sent += "POST $path $body"
        travel()
        return (if (path.endsWith("/stop")) stop() else send()) ?: throw IOException("lost")
    }
    override suspend fun putJson(path: String, body: String): Http.Response { sent += "PUT $path"; throw IOException() }
    override suspend fun delete(path: String): Http.Response { sent += "DELETE $path"; throw IOException() }
    override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = Unit
}

/** The part below the messages: the field with its one button, what was not sent yet, and why there may be no chat. */
@OptIn(ExperimentalCoroutinesApi::class, ExperimentalTestApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w411dp-h891dp-xxhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatComposerTest {
    /** One clock for the screen and for the chat. */
    private val time = TestCoroutineScheduler()
    @get:Rule val rule = createComposeRule(UnconfinedTestDispatcher(time))
    @get:Rule val folder = TemporaryFolder()

    private val server = Server()
    private val changes = mutableIntStateOf(0)
    private val file get() = File(folder.root, "chat.json")
    private fun start() = Chat(server, file, CoroutineScope(UnconfinedTestDispatcher(time)), UnconfinedTestDispatcher(time), { START + time.currentTime }, { paired })
        .apply { onChange { changes.intValue++ } }
    private var paired = true
    private val held by lazy { start() }
    private val chat = { changes.intValue; held }
    private var view: View? = null
    private val graph by lazy { AppGraph(ApplicationProvider.getApplicationContext()) }

    /** The rule lets the clock run out at the end of a test; a chat that still asks every 30 s would never let it. */
    @After fun leave() = held.onScreen(false)

    private var cards = 0
    private var settings = 0

    /** The parts as they are on the screen, without the messages between them. */
    @Composable private fun Parts() {
        view = LocalView.current
        Column {
            for (e in chat().entries) EntryRow(graph, chat, e)
            ChatNotice(chat)
            if (chat().state.open) Composer(graph, chat) else ChatClosed(chat, { cards++ }, { settings++ })
        }
    }

    private fun show(light: Boolean = true, content: @Composable () -> Unit = { Parts() }) {
        rule.setContent { NousThemed(if (light) Themes.day else Themes.night) { content() } }
        held.onScreen(true)
        rule.waitForIdle()
    }

    private fun pass(ms: Long) { rule.mainClock.advanceTimeBy(ms); rule.waitForIdle() }
    private fun field() = rule.onNode(hasSetTextAction())
    private fun button(name: String) = rule.onNodeWithText(name)
    private val cursor get() = field().fetchSemanticsNode().config[SemanticsProperties.TextSelectionRange]

    private fun send(text: String) { field().performTextInput(text); button("Send").performClick() }

    // The field and its one button

    @Test fun the_button_shows_send_or_stop() {
        show()
        button("Send").assertIsNotEnabled()
        field().performTextInput("And today?")
        button("Send").assertIsEnabled()
        field().performTextClearance()
        server.news(page(message(8, "assistant", "€760", status = "running")))
        button("Stop").assertIsEnabled()
        field().performTextInput("And")
        button("Send").assertIsEnabled()
        field().performTextClearance()

        server.stop = { awaitCancellation() }
        button("Stop").performClick()
        button("Stop").assertIsNotEnabled()
        assertEquals(listOf("POST /conversation/messages/8/stop {}"), server.sent)
        server.news(page(message(8, "assistant", "€760", status = "stopped")))
        button("Send").assertIsNotEnabled()
    }

    @Test fun stop_says_what_it_stops() {
        server.read = { page(QUESTION, message(8, "assistant", "€760", status = "running")) }
        show()
        // On the words alone: a name on the button itself would be read together with them.
        rule.onNodeWithContentDescription("Stop the reply", useUnmergedTree = true).assertTextEquals("Stop")
        button("Stop").assertHasClickAction()
    }

    @Test fun a_refused_stop_says_why() {
        server.read = { page(QUESTION, message(8, "assistant", "€760", status = "running")) }
        server.stop = { refused(409, "TELEGRAM_REPLY", "This reply cannot be stopped here.") }
        show()
        val quiet = polite().single()
        assertTrue("the screen reader leaves out what has no size", quiet.size.height > 0 && quiet.size.width > 0)
        button("Stop").performClick()
        rule.onNodeWithText("This reply cannot be stopped here.").assertIsDisplayed()
        assertEquals("it says what changes in a part it knows", quiet.id, polite().single().id)
        server.news(page(message(8, "assistant", "€760")))
        rule.onNodeWithText("This reply cannot be stopped here.").assertDoesNotExist()
    }

    private fun polite() = rule.onAllNodes(SemanticsMatcher.expectValue(SemanticsProperties.LiveRegion, LiveRegionMode.Polite)).fetchSemanticsNodes()

    /** The keyboard's own way into the field, a frame or not between two letters. */
    private fun keyboard(): InputConnection {
        field().performClick()
        return rule.runOnIdle { checkNotNull(view!!.onCreateInputConnection(EditorInfo())) { "the field has no keyboard" } }
    }

    @Test fun typing_fast_loses_nothing() {
        show()
        val keys = keyboard()
        rule.mainClock.autoAdvance = false
        for (n in 1..5) keys.setComposingText("Hello".take(n), 1)
        assertEquals("before any frame is drawn", "Hello", held.draft)
        keys.commitText("Hello, ", 1)
        for (n in 1..5) keys.setComposingText("world".take(n), 1)
        held.send()
        rule.mainClock.autoAdvance = true
        rule.waitForIdle()
        assertEquals("Hello, world", held.entries.single().text)
        field().assertTextEquals("", includeEditableText = true)
    }

    @Test fun news_while_typing_leaves_the_text_and_the_cursor() {
        show()
        val keys = keyboard()
        keys.commitText("Add the tickets", 1)
        field().performTextInputSelection(TextRange(8))
        server.news(page(message(8, "assistant", "€760", status = "running")))
        rule.waitForIdle()
        assertEquals(TextRange(8), cursor)
        assertEquals("the keyboard sees the same", "Add the ", keys.getTextBeforeCursor(50, 0).toString())
        field().performTextInput("museum ")
        assertEquals("Add the museum tickets", held.draft)
        assertEquals(TextRange(15), cursor)
    }

    @Test fun news_leaves_the_word_that_the_keyboard_is_still_at() {
        show()
        val keys = keyboard()
        keys.setComposingText("tick", 1)
        rule.waitForIdle()
        server.news(page(message(8, "assistant", "€760", status = "running")))
        rule.waitForIdle()
        keys.setComposingText("tickets", 1)   // replaces the word only while the field still knows it as one being written
        rule.waitForIdle()
        assertEquals("tickets", held.draft)
        field().assertTextEquals("tickets", includeEditableText = true)
    }

    @Test fun the_text_is_there_after_leaving_the_screen() {
        var here by mutableStateOf(true)
        show { if (here) Parts() }
        field().performTextInput("Add the")
        here = false
        rule.waitForIdle()
        here = true
        rule.waitForIdle()
        field().performTextInput(" tickets")
        assertEquals("Add the tickets", held.draft)
        assertEquals("also in a new start of the app", "Add the tickets", start().draft)
        assertEquals("nothing goes out by itself", emptyList<String>(), server.sent)
    }

    @Test fun the_keyboard_cannot_bring_back_what_was_sent() {
        show()
        val keys = keyboard()
        keys.setComposingText("Add the tickets", 1)
        rule.waitForIdle()
        rule.mainClock.autoAdvance = false
        held.send()
        keys.setComposingText("Add the tickets,", 1)   // a dictation still at work, before the emptied field is drawn
        rule.mainClock.autoAdvance = true
        rule.waitForIdle()
        assertEquals("", held.draft)
        field().assertTextEquals("", includeEditableText = true)
    }

    @Test fun the_field_grows_and_then_scrolls() {
        show()
        val one = field().getBoundsInRoot().height
        assertEquals(48f, one.value, 0.5f)
        field().performTextInput("one\ntwo\nthree")
        assertTrue(field().getBoundsInRoot().height > one + 40.dp)
        field().performTextInput("\nmore".repeat(40))
        assertEquals(160f, field().getBoundsInRoot().height.value, 0.5f)
        assertEquals("Send stays beside the last line", field().getBoundsInRoot().bottom.value, button("Send").getBoundsInRoot().bottom.value, 0.5f)
    }

    @Test @Config(qualifiers = "w360dp-h640dp-xxhdpi") fun large_text_360_wide_send_is_reachable() {
        show {
            DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(2f)) { Column(Modifier.height(300.dp)) { Composer(graph, chat) } }
        }
        field().performTextInput("Add the museum tickets for Sunday, and leave out the hotel. ".repeat(20))
        button("Send").assertIsDisplayed().assertHeightIsAtLeast(48.dp).performClick()
        assertEquals(1, held.entries.size)
    }

    // Tapped here, not in the list yet

    @Test fun a_message_goes_out_by_itself_for_a_minute_and_then_only_by_a_tap() {
        show()
        server.send = { null }
        send("Add the tickets")
        rule.onNodeWithText("Add the tickets").assertIsDisplayed().assertHasNoClickAction()
        rule.onNodeWithText("Sending").assertDoesNotExist()   // it would only flash with every message
        pass(1_500)
        rule.onNodeWithText("Sending").assertIsDisplayed()
        pass(60_000)
        val tries = server.sent.size
        rule.onNodeWithText("Not sent. Tap to try again").assertIsDisplayed().assertHasClickAction()
        pass(600_000)
        assertEquals("nothing is sent without a tap", tries, server.sent.size)

        rule.onNodeWithText("Add the tickets").performClick()
        rule.onNodeWithText("Sending").assertIsDisplayed()
        assertEquals(tries + 1, server.sent.size)
        server.send = { res(202, """{"id":900}""") }
        pass(5_000)
        rule.onNodeWithText("Add the tickets").assertIsDisplayed().assertHasNoClickAction()
        rule.onNodeWithText("Sending").assertDoesNotExist()
        assertEquals("every try was the same message", 1, server.sent.toSet().size)
    }

    @Test fun a_busy_nous_is_named() {
        show()
        server.send = { refused(429, "BUSY", "Too many.") }
        send("Add the tickets")
        rule.onNodeWithText("Not sent yet, Nous is busy").assertIsDisplayed().assertHasNoClickAction()
        pass(61_000)
        rule.onNodeWithText("Not sent. Tap to try again").assertHasClickAction()
    }

    @Test fun a_new_chat_that_is_lost_is_said_until_the_next_send() {
        val lost = "New chat did not reach Nous."
        show()
        server.send = { null }
        field().performTextInput("Add the")
        held.newChat()
        pass(1_500)
        rule.onNodeWithText("Sending", substring = true).assertIsDisplayed().assertHasNoClickAction()
        rule.onNodeWithText(lost).assertDoesNotExist()
        pass(60_000)
        rule.onNodeWithText(lost).assertIsDisplayed()
        assertEquals("its line is gone", 0, held.entries.size)
        assertEquals("the text stays in the field", "Add the", held.draft)
        button("Send").performClick()
        rule.onNodeWithText(lost).assertDoesNotExist()
    }

    @Test fun a_refused_message_goes_back_only_into_an_empty_field() {
        val sentence = "This message is too long. The limit is 32,000 characters."
        show()
        server.send = { refused(413, "TOO_LONG", sentence) }
        send("A long story")
        rule.onNodeWithText("$sentence\nTap to change it").assertIsDisplayed()

        field().performTextInput("Something new")
        rule.onNodeWithText("$sentence\nSend or clear what is in the message field first.").assertIsDisplayed().assertHasNoClickAction()
        rule.onNodeWithText("A long story").performClick()
        assertEquals("Something new", held.draft)
        assertEquals("A long story", held.entries.single().text)

        field().performTextClearance()
        rule.onNodeWithText("A long story").performClick()
        assertEquals(0, held.entries.size)
        field().performTextInput("!")
        assertEquals("A long story!", held.draft)
        assertEquals(1, server.sent.size)
    }

    @Test fun a_key_in_the_same_moment_does_not_wipe_out_the_text_taken_back() {
        show()
        server.send = { refused(413, "TOO_LONG", "Too long.") }
        send("A long story")
        val keys = keyboard()
        rule.mainClock.autoAdvance = false
        held.takeBack(held.entries.single().clientId)
        keys.commitText("x", 1)
        rule.mainClock.autoAdvance = true
        rule.waitForIdle()
        assertEquals("A long story", held.draft)
        field().assertTextEquals("A long story", includeEditableText = true)
    }

    @Test fun your_message_is_one_stop_that_starts_with_you() {
        show()
        server.send = { refused(413, "TOO_LONG", "Too long.") }
        send("A long story")
        val row = rule.onNodeWithText("Too long.", substring = true)
        row.assertHeightIsAtLeast(48.dp)
        assertEquals(listOf("You: A long story"), row.fetchSemanticsNode().config.getOrNull(SemanticsProperties.ContentDescription))
        assertEquals("change it", row.fetchSemanticsNode().config[SemanticsActions.OnClick].label)
    }

    @Test fun a_very_long_refused_message_can_be_drawn() {
        held.draft = "word ".repeat(20_000)
        server.send = { refused(413, "TOO_LONG", "Too long.") }
        show {
            DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(2f)) {
                LazyColumn { items(chat().entries.size) { EntryRow(graph, chat, chat().entries[it]) } }
            }
        }
        held.send()
        rule.waitForIdle()
        rule.onAllNodesWithText("Too long.", substring = true).assertCountEquals(1)
    }

    // No connection

    @Test fun a_paired_phone_that_is_not_checked_is_not_told_to_look_at_the_connection() {
        show()
        server.read = { refused(403, "OWNER_PROOF_REQUIRED", "No.") }
        server.news(refused(403, "OWNER_PROOF_REQUIRED", "No."))
        rule.onNodeWithText("Nous can't check this device").assertIsDisplayed()
        rule.onNodeWithText("Check that Tailscale is on", substring = true).assertDoesNotExist()
        button("Try again").performClick()
        pass(600)
        rule.onNodeWithText("This device still can't be checked. Checked 14:05.").assertIsDisplayed()
    }

    @Test fun not_connected_keeps_typing_and_try_again_always_answers() {
        show()
        rule.onNodeWithText("No connection to Nous").assertDoesNotExist()
        server.read = { null }
        server.news(null)
        rule.onNodeWithText("No connection to Nous").assertIsDisplayed()
        rule.onNodeWithText("Check that Tailscale is on, then try again. What you typed stays in the field below.").assertIsDisplayed()
        rule.onNodeWithText("Still not connected", substring = true).assertDoesNotExist()
        field().performTextInput("Add the tickets")
        button("Send").assertIsNotEnabled()

        // Lost at once, twice in the same minute: the second tap has an answer one can see, too.
        repeat(2) {
            button("Try again").assertHeightIsAtLeast(48.dp).performClick()
            rule.onNodeWithText("Checking").assertIsDisplayed()
            pass(600)
            rule.onNodeWithText("Still not connected. Checked 14:05.").assertIsDisplayed()
        }

        server.read = { awaitCancellation() }
        button("Try again").performClick()
        pass(5_000)
        rule.onNodeWithText("Checking").assertIsDisplayed()

        server.read = { page(QUESTION) }
        button("Try again").performClick()
        rule.onNodeWithText("No connection to Nous").assertDoesNotExist()
        field().assertTextEquals("Add the tickets", includeEditableText = true)
        button("Send").assertIsEnabled()
        assertEquals("only a tap on Send sends it", emptyList<String>(), server.sent)
    }

    @Test fun only_the_answer_to_a_tap_is_said_by_itself() {
        show { ChatNotice(chat) }
        server.read = { null }
        server.news(null)
        rule.waitForIdle()
        val quiet = polite().single()
        button("Try again").performClick()
        assertEquals("it says what changes in a part it knows", quiet.id, polite().single().id)
        pass(600)
        assertEquals("Still not connected. Checked 14:05.", polite().single().config[SemanticsProperties.Text].single().text)
        repeat(9) { pass(30_000); server.news(null); rule.waitForIdle() }   // the checks the app makes on its own
        rule.onNodeWithText("Still not connected. Checked 14:09.").assertIsDisplayed()
        assertEquals(0, polite().size)
    }

    // Chat off, not allowed, pair, sign in

    @Test fun not_allowed_shows_the_way_to_switch_it_on() {
        held.draft = "Add the tickets"
        val sentence = "In the dashboard, open Integrations, scroll to Devices and switch on Chat with Nous for this device."
        server.read = { refused(403, "DEVICE_CHAT_NOT_ALLOWED", sentence) }
        show()
        rule.onNodeWithText("Chat is off for this device").assertIsDisplayed()
        rule.onNodeWithText(sentence).assertIsDisplayed()
        rule.onAllNodes(hasSetTextAction()).assertCountEquals(0)
        rule.onAllNodesWithText("New chat", substring = true).assertCountEquals(0)

        repeat(2) {
            button("Check again").assertHeightIsAtLeast(48.dp).performClick()
            rule.onNodeWithText("Checking").assertIsDisplayed()
            pass(600)
            rule.onNodeWithText("Still off. Checked 14:05.").assertIsDisplayed()
        }
        button("Go to cards").performClick()
        assertEquals(1, cards)
        assertEquals("nothing here takes the pairing or the text away", emptyList<String>(), server.sent)

        server.read = { page(QUESTION) }
        button("Check again").performClick()
        field().assertTextEquals("Add the tickets", includeEditableText = true)
    }

    @Test fun each_state_has_its_words_with_and_without_a_sentence() {
        val answers = listOf(
            res(403, """{"error":"forbidden"}""") to listOf("Chat is off for this device", "The chat is not available on this device.", "Check again", "Go to cards"),
            refused(404, "CHAT_OFF", "Chat in the companion app is switched off.") to listOf("Chat is off", "Chat in the companion app is switched off.", "Check again"),
            res(404, """{"error":{"code":"CHAT_OFF"}}""") to listOf("Chat is off", "The chat is not available on this device.", "Check again"),
            res(200, "<html>Sign in</html>") to listOf("Sign in again", "The server asks you to sign in again.", "Check again"),
            res(404, "Not Found") to listOf("Chat is off", "Nous has no chat right now. What you have not sent stays on this device.", "Check again", "Go to cards"),
            refused(404, "NOT_FOUND", "No such page.") to listOf("Chat is off", "Nous has no chat right now. What you have not sent stays on this device.", "Check again", "Go to cards"),
        )
        server.read = { answers[0].first }   // no page first: a server that has given one has a chat
        show()
        for ((answer, words) in answers) {
            server.read = { answer }
            held.retry()
            for (w in words) rule.onNodeWithText(w).assertIsDisplayed()
            for (b in listOf("Check again", "Go to cards", "Open Settings")) rule.onAllNodesWithText(b).assertCountEquals(if (b in words) 1 else 0)
            rule.onAllNodes(hasSetTextAction()).assertCountEquals(0)
        }
    }

    @Test fun a_phone_that_is_not_paired_reads_what_to_do_in_the_app() {
        val sentence = "Sign in as the owner on the login page."
        paired = false
        server.read = { refused(403, "OWNER_PROOF_REQUIRED", sentence) }
        show()
        for (after in listOf("the server's answer", "Remove in the settings")) {
            rule.onNodeWithText("This device is not paired").assertIsDisplayed()
            rule.onNodeWithText("Pair this device in the app's settings to chat.").assertIsDisplayed()
            rule.onNodeWithText(sentence).assertDoesNotExist()
            rule.onAllNodes(hasSetTextAction()).assertCountEquals(0)
            held.forget()
        }
        button("Open Settings").performClick()
        assertEquals(1, settings)
    }

    @Test fun what_was_not_sent_outlives_a_chat_that_is_off() {
        server.send = { null }
        show()
        send("Add the tickets")
        server.read = { refused(404, "CHAT_OFF", "Chat in the companion app is switched off.") }
        held.retry()
        rule.onNodeWithText("Chat is off").assertIsDisplayed()
        rule.onNodeWithText("Not sent. Tap to try again").assertIsDisplayed()
        val tries = server.sent.size
        button("Check again").performClick()
        pass(600)
        assertEquals("Add the tickets", held.entries.single().text)
        server.read = { page(QUESTION) }
        button("Check again").performClick()
        field().assertIsDisplayed()
        assertEquals("checking sends nothing", tries, server.sent.size)
        rule.onNodeWithText("Not sent. Tap to try again").performClick()
        assertEquals(tries + 1, server.sent.size)
        assertFalse(server.sent.any { it.startsWith("DELETE") })
    }

    @Test fun a_refused_message_is_not_taken_back_while_there_is_no_field() {
        server.send = { refused(413, "TOO_LONG", "Too long.") }
        show()
        send("A long story")
        server.read = { refused(404, "CHAT_OFF", "Chat in the companion app is switched off.") }
        held.retry()
        rule.onNodeWithText("Chat is off").assertIsDisplayed()
        rule.onNodeWithText("Too long.").assertIsDisplayed().assertHasNoClickAction()

        server.read = { page(QUESTION) }
        button("Check again").performClick()
        rule.onNodeWithText("Too long.\nTap to change it").performClick()
        field().assertTextEquals("A long story", includeEditableText = true)
    }

    @Test @Config(qualifiers = "w360dp-h640dp-xxhdpi") fun at_200_percent_the_buttons_go_one_under_another() {
        val answer = refused(403, "DEVICE_CHAT_NOT_ALLOWED", "In the dashboard, open Integrations, scroll to Devices and switch on Chat with Nous for this device.")
        server.read = { answer }
        show { DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(2f)) { ChatClosed(chat, {}, {}) } }
        assertTrue(button("Go to cards").getBoundsInRoot().top >= button("Check again").getBoundsInRoot().bottom)
        assertEquals("as wide as each other", button("Check again").getBoundsInRoot().width.value, button("Go to cards").getBoundsInRoot().width.value, 0.5f)
    }

    @Test @Config(qualifiers = "w360dp-h640dp-xxhdpi") fun at_200_percent_no_word_of_the_notice_is_squeezed() {
        server.read = { null }
        show { DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(2f)) { Column { ChatNotice(chat) } } }
        assertTrue(button("Try again").getBoundsInRoot().top >= rule.onNodeWithText("No connection to Nous").getBoundsInRoot().bottom)
    }

    @Test fun in_the_dark_the_same_words() {
        server.send = { null }
        show(light = false)
        send("Add the tickets")
        server.read = { null }
        server.news(null)
        pass(61_000)
        for (w in listOf("Add the tickets", "Not sent. Tap to try again", "No connection to Nous", "Try again", "Send")) rule.onNodeWithText(w).assertIsDisplayed()
    }

    @Test fun the_field_keeps_its_name_only_while_it_is_empty() {
        show()
        rule.onNodeWithContentDescription("Message to Nous").assertIsDisplayed()
        field().performSemanticsAction(SemanticsActions.SetText) { it(AnnotatedString("Hello")) }
        rule.onNodeWithContentDescription("Message to Nous").assertDoesNotExist()
        field().assertTextEquals("Hello", includeEditableText = true)
    }
}
