package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import androidx.activity.OnBackPressedDispatcher
import androidx.activity.compose.LocalOnBackPressedDispatcherOwner
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.util.concurrent.TimeUnit

/** The chat as the place where the app starts and where Back leads, and what the other screens say about it. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatStartTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()

    private fun json(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun refusal(status: Int, code: String, words: String = "Words for $code.") = json(status, """{"error":{"code":"$code","message":"$words"}}""")
    private val page = json(200, """{"rev":"r1","reset":false,"more":false,"messages":[{"id":7,"role":"user","origin":"companion","status":"done","reply_to":null,
        "client_id":null,"session":"s","at":"2026-01-05T09:00:00+00:00","activity":null,"parts":[{"type":"text","text":"What is open?"}]}]}""")
    private val off = refusal(404, "CHAT_OFF")
    private val none = json(404, "Not Found")
    private val notAllowed = refusal(403, "DEVICE_CHAT_NOT_ALLOWED")
    private val broken = json(502, "")

    /** What Nous answers to a read of the chat. */
    @Volatile private var chat = page
    @Volatile private var voice = none
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) = when {
                "/conversation/" !in request.target -> json(200, "{}")
                request.target == "/conversation/voice" -> voice
                "seen=" in request.target -> json(200, """{"rev":"r1","reset":false,"more":false,"messages":[]}""").newBuilder().headersDelay(20, TimeUnit.SECONDS).build()
                else -> chat
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private var route by mutableStateOf<Route>(Route.Chat)
    private lateinit var graph: AppGraph
    private lateinit var back: OnBackPressedDispatcher

    @After fun close() { graph.engine.stop(); graph.chat.onScreen(false); server.close() }

    /** A paired phone with the card "s". */
    private fun graph() {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { it == "localhost" })
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","metadata":{"extensions":{"com_nous_title":"Lisbon"}},
            "components":[{"id":"root","component":"Text","text":"Words of the card"}]}}""").jsonObject)
        graph.store.connection = Connection.LIVE
    }

    private fun show(at: Route = Route.Chat) { route = at; rule.setContent {
        back = LocalOnBackPressedDispatcherOwner.current!!.onBackPressedDispatcher
        CompanionApp(graph, route) { route = it }
    } }

    private fun waitForChat(state: ChatState) { rule.waitUntil(5_000) { rule.waitForIdle(); graph.chat.state == state }; rule.waitForIdle() }
    /** Only the bar's items are named like this and can be pressed; "Cards" may go on with its count. */
    private fun open(name: String) { rule.onNode(hasContentDescription(name) and hasClickAction()).performClick(); rule.waitForIdle() }
    private fun goBack() { rule.runOnIdle { back.onBackPressed() }; rule.waitForIdle() }

    // -------------------------------------------------------------- the start

    /** The app opens on the cards, and whoever then taps "Chat" stays there and can ask again. */
    private fun opensOnTheCards(answer: MockResponse, state: ChatState) {
        chat = answer; graph(); show()
        waitForChat(state)
        assertEquals(Route.Inbox, route)
        assertFalse("Back leaves the app", back.hasEnabledCallbacks())
        open("Chat")
        waitForChat(state)
        assertEquals(Route.Chat, route)
        rule.onNodeWithText("Check again").performClick()
        waitForChat(state)
        assertEquals(Route.Chat, route)
    }
    @Test fun chat_off_at_the_start_opens_the_cards() = opensOnTheCards(off, ChatState.OFF)
    @Test fun a_server_without_a_chat_opens_the_cards() = opensOnTheCards(none, ChatState.NO_CHAT)

    /** What the chat says there tells how to switch it on. */
    @Test fun a_phone_that_may_not_chat_yet_stays_in_the_chat() {
        chat = notAllowed; graph(); show()
        waitForChat(ChatState.NOT_ALLOWED)
        assertEquals(Route.Chat, route)
        rule.onNodeWithText("Words for DEVICE_CHAT_NOT_ALLOWED.").assertExists()
        open("Settings")
        goBack()
        assertEquals(Route.Chat, route)
    }

    @Test fun what_is_not_sent_yet_keeps_the_app_in_the_chat() {
        chat = off; graph(); graph.chat.draft = "Als"; show()
        waitForChat(ChatState.OFF)
        assertEquals(Route.Chat, route)
    }

    @Test fun no_answer_at_the_start_stays_in_the_chat_and_a_later_one_moves_nobody() {
        chat = broken; graph(); show()
        waitForChat(ChatState.NOT_CONNECTED)
        assertEquals(Route.Chat, route)
        chat = off
        rule.onNodeWithText("Try again").performClick()
        waitForChat(ChatState.OFF)
        assertEquals(Route.Chat, route)
    }

    @Test fun once_a_page_was_read_nobody_is_moved_to_the_cards() {
        graph(); show()
        waitForChat(ChatState.LIVE)
        for ((answer, state) in listOf(none to ChatState.NOT_CONNECTED, off to ChatState.OFF)) {
            chat = answer
            rule.runOnIdle { graph.chat.retry() }
            waitForChat(state)
            assertEquals("$state", Route.Chat, route)
        }
    }

    @Test fun a_first_answer_that_comes_after_the_start_on_a_card_moves_nobody() {
        chat = off; graph(); show(Route.Surface("s"))
        rule.runOnIdle { route = Route.Chat }
        waitForChat(ChatState.OFF)
        assertEquals(Route.Chat, route)
    }

    @Test fun a_phone_that_is_not_paired_reads_how_to_chat() {
        chat = refusal(403, "OWNER_PROOF_REQUIRED", "Pair this device in the app's settings to chat.")
        graph(); graph.credential.clear(); show()
        waitForChat(ChatState.NOT_PAIRED)
        assertEquals(Route.Chat, route)
        rule.onNodeWithText("Pair this device in the app's settings to chat.").assertExists()
    }

    // ------------------------------------------------------------------- Back

    @Test fun back_goes_to_the_chat_and_from_there_out_of_the_app() {
        graph(); show()
        waitForChat(ChatState.LIVE)
        for (name in listOf("Cards", "Settings")) {
            open(name)
            goBack()
            assertEquals("from $name", Route.Chat, route)
        }
        assertFalse(back.hasEnabledCallbacks())
    }

    @Test fun back_from_a_card_returns_to_where_it_was_opened() {
        graph(); show()
        waitForChat(ChatState.LIVE)
        for (from in listOf(Route.Chat, Route.Inbox)) {
            rule.runOnIdle { route = Route.Surface("s", from) }
            goBack()
            assertEquals(from, route)
        }
        rule.onNodeWithText("Lisbon").performClick()   // in the list, where a card is opened without a word about the list
        rule.waitForIdle()
        goBack()
        assertEquals(Route.Inbox, route)
    }

    // ------------------------------------------- what the other screens say

    private fun settingsSay(answer: MockResponse, state: ChatState, pill: String) {
        chat = answer; graph(); show()
        waitForChat(state)
        open("Settings")
        rule.onNode(hasText("Chat with Nous") and hasText(pill)).assertExists()   // one stop for a screen reader
        rule.onNode(hasText("Answer cards") and hasText("Allowed")).assertExists()
        rule.onNodeWithText("You switch chat on or off in the dashboard: open Integrations, scroll to Devices.").assertExists()
    }
    @Test fun settings_say_that_this_phone_may_chat() = settingsSay(page, ChatState.LIVE, "Allowed")
    @Test fun a_reply_that_is_still_written_can_be_read_aloud_only_with_the_voice_from_nous_and_once_it_is_ready() {
        fun running(ready: Boolean) = json(200, """{"rev":"r${ready}","reset":false,"more":false,"messages":[{"id":8,"role":"assistant","origin":"companion","status":"running","reply_to":7,
            "client_id":null,"session":"s","at":"2026-01-05T09:00:00+00:00","activity":"writing","voice_ready":$ready,"parts":[{"type":"text","text":"The market is open. It"}]}]}""")
        val read = hasContentDescription("Read aloud"); val chosen = json(200, """{"provider":"deepgram","usable":true}""")
        voice = chosen; chat = running(false); graph(); show(); waitForChat(ChatState.LIVE)
        rule.waitUntil(5_000) { rule.waitForIdle(); graph.sounds.chosen != null }
        rule.onNode(read).assertDoesNotExist()
        chat = running(true); rule.runOnIdle { graph.chat.retry() }
        rule.waitUntil(5_000) { rule.onAllNodes(read).fetchSemanticsNodes().size == 1 }
        assertNull("nothing begins by itself", graph.sounds.reading)
        rule.onNode(read).performClick(); assertEquals(8L, graph.sounds.reading)
        rule.onNode(hasContentDescription("Stop reading")).performClick(); assertNull(graph.sounds.reading)
        voice = json(200, """{"provider":"device","usable":false}"""); open("Settings"); open("Chat")
        rule.waitUntil(5_000) { rule.onAllNodes(read).fetchSemanticsNodes().isEmpty() }
    }
    @Test fun settings_name_the_voice_that_reads_aloud_once_nous_has_said_it() {
        settingsSay(page, ChatState.LIVE, "Allowed")
        rule.onNodeWithText("Read aloud", substring = true).assertDoesNotExist()   // a Nous without the choice
        val change = " You change it in the dashboard: open Settings, then Companion app."
        for ((said, words) in listOf(
            "deepgram\",\"usable\":true" to "Read aloud uses the voice Vera and sends the text of the reply to Deepgram.", "device\",\"usable\":false" to "Read aloud uses the voice of this device.",
            "deepgram\",\"usable\":false" to "Deepgram is unavailable, so Read aloud uses the voice of this device.",
        )) {
            voice = json(200, """{"provider":"$said,"voice":"v","voices":[{"id":"v","name":"Vera"}]}""")
            open("Chat"); open("Settings")
            val costs = if ("Vera" in words) " Replies read by themselves count toward the daily limit too." else ""
            rule.waitUntil(5_000) { rule.onAllNodes(hasText(words + change + costs)).fetchSemanticsNodes().size == 1 }
        }
    }
    @Test fun settings_say_that_this_phone_may_not_chat() = settingsSay(notAllowed, ChatState.NOT_ALLOWED, "Not allowed")
    @Test fun settings_say_that_the_chat_is_off() = settingsSay(off, ChatState.OFF, "Off")
    @Test fun settings_do_not_guess() = settingsSay(broken, ChatState.NOT_CONNECTED, "Not known yet")

    @Test fun settings_and_the_pairing_screen_say_what_a_phone_needs_to_chat() {
        graph(); graph.credential.clear(); show(Route.Settings)
        rule.onNode(hasText("Chat with Nous") and hasText("Not allowed")).assertExists()
        rule.onNodeWithText("Pair this device").performClick()
        rule.onNodeWithText("To chat as well, switch on Chat with Nous for this device, also under Devices.", substring = true).assertExists()
    }

    @Test fun removing_warns_about_what_is_not_sent_only_while_there_is_some() {
        graph(); show(Route.Settings)
        val warning = rule.onNodeWithText("What you have not sent is deleted.", substring = true)
        rule.onNodeWithText("Remove this device").performScrollTo().performClick()
        rule.onNodeWithText("Cards and chat stop here", substring = true).assertExists()
        warning.assertDoesNotExist()
        rule.runOnIdle { graph.chat.draft = "  " }
        warning.assertDoesNotExist()
        rule.runOnIdle { graph.chat.draft = "Als" }
        warning.assertExists()
    }
}
