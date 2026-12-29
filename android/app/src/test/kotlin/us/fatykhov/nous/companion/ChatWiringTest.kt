package us.fatykhov.nous.companion

import android.app.NotificationManager
import android.content.Context
import android.content.pm.ApplicationInfo
import android.net.ConnectivityManager
import android.os.Looper
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.launch
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowNetwork
import us.fatykhov.nous.companion.data.People
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.ui.ChatPlace
import us.fatykhov.nous.companion.ui.ChatScreen
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.SurfaceScreen
import us.fatykhov.nous.companion.ui.Themes
import java.io.File
import java.net.InetAddress
import java.time.Duration
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import kotlin.concurrent.thread

private const val FIRST = "GET /conversation/messages?tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1"
/** The read that Nous answers when there is news. */
private const val WAITING = "GET /conversation/messages?after=7&seen=r1&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1"

private const val CARD_LIST = "GET /a2ui/surfaces"
private const val CARD = """{"createSurface":{"surfaceId":"s1","catalogId":"c","components":[{"id":"root","component":"Text","text":"May I?"}]}}"""

/** A server with one open card, whose stream stays open for a minute. */
private fun cards(line: String) = when {
    line == CARD_LIST -> answer(200, """{"latest_seq":1,"surfaces":[{"surface_id":"s1"}]}""")
    line == "$CARD_LIST/s1" -> answer(200, CARD)
    line.startsWith("GET /a2ui/stream") -> MockResponse.Builder().body(":\n".repeat(300)).throttleBody(1, 100, TimeUnit.MILLISECONDS).build()
    else -> null
}
private fun answer(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
private fun refusal(code: String, status: Int = 403) = answer(status, """{"error":{"code":"$code","message":"Words for $code."}}""")
private fun page(rev: String, id: Long, more: Boolean = false) = answer(200, """{"rev":"$rev","reset":false,"more":$more,"messages":[
    {"id":$id,"role":"user","origin":"companion","status":"done","reply_to":null,"client_id":null,"session":"s","at":"2026-01-05T09:00:00+00:00",
     "activity":null,"parts":[{"type":"text","text":"What is open?"}]}]}""")

/**
 * The chat inside the app, against a server that can hold its answers: how long a read may wait, when it is asked
 * again, and that nothing of the chat or the cards outlives the pairing.
 */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatWiringTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val pairingFile = File(ctx.noBackupFilesDir, "device.properties")
    private val chatFiles get() = ctx.noBackupFilesDir.list().orEmpty().filter { it.startsWith("chat") }
    private val lastCrash: File = lastCrash(Home(ctx))

    private val seen = CopyOnWriteArrayList<RecordedRequest>()
    private val RecordedRequest.line get() = "$method $target"
    /** What the chat has asked for, in order. */
    private val asked get() = seen.map { it.line }.filter { "/conversation/" in it }
    /** Replaced by a test that needs other answers. */
    @Volatile private var reply: (String) -> MockResponse? = { null }
    /** What is held gets its answer when this opens. */
    @Volatile private var gate = CountDownLatch(1)
    private fun held(answer: MockResponse): MockResponse { gate.await(30, TimeUnit.SECONDS); return answer }

    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                seen += request
                val line = request.line
                return reply(line) ?: when {
                    line == FIRST -> page("r1", 7)
                    line.startsWith("GET /conversation/") -> held(page("r2", 8))
                    line.startsWith("POST /conversation/") -> held(answer(202, """{"id":9}"""))
                    line == "GET /a2ui/surfaces" -> answer(200, """{"latest_seq":0,"surfaces":[]}""")
                    else -> answer(200, "{}")
                }
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private var graph: AppGraph? = null

    @After fun close() {
        graph?.let { it.engine.stop(); it.chat.onScreen(false); ProcessLifecycleOwner.get().lifecycle.removeObserver(it.lifecycle) }
        gate.countDown(); server.close()
    }

    /** A paired phone. */
    private fun graph(): AppGraph {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        return AppGraph(ctx, FakeBox()).also {
            graph = it; it.settings.baseUrl = base
            assertTrue(it.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
        }
    }

    /** ... in the middle of a talk: one message read, a read that waits for news, two messages tapped and a third half typed. */
    private fun talking(): AppGraph = graph().also {
        gate = CountDownLatch(1); seen.clear()
        it.chat.onScreen(true)
        idleMainUntil("a read waits for news") { WAITING in asked }
        for (text in listOf("Yes", "And this")) { it.chat.draft = text; it.chat.send() }
        it.chat.draft = "Als"
        idleMainUntil("the first of the two is on its way") { asked.any { it.startsWith("POST") } }   // the second waits for its answer
        assertEquals(1, it.chat.messages.size); assertEquals(2, it.chat.entries.size); assertEquals(listOf("chat.json"), chatFiles)
    }

    /** ... that shows a card and its notification, and keeps the record of a crash. */
    private fun AppGraph.withCard() = also {
        store.apply(null, Json.parseToJsonElement(CARD).jsonObject)
        Notifications.post(Home(ctx), "s1", "May I?", "Two filters", priority = 2, expiresAt = null)
        lastCrash.writeText("java.lang.IllegalStateException")
        assertCards("before", 1)
    }

    private fun AppGraph.assertCards(what: String, count: Int) = assertEquals("$what: cards, notifications, crash records", listOf(count, count, count),
        listOf(store.surfaces.size, ctx.getSystemService(NotificationManager::class.java).activeNotifications.size, if (lastCrash.exists()) 1 else 0))

    /** Runs the main looper, where the app's own scope resumes, until [done]. */
    private fun idleMainUntil(what: String, seconds: Int = 5, done: () -> Boolean) {
        val end = System.nanoTime() + seconds * 1_000_000_000L
        while (!done() && System.nanoTime() < end) { shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(10) }
        assertTrue(what, done())
    }

    /** Time for what is on its way, and no pause of the app ends. */
    private fun idleMainForNow() = repeat(20) { shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(20) }

    /** Every pause of the app is over after this: two minutes for the main looper, half a second for an answer on its way. */
    private fun idleMainForLong() = repeat(24) { shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(5)); Thread.sleep(20) }

    private fun assertNoChat(g: AppGraph, way: String) {
        assertEquals(way, listOf<Any>(emptyList<Any>(), emptyList<Any>(), ""), listOf(g.chat.messages, g.chat.entries, g.chat.draft))
        assertEquals(way, emptyList<String>(), chatFiles)
    }

    // ------------------------------------------------------------------- reading

    @Test fun a_read_held_22_seconds_is_not_cut_and_one_without_seen_gives_up_at_15() {
        reply = { line ->
            when (line) {
                FIRST -> page("r1", 7, more = true)
                WAITING, "GET /conversation/messages?before=7&tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1" -> { Thread.sleep(22_000); page("r2", 8) }
                else -> null
            }
        }
        val chat = graph().chat
        chat.onScreen(true)
        idleMainUntil("a read waits for news") { WAITING in asked }
        val start = System.nanoTime()
        chat.loadOlder()
        idleMainUntil("the read without seen gives up before its answer comes", seconds = 20) { !chat.loadingOlder }
        assertTrue("and not too soon", System.nanoTime() - start > 14_500_000_000)
        idleMainUntil("the news arrive", seconds = 15) { chat.messages.map { it.id } == listOf(7L, 8L) }
        assertEquals("on the read that waited for them", 1, asked.count { it == WAITING })
    }

    @Test fun a_network_change_restarts_the_read() {
        val g = graph()
        val people = People(ctx) { _, _ -> g }
        people.install()
        ProcessLifecycleOwner.get().lifecycle.removeObserver(people)   // or it would connect in a later test
        val heard = shadowOf(ctx.getSystemService(ConnectivityManager::class.java)).networkCallbacks.single()
        // Android calls it on a thread of its own.
        fun networkChanges(by: ConnectivityManager.NetworkCallback.() -> Unit) = thread { heard.by() }.join()
        networkChanges { onAvailable(ShadowNetwork.newInstance(1)) }
        idleMainForLong()
        assertEquals("nothing is read off screen", emptyList<String>(), asked)

        g.chat.onScreen(true)
        idleMainUntil("a read waits for news") { asked == listOf(FIRST, WAITING) }
        networkChanges { onLost(ShadowNetwork.newInstance(1)) }
        idleMainUntil("it is asked again at once") { asked == listOf(FIRST, WAITING, WAITING) }
        networkChanges { onAvailable(ShadowNetwork.newInstance(2)) }
        idleMainUntil("and again") { asked == listOf(FIRST, WAITING, WAITING, WAITING) }
    }

    @Test fun a_chat_without_an_answer_is_read_at_once_when_the_cards_are_back() {
        reply = { if ("/conversation/" in it) answer(502, "") else null }
        val g = graph()
        g.lifecycle.install()
        g.chat.onScreen(true)
        idleMainUntil("the chat has no answer") { g.chat.state == ChatState.NOT_CONNECTED }
        reply = { null }
        g.store.connection = Connection.LIVE
        idleMainUntil("its pause does not run to the end") { asked == listOf(FIRST, FIRST, WAITING) }   // the main looper's clock stands still

        g.store.connection = Connection.RESYNCING
        g.store.connection = Connection.LIVE
        idleMainForNow()
        assertEquals("a read that waits for news goes on", listOf(FIRST, FIRST, WAITING), asked)
    }

    @Test fun what_shows_the_chat_is_drawn_again_and_what_shows_the_cards_is_not() {
        val g = AppGraph(ctx, FakeBox())
        var cardsDrawn = 0
        rule.setContent { Draft(g); Cards(g) { cardsDrawn++ } }
        rule.runOnIdle { cardsDrawn = 0; g.chat.draft = "Yes" }
        rule.onNodeWithText("Draft: Yes").assertExists()
        assertEquals(0, cardsDrawn)
    }

    // -------------------------------------------------- what stays on the phone

    @Test fun a_refusal_of_the_chat_alone_keeps_the_pairing_and_the_cards() {
        val login = "<html><body>Sign in</body></html>"
        val answers = listOf(
            answer(403, """{"error":"forbidden"}""") to ChatState.NOT_ALLOWED,
            refusal("DEVICE_CHAT_NOT_ALLOWED") to ChatState.NOT_ALLOWED,
            refusal("CHAT_OFF", 404) to ChatState.OFF,
            answer(403, login) to ChatState.NOT_ALLOWED,
            answer(401, login) to ChatState.SIGN_IN,
            answer(302, "") to ChatState.SIGN_IN,
            answer(200, login) to ChatState.SIGN_IN,
        )
        for ((answer, state) in answers) {
            reply = { answer }
            val g = graph().withCard()
            g.chat.draft = "Yes"
            g.chat.onScreen(true)
            idleMainUntil("$state after ${answer.status}") { g.chat.state == state }
            assertEquals("the pairing was on the request", SAMPLE_TOKEN, seen.last().headers[DeviceToken.HEADER])
            assertNotNull("${answer.status}", g.credential.pairedFor(base))
            assertEquals("Yes", g.chat.draft)
            g.assertCards("${answer.status}", 1)
        }
    }

    @Test fun removing_the_phone_or_a_rejected_token_leaves_no_chat_and_no_card() {
        val ways = mapOf<String, (AppGraph) -> Unit>(
            "Unpair" to { it.pairing.unpair() },
            "Disconnect" to { it.pairing.disconnect { } },
            "a rejected token" to { g ->
                reply = { if (it == "GET /a2ui/surfaces") refusal("DEVICE_TOKEN_REJECTED") else null }
                g.engine.connect()   // the cards ask, not the chat
            },
        )
        for ((way, remove) in ways) {
            val g = talking().withCard()
            val before = asked
            remove(g)
            idleMainUntil("$way ends the pairing") { g.credential.pairedFor(base) == null }
            gate.countDown()   // now the answers come in that were on their way
            idleMainForLong()
            assertNoChat(g, way)
            g.assertCards(way, 0)
            assertEquals("$way, nothing more is asked or sent", before, asked)
            assertEquals(way, ChatState.NOT_PAIRED, g.chat.state)
            g.engine.stop()
        }
    }

    @Test fun a_token_rejected_on_the_chats_own_read_leaves_no_card_either() {
        reply = { refusal("DEVICE_TOKEN_REJECTED") }
        val g = graph().withCard()
        g.chat.onScreen(true)
        idleMainUntil("the pairing ends") { g.credential.pairedFor(base) == null }
        idleMainForNow()
        g.assertCards("the chat", 0)
    }

    @Test fun a_token_rejected_on_the_chats_read_ends_the_reading_of_the_cards() {
        reply = { if (it == FIRST) refusal("DEVICE_TOKEN_REJECTED") else if (it == "$CARD_LIST/s1") held(answer(200, CARD)) else cards(it) }
        val g = graph().withCard()
        g.engine.connect()
        idleMainUntil("a card is on its way") { seen.any { it.line == "$CARD_LIST/s1" } }
        g.chat.onScreen(true)
        idleMainUntil("the pairing ends") { g.credential.pairedFor(base) == null }
        gate.countDown()
        idleMainForLong()
        g.assertCards("the late answer", 0)
        assertEquals(Refusal.TOKEN_REJECTED, g.engine.refused)
        assertEquals("the cards are not read again", 1, seen.count { it.line == CARD_LIST })
    }

    @Test fun an_open_card_says_that_the_phone_is_no_longer_paired() {
        reply = { if (it == "POST /a2ui/action") refusal("DEVICE_TOKEN_REJECTED") else cards(it) }
        val g = graph()
        rule.setContent { NousThemed(Themes.nousDefault) { SurfaceScreen(g, "s1") { } } }
        g.engine.connect()
        idleMainUntil("the card is live") { g.store.connection == Connection.LIVE }
        rule.onNodeWithText("May I?").assertExists()
        g.mainScope.launch { g.engine.postAction("s1", "approval.choose", "root", JsonObject(emptyMap())) }
        idleMainUntil("the pairing ends") { g.credential.pairedFor(base) == null }
        idleMainForNow()
        rule.onNodeWithText(PairingWords.INBOX_UNPAIRED_TITLE).assertExists()
        assertEquals(0, g.store.surfaces.size)
        assertEquals("the cards are not read again", 1, seen.count { it.line == CARD_LIST })
    }

    @Test fun after_unpair_the_cards_are_read_again_without_the_token() {
        reply = ::cards
        val g = graph()
        g.lifecycle.inForeground = true
        g.engine.connect()
        idleMainUntil("the cards are live") { g.store.connection == Connection.LIVE }
        g.pairing.unpair()
        idleMainUntil("they are live again") { !g.pairing.state.busy && seen.count { it.line == CARD_LIST } == 2 && g.store.connection == Connection.LIVE }
        assertNull(seen.last { it.line == CARD_LIST }.headers[DeviceToken.HEADER])
        assertNull(g.engine.refused)
        assertEquals(1, g.store.surfaces.size)
    }

    @Test fun nothing_is_sent_while_the_server_is_asked_to_remove_the_phone() {
        for ((way, remove) in mapOf<String, (AppGraph) -> Unit>("Unpair" to { it.pairing.unpair() }, "Disconnect" to { it.pairing.disconnect { } })) {
            val removal = CountDownLatch(1)
            reply = {
                when {
                    it.startsWith("DELETE") -> { removal.await(10, TimeUnit.SECONDS); answer(200, "{}") }
                    it.startsWith("POST /conversation/") -> answer(503, "")   // so the message waits for its next try
                    else -> null
                }
            }
            val g = talking()
            val before = asked
            remove(g)
            idleMainUntil("$way has asked the server") { seen.any { it.method == "DELETE" } }
            gate.countDown()
            shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(4))   // the next try would be due, and the removal's own limit is not over
            idleMainForNow()
            assertNotNull("$way still waits", g.credential.pairedFor(base))
            assertEquals("$way, nothing more is asked or sent", before, asked)
            assertNoChat(g, way)
            removal.countDown()
            idleMainUntil("$way is done") { !g.pairing.state.busy }
        }
    }

    @Test fun a_look_at_the_chat_while_the_phone_is_being_removed_brings_nothing_back() {
        val removal = CountDownLatch(1)
        reply = { if (it.startsWith("DELETE")) { removal.await(10, TimeUnit.SECONDS); answer(200, "{}") } else null }
        val g = talking()
        g.chat.onScreen(false)   // the person is in Settings
        g.pairing.disconnect { }
        idleMainUntil("the server is asked") { seen.any { it.method == "DELETE" } }
        val before = asked
        rule.setContent { NousThemed(Themes.day) { ChatScreen(g, remember { ChatPlace() }, {}, {}, {}) } }
        idleMainForNow()
        assertEquals("nothing is read", before, asked)
        assertNoChat(g, "while it is removed")
        removal.countDown()
        idleMainUntil("it is removed") { !g.pairing.state.busy }
    }

    @Test fun a_new_pairing_does_not_keep_the_chat_of_the_one_before() {
        val g = talking()
        val changedOn = CopyOnWriteArrayList<Thread>()
        g.chat.onChange { changedOn += Thread.currentThread() }
        reply = ::cards
        thread { g.credential.clear(onlyIf = SAMPLE_TOKEN) }.join()   // a refused token is dropped off the main thread
        assertTrue(g.credential.save(Paired(SAMPLE_TOKEN, "d-2", "Pixel", null), base))
        g.engine.connect()   // as Pair does
        idleMainUntil("the new cards are live") { g.store.connection == Connection.LIVE }
        assertNoChat(g, "paired again at once")
        assertEquals("the cards of the new one are read and stay", listOf(null, Connection.LIVE, 1), listOf(g.engine.refused, g.store.connection, g.store.surfaces.size))
        assertEquals("the chat belongs to the main thread", setOf(Looper.getMainLooper().thread), changedOn.toSet())
    }

    /** Android can end the app between the end of a pairing and what follows from it. */
    @Test fun a_start_without_a_pairing_finds_no_chat() {
        talking().chat.onScreen(false)
        val unreadable = AppGraph(ctx, FakeBox(failOpen = true))   // the key fails this time, but nobody has ended the pairing
        assertNull(unreadable.credential.pairedFor(base))
        assertEquals("Als", unreadable.chat.draft)

        assertTrue(pairingFile.delete())
        assertNoChat(AppGraph(ctx, FakeBox()), "the next start")
    }
}

@Composable private fun Draft(g: AppGraph) = Text("Draft: ${g.chat.draft}")
@Composable private fun Cards(g: AppGraph, drawn: () -> Unit) { g.store.surfaces.size; drawn() }
