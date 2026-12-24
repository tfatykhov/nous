package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.graphics.Bitmap
import android.os.Looper
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import okio.Buffer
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
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.TimeUnit

/** What Nous sees in its browser or on a computer, from the chat's answers and the pictures of a real socket. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LiveViewTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val asked = Collections.synchronizedList(mutableListOf<String>())
    private val tokens = Collections.synchronizedSet(mutableSetOf<String?>())
    @Volatile private var steps = ""
    @Volatile private var status = "running"
    @Volatile private var rev = 1
    @Volatile private var gone = false
    @Volatile private var broken = false
    @Volatile private var slow = 0L
    private val since = java.util.concurrent.ConcurrentHashMap<String, Long>()
    private val jpeg = Buffer().also { Bitmap.createBitmap(1280, 800, Bitmap.Config.ARGB_8888).compress(Bitmap.CompressFormat.JPEG, 80, it.outputStream()) }.readByteString()
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.target
                return when {
                    path.startsWith("/conversation/views/") -> {
                        asked += path.removePrefix("/conversation/views/"); since.putIfAbsent(path.substringAfterLast('/'), System.currentTimeMillis()); tokens += request.headers[DeviceToken.HEADER]
                        if (gone) MockResponse.Builder().code(410).build() else if (broken) MockResponse.Builder().code(503).build() else MockResponse.Builder().code(200).headersDelay(slow, TimeUnit.MILLISECONDS).setHeader("Content-Type", "image/jpeg").body(Buffer().write(jpeg)).build()
                    }
                    path.startsWith("/conversation/messages") -> MockResponse.Builder().code(200).body(
                        """{"rev":"r$rev","reset":false,"more":false,"messages":[
                           {"id":1,"role":"user","origin":"app","status":"done","parts":[{"type":"text","text":"Look"}],"at":"2026-12-23T12:00:00+00:00"},
                           {"id":2,"role":"assistant","origin":"app","status":"$status","reply_to":1,"parts":[],"at":"2026-12-23T12:00:01+00:00","steps":{"seconds":9,"items":[$steps]}}]}""",
                    ).apply { if ("seen=" in path) headersDelay(200, TimeUnit.MILLISECONDS) }.build()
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
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Tablet", null), base))
    }
    @After fun close() { rule.runOnUiThread { graph.chat.forget() }; server.close() }

    private fun step(kind: String, state: String, views: String = "") = """{"kind":"$kind","label":"Using it","detail":"To read the prices","state":"$state","seconds":4,"count":1${if (views.isEmpty()) "" else ""","views":[$views]"""}}"""
    private fun says(vararg items: String, ends: String = "running") { steps = items.joinToString(","); status = ends; rev++ }
    private fun start(at: Route = Route.Chat) { route = at; rule.setContent { CompanionApp(graph, route) { route = it } } }
    private fun wait(what: String, done: () -> Boolean) = try { rule.waitUntil(10_000) { shadowOf(Looper.getMainLooper()).idle(); done() } } catch (e: Throwable) { throw AssertionError("never: $what; asked $asked", e) }
    private fun there(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    private fun named(text: String) = rule.onAllNodesWithContentDescription(text).fetchSemanticsNodes().isNotEmpty()

    @Test fun on_a_phone_it_stands_under_its_step_and_the_pictures_stay_there_afterwards() {
        says(step("browser", "running"))
        start()
        wait("its place") { there("The page will appear here.") && there("What Nous sees now") }
        says(step("browser", "running", """{"run":"0123456789ab","count":3}"""))
        wait("the newest picture") { named("Nous's browser, picture 3") }
        assertEquals("only the newest", listOf("0123456789ab/3"), asked.toList()); assertEquals(setOf<String?>(SAMPLE_TOKEN), tokens.toSet())
        rule.onNodeWithContentDescription("Nous's browser, picture 3").getUnclippedBoundsInRoot().run { assertEquals(280f, width.value, 1f); assertEquals(175f, height.value, 1f) }
        rule.onNodeWithContentDescription("Nous's browser, picture 3").performClick()
        wait("large") { there("Picture 3 of 3") }
        rule.onNodeWithText("Next").assertIsNotEnabled()
        says(step("browser", "running", """{"run":"0123456789ab","count":4}"""))
        wait("it follows the newest") { there("Picture 4 of 4") }
        rule.onNodeWithText("Previous").performClick()
        wait("the one before") { there("Picture 3 of 4") }
        rule.onNodeWithText("Close").performClick()
        says(step("browser", "done", """{"run":"0123456789ab","count":4}"""), ends = "done")
        wait("the reply has ended") { there("Show steps") && !there("What Nous sees now") }
        rule.onNodeWithText("Show steps").performClick()
        wait("its pictures") { there("Show 4 pictures") }
        gone = true
        rule.onNodeWithText("Show 4 pictures").performClick()
        wait("the first of them") { there("Picture 1 of 4") && there("These pictures were kept for 7 days.") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun on_a_tablet_it_takes_the_column_until_something_else_is_wanted_there() {
        val screen = """{"run":"screen-0123456789ab","count":1,"source":"computer","width":1600,"height":900}"""
        says(step("service", "done", screen), step("think", "running"))
        start(Route.Inbox)
        wait("the column, between two steps too") { named("Nous's computer, picture 1") && there("Hide") && there("To read the prices") }
        assertFalse(there("What Nous sees now"))
        rule.onNodeWithContentDescription("Nous's computer, picture 1").getUnclippedBoundsInRoot().run { assertEquals(16 / 9f, width / height, 0.02f); assertTrue(left.value > 400) }
        rule.onNodeWithText("Cards").performClick()
        wait("the cards, and it stands under its step") { there("What Nous sees now") && !there("Hide") }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun from_settings_the_cards_are_the_cards() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start(Route.Settings)
        wait("Settings keeps the column") { there("What Nous sees now") && !there("Hide") }
        rule.onNodeWithText("Cards").performClick()
        rule.waitForIdle(); assertEquals(Route.Inbox, route); assertTrue(there("What Nous sees now") && !there("Hide"))
    }

    @Test fun a_lost_picture_is_asked_for_again() {
        broken = true
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("it was asked for") { asked.isNotEmpty() }
        broken = false
        wait("it comes without another one") { named("Nous's browser, picture 1") }
    }

    @Test fun large_on_a_slow_line_each_picture_comes_to_its_end_and_the_words_are_about_the_one_that_is_there() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("the first") { named("Nous's browser, picture 1") }
        rule.onNodeWithContentDescription("Nous's browser, picture 1").performClick()
        wait("large") { there("Picture 1 of 1") }
        slow = 700; asked.clear()
        val seen = mutableSetOf<String>(); var n = 1; var next = 0L
        wait("some of them, though each next one is there before the last has loaded") {
            if (System.currentTimeMillis() > next) { next = System.currentTimeMillis() + 400; n++; says(step("browser", "running", """{"run":"0123456789ab","count":$n}""")) }
            (2..n).forEach { i ->
                if (there("Picture $i of $n")) { seen += "$i"; assertTrue("picture $i is named before it can be there", since["$i"].let { it != null && System.currentTimeMillis() - it >= slow }) }
            }
            seen.size >= 3
        }
    }

    @Test @Config(qualifiers = "w1200dp-h800dp-land-mdpi") fun hidden_it_stays_away_for_this_reply() {
        says(step("browser", "running", """{"run":"0123456789ab","count":1}"""))
        start()
        wait("the column") { named("Nous's browser, picture 1") }
        rule.onNodeWithText("Hide").performClick()
        wait("the cards") { !named("Nous's browser, picture 1") }
        says(step("browser", "running", """{"run":"0123456789ab","count":2}"""))
        wait("the news of it") { graph.chat.messages.last().steps!!.items.single().views.single().count == 2 }
        rule.waitForIdle(); assertFalse(named("Nous's browser, picture 2") || there("What Nous sees now"))
    }
}
