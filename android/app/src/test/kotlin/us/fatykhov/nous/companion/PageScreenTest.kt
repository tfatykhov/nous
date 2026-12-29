package us.fatykhov.nous.companion

import android.content.Context
import android.content.pm.ApplicationInfo
import android.content.pm.PackageInfo
import android.net.Uri
import android.view.View
import android.view.ViewGroup
import android.view.inspector.WindowInspector
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebView
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.isEnabled
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.core.app.ApplicationProvider
import java.net.InetAddress
import java.util.concurrent.TimeUnit
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNotSame
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowWebSettings
import org.robolectric.shadows.ShadowWebView
import org.robolectric.util.ReflectionHelpers
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.PageCheck
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.pageLink

private const val ID = "owner:nous:page:garden"
private const val PATH = "/a2ui/pages/owner%3Anous%3Apage%3Agarden/3"

/** A page that Nous made: its card, its own screen, and what its web view gets, which is this page of this Nous and nothing else. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
class PageScreenTest {
    @get:Rule val rule = createComposeRule()
    private val app = ApplicationProvider.getApplicationContext<TestApp>()
    private lateinit var graph: AppGraph
    private val nous = MockWebServer()
    private var rules = mapOf("Content-Security-Policy" to "sandbox allow-scripts; default-src 'none'; script-src 'x'", "Connection-Allowlist" to "()", "Permissions-Policy" to "camera=()", "X-Content-Type-Options" to "nosniff")
    private var code = 200
    private val origin get() = "http://localhost:${nous.port}"

    @Before fun start() {
        nous.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) = when (request.url.encodedPath) {
                PATH -> MockResponse.Builder().code(code).apply { rules.forEach { (k, v) -> addHeader(k, v) } }.body("<p>Beds").build()
                "$PATH/shell" -> MockResponse.Builder().code(code).addHeader("Content-Security-Policy", "default-src 'none'; frame-src x").body("<iframe>").build()
                else -> MockResponse.Builder().code(404).build()
            }
        }
        nous.start(InetAddress.getByName("127.0.0.1"), 0)
        app.applicationInfo.flags = app.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE   // plain http carries the token only there
        graph = AppGraph(app, FakeBox())
        graph.settings.baseUrl = origin
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Tablet", null), origin))
        graph.store.connection = Connection.LIVE
        webView(162, holds = true)
    }
    @After fun end() = nous.close()

    private fun webView(version: Int, holds: Boolean = false, keep: Boolean = false) {
        ShadowWebView.setCurrentWebViewPackage(PackageInfo().apply { packageName = "a.web.view"; versionName = "$version.0" })
        ShadowWebSettings.setDefaultUserAgent("Mozilla/5.0 (Linux; Android 14; Some Tablet Build/X; wv) AppleWebKit/537.36 Chrome/$version.0.0.0 Safari/537.36")
        if (!keep) app.getSharedPreferences("page-check", Context.MODE_PRIVATE).edit().putString("version", "a.web.view $version.0, ${app.packageManager.getPackageInfo(app.packageName, 0).lastUpdateTime}").putBoolean("holds", holds).commit()
    }
    private fun receive(envelope: String) = graph.store.apply(null, Json.parseToJsonElement(envelope).jsonObject)
    private fun card(live: Boolean = true) = receive("""{"createSurface":{"surfaceId":"$ID","catalogId":"nous","components":[{"id":"root","component":"PageFrame","version":3,"summary":"Water and beds.","minHeight":320,"links":[{"id":"guide","label":"Seeds","url":"https://example.com/seeds"}]}],
        "dataModel":{"meta":{"composedAt":"2026-12-29T14:05:00Z","live":$live}},"metadata":{"extensions":{"com_nous_nonce":"n","com_nous_priority":1,"com_nous_title":"$title"}}}}""")
    private fun show(live: Boolean = true) {
        card(live)
        rule.setContent { CompanionApp(graph, Route.Inbox) {} }
        rule.waitForIdle()
    }
    private var title = "Garden this week"
    private fun open(): WebView { rule.onNodeWithContentDescription("Open, ", substring = true).performClick(); wait { web() != null }; return web()!! }
    private fun wait(done: () -> Boolean) = rule.waitUntil(5_000) { rule.waitForIdle(); done() }
    private fun said(text: String) = rule.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty()
    private fun web(): WebView? = WindowInspector.getGlobalWindowViews().firstNotNullOfOrNull(::webIn)
    private fun webIn(view: View): WebView? = view as? WebView ?: (view as? ViewGroup)?.let { group -> (0 until group.childCount).firstNotNullOfOrNull { webIn(group.getChildAt(it)) } }
    private fun asks(url: String, main: Boolean, method: String = "GET") = object : WebResourceRequest {
        override fun getUrl(): Uri = Uri.parse(url)
        override fun isForMainFrame() = main
        override fun isRedirect() = false
        override fun hasGesture() = true
        override fun getMethod() = method
        override fun getRequestHeaders() = emptyMap<String, String>()
    }
    private fun WebView.answer(url: String, main: Boolean = false, method: String = "GET") = webViewClient.shouldInterceptRequest(this, asks(url, main, method))

    @Test fun a_page_is_no_question_to_the_owner_and_loads_nothing_before_the_press() {
        show()
        assertTrue(said("Pages") && said("Page made by Nous") && said("Water and beds.")); assertFalse(said("Needs you") || said("need you"))
        assertNull(web()); assertEquals(0, nous.requestCount)
        open()
        assertTrue(said("Live data, updated")); assertTrue(said("Opening page"))
        rule.onNodeWithText("Close").performClick(); rule.waitForIdle()
        assertNull(web()); assertNull(graph.page); assertTrue("the card stays", said("Page made by Nous"))
    }

    @Test fun the_web_view_gets_the_page_with_all_its_headers_and_nothing_else() {
        show(); val web = open()
        assertEquals("$origin$PATH/app", shadowOf(web).lastLoadedUrl); assertTrue(shadowOf(web).lastAdditionalHttpHeaders.isNullOrEmpty())
        val host = web.answer("$origin$PATH/app", main = true)!!
        assertTrue("frame-src $origin$PATH/shell;" in host.responseHeaders["Content-Security-Policy"]!!); assertEquals(0, nous.requestCount)
        assertEquals("<iframe>", web.answer("$origin$PATH/shell")!!.data.readBytes().decodeToString())
        val page = web.answer("$origin$PATH")!!
        assertEquals("<p>Beds", page.data.readBytes().decodeToString()); rules.forEach { (name, value) -> assertEquals(name, value, page.responseHeaders.entries.first { it.key.equals(name, true) }.value) }
        repeat(2) {
            val read = nous.takeRequest(5, TimeUnit.SECONDS)!!
            assertEquals("the app itself is paired", SAMPLE_TOKEN, read.headers[DeviceToken.HEADER]); assertTrue("Chrome/162" in read.headers["User-Agent"]!!); assertFalse("Some Tablet" in read.headers["User-Agent"]!!)
        }
        assertFalse((page.responseHeaders + host.responseHeaders).toString().contains(SAMPLE_TOKEN))
        for (url in listOf("$origin/health", "$origin$PATH?a=1", "$origin/a2ui/pages/owner%3Anous%3Apage%3Agarden/4", "$origin/a2ui/surfaces", "https://example.com/seeds", "http://127.0.0.1:1/a", "file:///data/data/x", "content://x/y", "ws://127.0.0.1:${nous.port}/a")) assertEquals(url, 403, web.answer(url)!!.statusCode)
        assertEquals("only inside its frame", 403, web.answer("$origin$PATH", main = true)!!.statusCode); assertEquals("a page sends nothing", 403, web.answer("$origin$PATH", method = "POST")!!.statusCode)
        assertEquals(2, nous.requestCount)
        for ((url, main) in listOf("https://example.com" to true, "$origin$PATH" to true, "https://example.com" to false, "intent://x" to false)) assertTrue(url, web.webViewClient.shouldOverrideUrlLoading(web, asks(url, main)))
        web.settings.run { assertFalse(allowFileAccess || allowContentAccess || domStorageEnabled) }
        assertFalse(android.webkit.CookieManager.getInstance().acceptCookie())
    }

    @Test fun a_page_without_its_rules_or_that_is_gone_is_not_shown() {
        show(); var web = open()
        rules = rules - "Connection-Allowlist"
        assertEquals(403, web.answer("$origin$PATH")!!.statusCode); wait { said("This page is unavailable.") }; assertNull(web())
        rule.onNodeWithText("Close").performClick(); web = open(); code = 404
        assertEquals(403, web.answer("$origin$PATH/shell")!!.statusCode); wait { said("This page is unavailable.") }
    }

    @Test fun a_page_that_ended_can_be_loaded_again_and_one_that_was_closed_cannot() {
        show(); val web = open()
        rule.runOnUiThread { assertTrue(web.webViewClient.onRenderProcessGone(web, object : RenderProcessGoneDetail() { override fun didCrash() = true; override fun rendererPriorityAtExit() = 0 })) }
        wait { said("This page stopped responding") }
        rule.onNodeWithText("Reload").performClick(); wait { web() != null }; assertNotSame(web, web())
        rule.runOnIdle { receive("""{"deleteSurface":{"surfaceId":"$ID"}}""") }
        wait { said("This page is unavailable.") }; assertNull(web())
        rule.runOnIdle { graph.store.connection = Connection.ERROR }; rule.waitForIdle()
        assertTrue("closed stays closed without a connection", said("This page is unavailable.")); assertNull(web())
    }

    @Test fun a_refresh_of_the_version_before_says_nothing_about_the_next() {
        show(); open()
        val asked = java.util.concurrent.CountDownLatch(1); val answer = java.util.concurrent.CountDownLatch(1)
        val before = nous.dispatcher
        nous.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) = if (request.url.encodedPath != "/a2ui/call") before.dispatch(request) else { asked.countDown(); answer.await(5, TimeUnit.SECONDS); MockResponse.Builder().code(500).build() }
        }
        rule.onNodeWithText("Refresh").performClick(); wait { said("Refreshing") }; assertTrue(asked.await(5, TimeUnit.SECONDS))
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$ID","components":[{"id":"root","component":"PageFrame","version":4,"summary":"Water and beds.","minHeight":320,"links":[]}]}}""") }
        wait { !said("Refreshing") }; answer.countDown(); Thread.sleep(300); rule.waitForIdle()
        assertFalse(said("HTTP 500"))
    }

    @Test fun no_connection_is_said_and_can_be_tried_again() {
        show(live = false); val web = open(); assertTrue(said("Fixed content from 29 Dec"))
        nous.close()
        assertEquals(403, web.answer("$origin$PATH/shell")!!.statusCode); wait { said("This page did not open.") }
        rule.onNodeWithText("Try again").performClick(); wait { web() != null }
        rule.runOnIdle { graph.store.connection = Connection.ERROR; receive("""{"deleteSurface":{"surfaceId":"other"}}""") }
        wait { said("Offline") }; assertNotNull("what is open stays", web())
    }

    @Test fun a_web_view_that_cannot_keep_the_rules_leads_to_chrome() {
        for ((version, holds) in listOf(149 to true, 162 to false)) {
            webView(version, holds)
            assertEquals(false, PageCheck.known(app))
        }
        show()
        rule.onNodeWithText("Open this in Chrome").performClick()
        val sent = shadowOf(app).nextStartedActivity
        assertEquals("$origin/companion/a/owner%3Anous%3Apage%3Agarden", sent.dataString); assertEquals("com.android.chrome", sent.`package`); assertNull(web())
        webView(162, holds = true); webView(163, keep = true)
        assertNull("another web view is checked anew", PageCheck.known(app))
    }

    @Test fun odd_values_do_no_harm_to_an_open_page() {
        show(); open()
        for (version in listOf("{}", "[4]", "\"x\"", "null", "-1", "1e99")) for (other in listOf("7", "\"x\"", "[]", "{\"live\":[],\"composedAt\":{}}")) rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"$ID","components":[{"id":"root","component":"PageFrame","version":$version,"summary":$other,"links":$other}]}}""")
            receive("""{"updateDataModel":{"surfaceId":"$ID","path":"/meta","value":$other}}""")
        }
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"$ID","path":"/","value":7}}""") }
        rule.waitForIdle(); assertTrue(said("Close"))
        card(); wait { web() != null }
    }

    @Test fun the_card_says_what_the_page_reads_before_it_is_opened() {
        receive("""{"createSurface":{"surfaceId":"$ID","catalogId":"nous","components":[{"id":"root","component":"PageFrame","version":3,"summary":"Water and beds.","refreshSeconds":30,"queries":["week"],"reads":["Your tasks, schedules and alerts","Data from a script: rain"],"links":[]}],
            "dataModel":{"meta":{"composedAt":"2026-12-29T14:05:00Z","live":true}},"metadata":{"extensions":{"com_nous_nonce":"n","com_nous_priority":1,"com_nous_title":"Garden this week"}}}}""")
        rule.setContent { CompanionApp(graph, Route.Inbox) {} }; rule.waitForIdle()
        rule.onNodeWithText("Reads: Your tasks, schedules and alerts; Data from a script: rain").assertExists(); assertEquals(0, nous.requestCount)
        rule.runOnIdle { card() }; rule.waitForIdle(); assertFalse(said("Reads:"))
    }

    private val posted = java.util.concurrent.LinkedBlockingQueue<String>()
    private var messages: (RecordedRequest) -> MockResponse = { MockResponse.Builder().code(202).body("""{"id":7}""").build() }
    private var answer: () -> MockResponse = { MockResponse.Builder().body("""{"status":"done","text":"Late seeds.","more":false}""").build() }
    private fun asking(version: Int = 3) = """{"id":"root","component":"PageFrame","version":$version,"summary":"Water and beds.","asks":true,"minHeight":320,"links":[{"id":"guide","label":"Seeds","url":"https://example.com/seeds"}]}"""
    /** An open page that may ask, and what its own document says to the app. */
    private fun asks(chat: Boolean = true): (String) -> Unit {
        if (chat) rule.runOnUiThread { graph.chat.onScreen(true); graph.chat.onScreen(false) }   // it was paired after the start
        val before = nous.dispatcher
        nous.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest) = when (request.url.encodedPath) {
                "/conversation/messages" -> if (request.method == "GET") MockResponse.Builder().body("""{"rev":"r1","reset":true,"more":false,"messages":[]}""").build() else { posted += request.body!!.utf8(); messages(request) }
                "/conversation/messages/7/page-answer" -> answer()
                else -> before.dispatch(request)
            }
        }
        card(); receive("""{"updateComponents":{"surfaceId":"$ID","components":[${asking()}]}}""")
        rule.setContent { CompanionApp(graph, Route.Inbox) {} }; rule.waitForIdle()
        assertTrue(said("Can ask Nous. You see each message before it is sent."))
        return ready(open())
    }
    private fun ready(web: WebView): (String) -> Unit {
        rule.runOnUiThread { web.webViewClient.onPageFinished(web, shadowOf(web).lastLoadedUrl) }
        val port = shadowOf(web).createdPorts.last()[1]
        val say = { words: String -> rule.runOnUiThread { port.postMessage(android.webkit.WebMessage(words)) }; rule.waitForIdle() }
        for (word in listOf("""{"type":"loaded","page":true}""", """{"type":"ready"}""", """{"type":"pong"}""")) say(word)
        return say
    }
    private fun ask(id: Int, text: String = "What is late?", pressed: Boolean = true) = """{"type":"ask","id":$id,"pressed":$pressed,"text":"$text"}"""

    /** The window of the question is the one in front, or another app beside this one is. */
    private fun inFront(now: Boolean = true) {
        rule.runOnUiThread { ReflectionHelpers.callInstanceMethod<Unit>(ReflectionHelpers.callInstanceMethod<Any>(WindowInspector.getGlobalWindowViews().last(), "getViewRootImpl"), "windowFocusChanged", ReflectionHelpers.ClassParameter.from(Boolean::class.javaPrimitiveType, now)) }
        rule.waitForIdle()   // until Compose has heard of it: the time that Send rests begins there
    }

    @Test fun what_a_page_wrote_is_shown_whole_and_goes_only_after_send() {
        val say = asks(); rule.mainClock.autoAdvance = false
        say(ask(1, "What is late?\\nAnd why?")); rule.mainClock.advanceTimeBy(100)
        assertTrue(said("Send this to Nous?") && said("Written by the page “Garden this week”. It goes into your chat.")); rule.onNodeWithText("What is late?\nAnd why?").assertExists()
        rule.mainClock.advanceTimeBy(2_000); rule.onNodeWithText("Send").assertIsNotEnabled()   // not in front yet
        inFront(); rule.mainClock.advanceTimeBy(800); rule.onNodeWithText("Send").assertIsNotEnabled().performClick(); assertTrue(posted.isEmpty())
        inFront(false); rule.mainClock.advanceTimeBy(100); inFront(); rule.mainClock.advanceTimeBy(800); rule.onNodeWithText("Send").assertIsNotEnabled()   // it counts anew
        rule.mainClock.advanceTimeBy(300); rule.onNodeWithText("Send").assertIsEnabled()
        val hold = java.util.concurrent.CountDownLatch(1); answer = { hold.await(5, TimeUnit.SECONDS); MockResponse.Builder().body("""{"status":"done","text":"Late seeds.","more":false}""").build() }
        rule.mainClock.autoAdvance = true; rule.onNodeWithText("Send").performClick(); wait { said("Nous is answering") }; assertFalse(said("Send this to Nous?"))
        val body = Json.parseToJsonElement(posted.poll(5, TimeUnit.SECONDS)!!).jsonObject
        assertEquals("""{"surface":"$ID","version":3,"text":"What is late?\nAnd why?"}""", body["page"].toString()); assertEquals(setOf("page", "client_id"), body.keys)
        hold.countDown(); wait { said("Live data, updated") }; assertFalse(said("Nous is answering")); assertTrue(posted.isEmpty())
    }

    @Test fun cancel_and_back_send_nothing() {
        val say = asks()
        say(ask(1, pressed = false)); assertFalse("nobody pressed anything", said("Send this to Nous?"))
        say(ask(2)); say("""{"type":"link","id":"guide"}"""); assertFalse("one question at a time", said("Open this link?"))
        rule.onNodeWithText("Cancel").performClick(); rule.waitForIdle(); assertFalse(said("Send this to Nous?"))
        say(ask(3)); say("""{"type":"link","id":"guide"}"""); assertFalse("it does not ask again at once", said("Send this to Nous?") || said("Open this link?")); assertTrue(posted.isEmpty())
    }

    @Test fun a_long_title_does_not_push_the_message_away_and_after_send_no_link_takes_its_place() {
        title = "Garden\\n\\n\\n".repeat(4) + "x".repeat(150)
        val say = asks(); say(ask(1)); assertTrue(said("Written by the page “Garden Garden Garden Garden " + "x".repeat(32) + "…”. It goes into your chat."))
        inFront(); wait { rule.onAllNodes(hasText("Send") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Send").performClick(); say("""{"type":"link","id":"guide"}"""); assertFalse(said("Open this link?"))
    }

    @Test fun back_sends_nothing() {
        val say = asks(); say(ask(1)); assertTrue(said("Send this to Nous?"))
        rule.runOnUiThread { @Suppress("DEPRECATION") org.robolectric.shadows.ShadowDialog.getLatestDialog().onBackPressed() }; rule.waitForIdle()
        assertFalse(said("Send this to Nous?")); assertTrue("the page stays", said("Refresh")); assertTrue(posted.isEmpty())
    }

    @Test fun the_next_question_is_a_new_one_also_with_the_same_words() {
        val say = asks(); messages = { MockResponse.Builder().code(429).body("""{"error":{"code":"BUSY","message":""}}""").build() }; rule.mainClock.autoAdvance = false
        say(ask(1)); rule.mainClock.advanceTimeBy(100); assertTrue(said("Send this to Nous?")); inFront(); rule.mainClock.advanceTimeBy(1_100); rule.onNodeWithText("Send").assertIsEnabled()
        // No picture is drawn from here on until the next question stands there.
        val send = rule.onNodeWithText("Send").fetchSemanticsNode().config[androidx.compose.ui.semantics.SemanticsActions.OnClick].action!!
        rule.runOnUiThread { send() }; assertNotNull(posted.poll(5, TimeUnit.SECONDS))
        val port = shadowOf(web()!!).createdPorts.last()
        val end = System.nanoTime() + 5_000_000_000; while (port[0].outgoingMessages.none { "\"busy\"" in it } && System.nanoTime() < end) shadowOf(android.os.Looper.getMainLooper()).idle()
        rule.runOnUiThread { port[1].postMessage(android.webkit.WebMessage(ask(2))); send() }
        shadowOf(android.os.Looper.getMainLooper()).idle(); rule.mainClock.advanceTimeBy(100)
        assertNull("the second press was meant for the first", posted.poll(300, TimeUnit.MILLISECONDS)); assertTrue(said("Send this to Nous?")); rule.onNodeWithText("Send").assertIsNotEnabled()
    }

    @Test fun without_a_chat_a_page_cannot_ask() {
        val say = asks(chat = false); say(ask(1)); assertFalse(said("Send this to Nous?"))
        val got = shadowOf(web()!!).createdPorts.last()[0].outgoingMessages; assertFalse(got.toString(), "\"can\"" in got.first()); assertEquals("""{"type":"answer","id":1,"ok":false,"code":"unavailable"}""", got.last())
    }

    @Test fun a_question_goes_with_its_page() {
        var say = asks(); val first = web()
        say(ask(1)); assertTrue(said("Send this to Nous?"))
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"$ID","components":[${asking(4)}]}}""") }
        wait { !said("Send this to Nous?") && web() != null && web() !== first }
        say = ready(web()!!); say(ask(1)); assertTrue(said("Send this to Nous?"))
        rule.runOnIdle { receive("""{"deleteSurface":{"surfaceId":"$ID"}}""") }; wait { said("This page is unavailable.") }; assertFalse(said("Send this to Nous?")); assertTrue(posted.isEmpty())
    }

    @Test fun what_went_wrong_is_said_until_refresh() {
        val say = asks(); messages = { MockResponse.Builder().code(422).body("""{"error":{"code":"BAD_TEXT","message":"secret words"}}""").build() }
        say(ask(1)); inFront(); wait { rule.onAllNodes(hasText("Send") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Send").performClick(); wait { said("Your message was not sent.") }; assertFalse(said("secret words"))
        messages = { MockResponse.Builder().code(202).body("""{"id":7}""").build() }; answer = { MockResponse.Builder().body("""{"status":"failed"}""").build() }
        say(ask(2)); assertFalse(said("Your message was not sent.")); inFront(); wait { rule.onAllNodes(hasText("Send") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Send").performClick(); wait { said("Nous did not answer. Look in the chat.") }
        rule.runOnIdle { graph.store.connection = Connection.ERROR; receive("""{"deleteSurface":{"surfaceId":"other"}}""") }; wait { said("Offline") }; assertFalse(said("Look in the chat"))
        rule.runOnIdle { graph.store.connection = Connection.LIVE; receive("""{"deleteSurface":{"surfaceId":"other"}}""") }; wait { said("Look in the chat") }
        rule.onNodeWithText("Refresh").performClick(); wait { !said("Look in the chat") }
    }

    @Test fun closing_a_page_for_good_is_asked_first() {
        show()
        rule.onNodeWithText("Close for good").performClick(); rule.waitForIdle()
        assertTrue(rule.onAllNodesWithText("Keep it").fetchSemanticsNodes().isNotEmpty()); assertEquals(0, nous.requestCount)
    }

    @Test fun what_is_open_goes_with_its_person() {
        show(); open()
        rule.runOnIdle { graph.leave() }; rule.waitForIdle()
        assertNull(web())
    }

    @Test fun only_a_link_of_the_card_opens() {
        val links = Json.parseToJsonElement("""[{"id":"a","url":"https://example.com/x"},{"id":"b","url":"http://example.com"},{"id":"c","url":"https://user:word@example.com"},{"id":"d","url":"javascript:1"},{"id":"e"},7]""")
        assertEquals("https://example.com/x", pageLink(links, "a"))
        for (id in listOf("b", "c", "d", "e", "f", "https://example.com/x")) assertNull(id, pageLink(links, id))
        assertNull(pageLink(null, "a"))
    }
}
