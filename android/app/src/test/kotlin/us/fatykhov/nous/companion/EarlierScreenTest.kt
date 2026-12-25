package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assert
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasScrollToNodeAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.isSelectable
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performScrollToNode
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTextReplacement
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.swipeUp
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import java.net.InetAddress
import java.time.LocalDate
import java.time.LocalTime
import java.time.ZoneId
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route

/** The current conversation alone in the chat, and the ones before it in "Earlier", against a real socket. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class EarlierScreenTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val asked = CopyOnWriteArrayList<String>()
    private val today = LocalDate.now()
    private fun at(day: LocalDate) = day.atTime(LocalTime.NOON).atZone(ZoneId.systemDefault()).toOffsetDateTime().toString()

    private fun text(words: String) = """{"type":"text","text":"$words"}"""
    private fun message(id: Int, role: String, session: String?, vararg parts: String, status: String = "done", origin: String = "phone") =
        """{"id":$id,"role":"$role","origin":"$origin","status":"$status","reply_to":null,"client_id":null,"session":${session?.let { "\"$it\"" }},"at":"${at(today)}","activity":null,"steps":null,"parts":[${parts.joinToString()}]}"""
    private val old = listOf(
        message(1, "user", "old", text("Plan the garden")),
        message(2, "assistant", "old", text("Here is a plan."),
            """{"type":"surface","surface_id":"nous:chat:approval:1","title":"Order the seeds","kind":"approval","state":"open"}""",
            """{"type":"surface","surface_id":"nous:chat:approval:2","title":"Order the pots","kind":"approval","state":"closed","message":"You approved this."}""",
            """{"type":"card","id":"q1","title":"Which day?","text":null,"fields":[],"buttons":[{"id":"a","label":"Monday"}],"open_until":"2099-01-01T00:00:00+00:00","state":"open"}""").replace("\"steps\":null", """"steps":{"seconds":9,"items":[{"kind":"read","label":"Read the notes","state":"done","seconds":4,"count":1}]}"""),
    )
    private val conversations = listOf(
        """{"session":"old","first":1,"at":"${at(today)}","messages":2,"title":"The garden","telegram":false}""",
        """{"session":"older","first":0,"at":"${at(today.minusDays(1))}","messages":1,"title":"A question from Telegram","telegram":true}""",
    )
    /** The status of the reply before the current conversation, or null when it is not in the answers. */
    @Volatile private var reply: String? = null
    @Volatile private var origin = "phone"
    @Volatile private var fresh = false
    @Volatile private var denied = false
    @Volatile private var signIn = false
    @Volatile private var off = false
    @Volatile private var away = false
    @Volatile private var lost = false
    /** The second page of the long conversation comes when this opens. */
    @Volatile private var gate: CountDownLatch? = null
    private val searched = CopyOnWriteArrayList<String>()
    private fun hit(id: Int, session: String, role: String, left: String, match: String, right: String, field: String = "text") =
        """{"id":$id,"session":"$session","at":"${at(today)}","role":"$role","current":${session == "now"},"field":"$field","left":"$left","match":"$match","right":"$right"}"""
    /** "plan" is found five times, the last time by a second request; "old" once, after four requests without a hit. */
    private fun found(body: String) = when {
        "before\":100" in body || "before\":4" in body -> """{"hits":[${hit(1, "old", "user", "", "Plan", " the garden")}],"before":null,"scanned_to":"${at(today)}"}"""
        "plan" in body -> """{"hits":[${hit(4, "now", "assistant", "Hi, how can I ", "help", "?")},${hit(161, "older", "assistant", "The last ", "line", "")},${hit(155, "older", "user", "", "seeds", ".png", "name")},${hit(150, "older", "user", "", "gone", "")}],"before":100,"scanned_to":"${at(today)}"}"""
        "some" in body -> """{"hits":[${hit(100 - searched.size, "older", "user", "", "some", "")}],"before":50,"scanned_to":"${at(today)}"}"""
        else -> """{"hits":[],"before":${if ("old" in body) 7 - (searched.size - 1) % 4 else null},"scanned_to":"${today.year}-01-03T12:00:00+00:00"}"""
    }
    /** The reply whose alert is tapped, and its conversation. */
    @Volatile private var tapped = 4 to "now"
    @Volatile private var late = 0L
    private fun now() = if (fresh) listOf(message(5, "new", null)) else
        listOfNotNull(reply?.let { message(2, "assistant", "old", text("Here is"), status = it, origin = origin) }) + message(3, "user", "now", text("Hello there")) + message(4, "assistant", "now", text("Hi, how can I help?"))
    private fun json(body: String) = MockResponse.Builder().code(200).body(body).build()
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.target
                asked += request.method + " " + path
                return when {
                    away -> MockResponse.Builder().code(503).build()
                    off && path.startsWith("/conversation") -> MockResponse.Builder().code(404).body("""{"error":{"code":"CHAT_OFF","message":"The chat is off."}}""").build()
                    signIn && path.startsWith("/conversation") -> MockResponse.Builder().code(302).addHeader("Location", "https://login.invalid/").build()
                    denied && path.startsWith("/conversation") -> MockResponse.Builder().code(403).body("""{"error":{"code":"DEVICE_CHAT_NOT_ALLOWED","message":"This device may not chat."}}""").build()
                    "limit=1&" in path -> tapped.let { (id, session) -> json("""{"rev":"r","start":${if (session == "now") 3 else id + 1},"reset":false,"more":true,"messages":[${message(id, "assistant", session, text("answer $id"))}]}""") }.newBuilder().headersDelay(late, TimeUnit.MILLISECONDS).build()
                    path.startsWith("/conversation/earlier") -> json("""{"conversations":${if ("from=" in path && "from=$today" !in path) emptyList() else conversations},"more":false}""")
                    path.startsWith("/conversation/days") -> json("""{"days":{"$today":1}}""")
                    lost && "after=160" in path -> MockResponse.Builder().code(503).build()
                    path.startsWith("/conversation/messages?session=older") -> { if ("after=160" in path) gate?.await(10, TimeUnit.SECONDS); json("""{"rev":"r","start":3,"reset":false,"more":${"after=0" in path},"messages":${if ("after=0" in path) (101..160).map { message(it, "assistant", "older", text("Line $it")) } else listOf(message(161, "assistant", "older", text("The last line")))}}""") }
                    path.startsWith("/conversation/messages?session=old&") -> json("""{"rev":"r","start":3,"reset":false,"more":false,"messages":$old}""")
                    path == "/conversation/search" -> { val body = request.body!!.utf8(); searched += body; if (lost) MockResponse.Builder().code(503).build() else json(found(body)) }
                    request.method == "POST" -> { if (path == "/conversation/new") fresh = true; MockResponse.Builder().code(202).body("""{"ok":true}""").build() }
                    path.startsWith("/conversation/messages") -> json("""{"rev":"r${now().size}$reply","start":${if (fresh) 5 else 3},"reset":false,"more":false,"messages":${now()}}""")
                        .newBuilder().apply { if ("seen=" in path) headersDelay(300, TimeUnit.MILLISECONDS) }.build()
                    else -> MockResponse.Builder().code(404).build()
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Chat)

    @Before fun paired() {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { true })
        val base = "http://localhost:${server.port}"
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
    }
    @After fun close() { rule.runOnUiThread { graph.chat.forget() }; server.close() }

    private fun start(at: Route = Route.Chat) { route = at; rule.setContent { CompanionApp(graph, route) { route = it } } }
    private fun wait(what: String, done: () -> Boolean) = try { rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); done() } } catch (e: Throwable) { throw AssertionError("never: $what", e) }
    private fun there(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    private fun named(text: String) = rule.onAllNodesWithContentDescription(text).fetchSemanticsNodes().isNotEmpty()
    private fun press(text: String) = rule.onNodeWithText(text).performClick()
    private fun systemBack() = rule.runOnUiThread { rule.activity.onBackPressedDispatcher.onBackPressed() }
    private fun posts() = asked.filter { it.startsWith("POST /conversation") }

    @Test fun on_a_phone_from_the_chat_to_a_conversation_and_back() {
        start()
        wait("the chat") { there("Hi, how can I help?") }
        rule.onNode(hasSetTextAction()).performTextInput("half a thought")
        press("Earlier")
        wait("the list") { there("The garden") }
        assertTrue(there("Today") && there("Yesterday") && there("2 messages") && there("1 message") && there("Telegram"))
        assertTrue("its news still comes", graph.chat.visible)
        press("The garden")
        wait("its messages") { there("Here is a plan.") }
        assertFalse("there is no field", rule.onAllNodes(hasSetTextAction()).fetchSemanticsNodes().isNotEmpty())
        assertTrue(there("Not answered") && there("You approved this."))
        assertFalse("a question of old has no buttons", there("Monday"))
        rule.onNode(hasText("Open in Cards")).performScrollTo().performClick()
        assertEquals(Route.Surface("nous:chat:approval:1", Route.Earlier("old")), route)
        rule.waitForIdle(); systemBack(); rule.waitForIdle()
        assertEquals(Route.Earlier("old"), route)
        press("Back"); assertEquals(Route.Earlier(), route)
        rule.waitForIdle(); systemBack(); rule.waitForIdle(); assertEquals(Route.Chat, route)
        wait("the draft") { there("half a thought") }
        assertEquals(listOf(3L, 4L), graph.chat.messages.map { it.id })
        assertEquals("reading sends nothing", emptyList<String>(), posts())
    }

    @Test fun its_steps_open_over_it_and_close_with_it() = stepsOver()
    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun its_steps_open_over_it_in_a_wide_window_too() = stepsOver()
    private fun stepsOver() {
        start(Route.Earlier("old"))
        wait("its messages") { there("Here is a plan.") }
        press("Details")
        wait("the steps, in a window of their own") { there("Read the notes") && there("What Nous did") }
        rule.onNodeWithText("What Nous did").assert(hasAnyAncestor(isDialog()))
        press("Close")
        rule.waitForIdle(); assertFalse(there("Read the notes")); assertEquals(Route.Earlier("old"), route)
        press("Details"); rule.waitForIdle(); assertTrue(there("Read the notes"))
        rule.runOnIdle { route = Route.Earlier("older") }
        wait("another conversation") { there("Line 101") && !there("Read the notes") }
    }

    @Test fun a_long_conversation_opens_at_its_first_message_and_goes_on() {
        start(Route.Earlier("older"))
        wait("its first message") { there("Line 101") }
        val further = { asked.count { "after=160" in it } }
        swipe(); rule.waitForIdle()
        assertEquals("far from the end nothing is asked for", 0, further())
        lost = true
        for (i in 1..20) if (!there("Could not load more messages.")) swipe()
        wait("a lost page is told at the end") { there("Could not load more messages.") }
        assertFalse("and not above what is being read", there("Could not load this conversation."))
        swipe(); rule.waitForIdle()
        assertEquals("it is not asked for again and again", 1, further())
        lost = false; gate = CountDownLatch(1)
        val before = rule.onNodeWithText("Line 160").getUnclippedBoundsInRoot().top
        press("Try again")
        wait("it is on its way") { further() == 2 }
        rule.waitForIdle(); assertEquals("nothing moves", before.value, rule.onNodeWithText("Line 160").getUnclippedBoundsInRoot().top.value, 0.5f)
        gate!!.countDown()
        wait("the rest") { graph.earlier.reader.rows.size == 61 }
        rule.waitForIdle(); assertEquals("nothing moves", before.value, rule.onNodeWithText("Line 160").getUnclippedBoundsInRoot().top.value, 0.5f)
        swipe(); assertTrue(there("The last line"))
        assertFalse(there("Show more messages"))
    }

    @Test fun the_next_page_comes_while_scrolling_and_moves_nothing() {
        gate = CountDownLatch(1)
        start(Route.Earlier("older"))
        wait("its first message") { there("Line 101") }
        for (i in 1..20) if (asked.none { "after=160" in it }) { swipe(300f); shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(50) }
        wait("the page is asked for") { asked.any { "after=160" in it } }
        rule.waitForIdle()
        val read = (101..160).first { there("Line $it") && rule.onNodeWithText("Line $it").getUnclippedBoundsInRoot().top > 200.dp }
        val before = rule.onNodeWithText("Line $read").getUnclippedBoundsInRoot().top
        gate!!.countDown()
        wait("the rest") { graph.earlier.reader.rows.size == 61 }
        rule.waitForIdle(); assertEquals("nothing moves", before.value, rule.onNodeWithText("Line $read").getUnclippedBoundsInRoot().top.value, 0.5f)
    }
    @Test fun a_page_on_its_way_is_not_waited_for_after_leaving() {
        gate = CountDownLatch(1)
        start(Route.Earlier("older"))
        wait("its first message") { there("Line 101") }
        for (i in 1..20) if (asked.none { "after=160" in it }) swipe()
        wait("the page is asked for") { asked.any { "after=160" in it } }
        rule.runOnIdle { route = Route.Chat }; wait("the chat") { there("Hi, how can I help?") }
        gate!!.countDown()
        for (i in 1..10) { Thread.sleep(50); shadowOf(Looper.getMainLooper()).idle() }
        assertEquals(60, graph.earlier.reader.rows.size); assertFalse(graph.earlier.reader.failed)
        rule.runOnIdle { route = Route.Earlier("older") }
        wait("it is read again") { asked.count { "session=older" in it && "after=0" in it } == 2 && !graph.earlier.reader.loading }
    }
    private fun swipe(by: Float = 600f) { rule.onNode(hasScrollToNodeAction()).performTouchInput { swipeUp(startY = height * 0.9f, endY = height * 0.9f - by, durationMillis = 400) }; rule.waitForIdle() }

    /** Settings cover a search and what it found, as a card does. */
    @Test fun back_from_the_settings_leads_to_the_found_message() {
        start(Route.Earlier()); wait("the list") { there("The garden") }
        look("plan"); wait("what was found") { there("5 messages found for \"plan\".") }
        press("The last line"); wait("it is open") { route == Route.Earlier("older") && there("The last line") && graph.past == null }
        rule.runOnIdle { route = Route.Settings }; wait("the settings") { there("Appearance") }
        rule.waitForIdle(); systemBack()
        wait("the message") { route == Route.Earlier("older") && there("The last line") }
        rule.waitForIdle(); systemBack(); wait("the search") { route == Route.Earlier() && there("5 messages found for \"plan\".") }
        rule.runOnIdle { route = Route.Settings }; rule.waitForIdle()
        rule.runOnIdle { route = Route.Chat }; wait("the chat") { there("Hi, how can I help?") }
        assertEquals("then it is over", "", graph.earlier.search.words)
        rule.runOnIdle { route = Route.Earlier() }; look("some"); wait("a search with more to come") { there("4 messages found so far for \"some\".") }
        val voices = { asked.count { it.endsWith("/conversation/voice") } }; val before = voices()
        rule.runOnIdle { route = Route.Settings }; wait("Settings know the voice") { voices() > before }   // so that one request alone meets the closed chat
        off = true; rule.runOnIdle { graph.earlier.search.more() }
        wait("a chat that is closed is closed behind Settings too") { graph.chat.state == ChatState.OFF }
        assertTrue(graph.earlier.search.run { words.isEmpty() && hits.isEmpty() && !on && !failed && !loading })
        rule.waitForIdle(); systemBack(); rule.waitForIdle(); assertEquals("without a chat to the cards", Route.Inbox, route)
        off = false
        rule.runOnIdle { route = Route.Earlier("old") }; wait("a conversation") { there("Here is a plan.") }
        rule.runOnIdle { route = Route.Settings }; rule.waitForIdle()
        rule.runOnIdle { graph.chat.forget() }
        rule.waitForIdle(); systemBack(); rule.waitForIdle()
        assertEquals("not to what may not be seen any more", Route.Chat, route)
    }

    @Test fun a_tapped_answer_is_shown_in_its_own_conversation_when_another_has_begun_since() {
        tapped = 161 to "older"; graph.tapped(161)   // as MainActivity does it
        start()
        wait("the answer, on the second page") { route == Route.Earlier("older") && there("The last line") }
        wait("it is led to") { graph.past == null }
        rule.waitForIdle(); systemBack(); rule.waitForIdle(); systemBack()
        wait("the chat, which leads nowhere again") { route == Route.Chat && there("Hi, how can I help?") && graph.answer == null }
        tapped = 4 to "now"; rule.runOnIdle { graph.tapped(4) }
        wait("one of the current conversation") { graph.answer == null && graph.past == null && asked.any { "after=3&limit=1&" in it } }   // answered, else the next tap changes nothing
        rule.waitForIdle(); assertEquals(Route.Chat, route)
        tapped = 4 to "old"; rule.runOnIdle { graph.tapped(4) }
        wait("one that the chat still holds, but whose conversation is over") { route == Route.Earlier("old") }
    }

    @Test fun of_two_tapped_answers_the_second_is_shown_also_when_the_first_was_not_found_yet() {
        start(); wait("the chat") { there("Hi, how can I help?") }
        late = 500
        rule.runOnIdle { graph.tapped(4) }; wait("the first is looked for") { asked.any { "after=3&limit=1&" in it } }
        assertEquals("it is not found yet", null to 4L, graph.past)
        tapped = 161 to "older"; rule.runOnIdle { graph.tapped(161) }
        wait("the second") { route == Route.Earlier("older") && there("The last line") }
    }

    @Test fun a_tapped_answer_that_the_chat_still_holds_is_shown_in_its_own_conversation_too() {
        start(); wait("the chat") { there("Hi, how can I help?") }
        rule.runOnIdle { route = Route.Settings }; wait("the settings") { !there("Hi, how can I help?") }
        tapped = 4 to "old"
        rule.runOnIdle { graph.tapped(4); route = Route.Chat }
        wait("its conversation") { route == Route.Earlier("old") }
    }

    @Test fun a_tapped_answer_is_looked_for_again_once_there_is_a_connection() {
        away = true; tapped = 2 to "old"; graph.tapped(2)
        start()
        wait("no connection") { graph.chat.state == ChatState.NOT_CONNECTED && asked.any { "/conversation" in it } }
        away = false; shadowOf(Looper.getMainLooper()).idleFor(5, TimeUnit.SECONDS)   // the pause before the next read
        wait("its conversation") { route == Route.Earlier("old") && there("Here is a plan.") }
    }

    private fun look(words: String) {
        rule.onNode(hasSetTextAction()).performTextReplacement(words)
        wait("the button") { there("Search") }
        press("Search")
    }
    private fun list() = rule.onNode(hasScrollToNodeAction())

    @Test fun words_are_searched_for_and_a_message_is_opened_where_it_stands() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        rule.onNodeWithText("Search").assertIsNotEnabled()
        look("plan")
        wait("what was found") { there("5 messages found for \"plan\".") }
        assertFalse("instead of the days and the list", there("The garden") || there("Yesterday"))
        assertTrue(there("Hi, how can I help?") && there("Current conversation") && there("File: seeds.png") && there("Nous") && there("You"))
        list().performScrollToNode(hasText("The last line")); press("The last line")
        wait("the message, on the second page") { route == Route.Earlier("older") && there("The last line") && graph.past == null }
        assertFalse(there("This message is no longer available."))
        press("Back"); assertEquals(Route.Earlier(), route)
        wait("what was found is still there") { there("The last line") }
        rule.onNode(hasText("The last line", substring = true) and isSelectable()).assertIsSelected()
        assertEquals("nobody asked again", 2, searched.size)
        list().performScrollToNode(hasSetTextAction()); assertTrue(there("5 messages found for \"plan\"."))
        press("Hi, how can I help?")
        wait("the current conversation, for reading") { route == Route.Earlier("now") && there("Current conversation") && there("Hello there") }
        press("Back"); rule.waitForIdle(); press("Clear")
        wait("the list again") { there("The garden") && there("Yesterday") }
        assertEquals("", graph.earlier.search.words)
        assertEquals("it sends nothing", listOf("POST /conversation/search"), posts().distinct())
    }

    @Test fun a_search_says_how_far_it_came_and_goes_when_earlier_is_left() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        look("a".repeat(121)); wait("too long") { there("Use up to 120 characters.") && there("The garden") }
        look("old tree"); wait("so far") { there("Nothing found for \"old tree\" back to 3 January.") && there("Show older") }
        press("Show older"); wait("one") { there("1 message found for \"old tree\".") && !there("Show older") }
        look("nothing"); wait("all") { there("No messages found for \"nothing\".") }
        val before = searched.size; rule.onNode(hasSetTextAction()).performTextReplacement("nothing else")
        wait("both the answer and the button") { there("No messages found for \"nothing\".") && there("Search") }
        assertEquals("not without a press", before, searched.size)
        look("some"); wait("a count with more to come") { there("4 messages found so far for \"some\".") }
        lost = true; look("tree"); wait("lost") { there("Could not search for \"tree\".") }
        lost = false; press("Try again"); wait("again") { there("No messages found for \"tree\".") }
        press("Back"); assertEquals(Route.Chat, route); rule.waitForIdle()
        assertEquals("" to false, graph.earlier.search.run { words to on })
    }

    @Test fun a_message_that_is_gone_is_said_to_be() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        look("plan"); wait("what was found") { there("5 messages found for \"plan\".") }
        assertTrue(there("Current conversation")); rule.runOnIdle { fresh = true }; wait("another one began") { graph.chat.start == 5L && !there("Current conversation") }
        rule.runOnIdle { graph.earlier.search.open(graph.earlier.search.hits.first().copy(id = 99, session = "older")); graph.past = "older" to 99L; route = Route.Earlier("older") }
        wait("that it is gone") { there("This message is no longer available.") && there("Line 101") }
        assertEquals("the pages after it are not read for it", 60, graph.earlier.reader.rows.size)
    }

    @Test fun the_way_to_a_message_ends_when_its_conversation_is_left() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        away = true
        rule.runOnIdle { graph.past = "older" to 161L; route = Route.Earlier("older") }
        wait("that it could not be read") { there("Could not load this conversation.") }
        assertFalse(there("Line 101"))
        rule.waitForIdle(); systemBack(); rule.waitForIdle()
        assertEquals(Route.Earlier() to null, route to graph.past)
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun in_a_wide_window_what_was_found_stands_beside_its_conversation() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        look("plan"); wait("what was found") { there("5 messages found for \"plan\".") && there("Choose a message to read.") }
        press("The last line")
        wait("its conversation") { rule.onAllNodesWithText("The last line").fetchSemanticsNodes().size == 2 }
        for (end in listOf({ press("Clear") }, { rule.onNode(hasSetTextAction()).performTextReplacement(" ") })) {
            if (!graph.earlier.search.on) { look("plan"); wait("once more") { there("5 messages found for \"plan\".") }; press("The last line"); wait("it is open") { route == Route.Earlier("older") } }
            end()
            wait("both go") { route == Route.Earlier() && there("The garden") && there("Choose a conversation to read.") }
        }
        look("plan"); wait("what was found") { there("5 messages found for \"plan\".") }
        denied = true
        wait("the words go with the permission") { there("Check again") && graph.earlier.search.run { words.isEmpty() && hits.isEmpty() } }
    }

    @Test fun a_chat_that_is_off_keeps_nothing_that_was_found_and_a_lost_connection_does() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        look("plan"); wait("what was found") { there("5 messages found for \"plan\".") }
        away = true; wait("no connection") { graph.chat.state == ChatState.NOT_CONNECTED }
        assertTrue(there("5 messages found for \"plan\"."))
        rule.runOnIdle { graph.past = "older" to 161L }
        off = true; away = false; rule.runOnIdle { graph.chat.retry() }
        wait("off") { graph.chat.state == ChatState.OFF }
        assertEquals(listOf("", false, null), graph.earlier.search.run { listOf(words, on, graph.past) })
    }

    @Test fun a_day_is_chosen_in_the_calendar() {
        start(Route.Earlier())
        wait("the list") { there("The garden") }
        rule.onNode(hasText("Yesterday") and hasClickAction()).performClick()
        wait("nothing on that day") { there("No conversations on these days.") }
        press("Choose dates")
        rule.runOnIdle { graph.earlier.count(java.time.YearMonth.from(today), ZoneId.systemDefault()) }
        // It opens at the days chosen before, which can lie in the month before.
        if (today.dayOfMonth == 1) rule.onNodeWithContentDescription("Next month").performClick()
        wait("the day") { named("Today, 1 conversation") }
        rule.onNodeWithContentDescription("Next month").assertIsNotEnabled()
        rule.onNodeWithContentDescription("Today, 1 conversation").performClick().assertIsSelected()
        press("Show conversations")
        wait("the list of that day") { there("The garden") }
        assertTrue(asked.any { it.contains("&from=$today&to=$today") })
        assertFalse("the calendar has gone", named("Next month"))
        press("Show all")
        rule.waitForIdle(); assertEquals(null, graph.earlier.days)
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun in_a_wide_window_list_and_conversation_stand_side_by_side() {
        start()
        wait("the chat") { there("Hi, how can I help?") }
        press("Earlier")
        wait("the list") { there("The garden") }
        assertTrue(there("Choose a conversation to read."))
        assertFalse("the chat has made room", there("Hi, how can I help?"))
        rule.onNode(hasContentDescription("Chat") and isSelectable()).assertIsSelected()
        press("The garden")
        wait("its messages") { there("Here is a plan.") }
        assertTrue("the list is still there", there("A question from Telegram"))
        assertFalse(there("Hide"))
        rule.waitForIdle(); systemBack(); rule.waitForIdle()
        assertEquals(Route.Chat, route)
        wait("the chat again") { there("Hi, how can I help?") && graph.chat.visible }
    }

    @Test fun a_new_chat_is_empty_and_the_old_reply_can_be_shown_or_stopped() {
        reply = "running"
        start()
        val words = "Nous is still answering in the previous conversation."
        wait("the notice") { there(words) }
        assertFalse(there("Here is"))
        rule.onNodeWithContentDescription("Stop the reply in the previous conversation").performClick()
        wait("the stop") { posts() == listOf("POST /conversation/messages/2/stop") }
        rule.onNodeWithContentDescription("Show the previous conversation").performClick()
        wait("its messages") { there("Here is a plan.") }
        assertEquals(Route.Earlier("old"), route)
        val reads = asked.count { "session=old" in it }
        reply = "stopped"
        wait("the end of the reply is read") { asked.count { "session=old" in it } > reads }
        rule.runOnIdle { route = Route.Chat }
        wait("the chat") { there("Hi, how can I help?") }
        press("New chat")
        wait("an empty chat") { graph.chat.start == 5L && !there("Hi, how can I help?") }
        assertFalse("no line for it", rule.onAllNodesWithText("New chat", substring = true).fetchSemanticsNodes().size > 1)
        rule.onNodeWithText("New chat").assertIsNotEnabled()
    }

    @Test fun without_the_permission_nothing_is_left_and_a_check_brings_it_back() {
        start(Route.Earlier("old"))
        wait("its messages") { there("Here is a plan.") }
        denied = true
        wait("the notice") { there("Check again") }
        assertEquals(ChatState.NOT_ALLOWED, graph.chat.state)
        assertFalse(there("Here is a plan."))
        denied = false
        press("Check again")
        wait("its messages again") { there("Here is a plan.") }
    }

    @Test fun while_the_chat_asks_for_a_sign_in_not_even_the_title_is_shown() {
        start(Route.Earlier()); wait("the list") { there("The garden") }
        press("The garden"); wait("its messages") { there("Here is a plan.") && there("The garden") }
        signIn = true
        wait("the notice") { graph.chat.state == ChatState.SIGN_IN }
        rule.waitForIdle(); assertFalse(there("The garden")); assertTrue(there("Earlier conversation"))
        assertTrue("nothing can come back without a connection", graph.earlier.run { list.rows.isEmpty() && reader.rows.isEmpty() })
        signIn = false; rule.runOnIdle { graph.chat.retry() }
        wait("all of it is read again") { there("Here is a plan.") }
    }

    @Test fun a_reply_for_telegram_has_no_stop_and_history_goes_with_the_permission() {
        reply = "running"; origin = "telegram"
        start()
        wait("the notice") { there("Nous is still answering in the previous conversation. That reply is for Telegram and can't be stopped here.") }
        assertFalse(named("Stop the reply in the previous conversation"))
        press("Earlier")
        wait("the list") { graph.earlier.list.rows.size == 2 }
        rule.runOnIdle { graph.chat.forget() }
        assertEquals(ChatState.NOT_PAIRED, graph.chat.state)
        assertEquals(emptyList<Any>(), graph.earlier.list.rows)
        wait("the way to the settings") { there("Open Settings") }
    }
}
