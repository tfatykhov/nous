package us.fatykhov.nous.companion

import android.content.Intent
import android.net.Uri
import android.view.View
import android.view.ViewGroup
import android.view.inspector.WindowInspector
import android.webkit.WebResourceRequest
import android.webkit.WebView
import androidx.activity.ComponentActivity
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollToNode
import androidx.compose.ui.unit.dp
import androidx.test.core.app.ApplicationProvider
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.ResponseBody.Companion.toResponseBody
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.FileView
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileCopies
import us.fatykhov.nous.companion.ui.Content
import us.fatykhov.nous.companion.ui.FileContent
import us.fatykhov.nous.companion.ui.FileFrame
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyFile
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.contentOf
import us.fatykhov.nous.companion.ui.fetched
import us.fatykhov.nous.companion.ui.named
import us.fatykhov.nous.companion.ui.saveable
import java.io.File

/** A file that is read in the app: what it shows of each kind, and what a page out of a file can reach, which is nothing. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class FileReaderTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    @get:Rule val folder = TemporaryFolder()
    private val app = ApplicationProvider.getApplicationContext<TestApp>()
    private lateinit var graph: AppGraph
    private var count by mutableIntStateOf(0)

    @Before fun start() {
        graph = AppGraph(app, FakeBox())
        rule.waitForIdle(); Thread.sleep(100)   // the start without a pairing empties the folder
        rule.setContent { NousThemed(Themes.day) { graph.reading?.let { androidx.compose.runtime.key(it) { FileFrame(graph, it.file.name, "Close", { graph.reading = null }, it.file) { FileContent(graph, it.file) } } } } }
    }

    private fun chatFile(name: String, words: String): ChatFile = ChatFile(ChatFile.Kind.FILE, "00000000-0000-4000-8000-0000000000%02d".format(++count), name, "application/octet-stream", words.toByteArray().size.toLong(), null, null, null)
        .also { file -> Home(app).copies.run { mkdirs(); File(this, file.id).writeText(words) } }
    private fun open(name: String, words: String) { val file = chatFile(name, words).saveable(); rule.runOnIdle { graph.open(file) } }
    private fun said(text: String) = rule.onAllNodesWithText(text, substring = true).fetchSemanticsNodes().isNotEmpty()
    private fun wait(done: () -> Boolean) = rule.waitUntil(5_000) { rule.waitForIdle(); done() }
    private fun read(name: String, bytes: ByteArray) = contentOf(folder.newFile().apply { writeBytes(bytes) }, name, FileView.of(name, ""))

    @Test fun every_kind_is_read_as_what_it_is() {
        assertEquals(3, (read("a.md", "# Tea\n\nGreen.\n\n| a | b |\n|---|---|\n| 1 | 2 |".toByteArray()) as Content.Text).blocks.size)
        assertEquals("{\n  \"a\": 1\n}", (read("a.json", "{\"a\":1}".toByteArray()) as Content.Words).copy)
        assertEquals(listOf("a", "b"), (read("a.csv", "a;b\n1;2".toByteArray()) as Content.Table).rows[0])
        assertTrue((read("a.txt", "x".toByteArray()) as Content.Words).prose); assertFalse((read("a.py", "x".toByteArray()) as Content.Words).prose)
        assertTrue((read("a.html", "<p>ü".toByteArray()) as Content.Page).utf8); assertFalse((read("a.html", "<p>ü".toByteArray(Charsets.ISO_8859_1)) as Content.Page).utf8)
        assertEquals("This file is empty.", (read("a.txt", ByteArray(0)) as Content.Unreadable).why)
    }

    @Test fun of_a_big_file_the_beginning_is_read_and_that_is_said() {
        val log = read("a.log", "a line of a log\n".repeat(100_000).toByteArray()) as Content.Words
        assertEquals("The first 500 KB of 1.6 MB. Another app can show the rest.", log.part); assertNull("too much for the clipboard", log.copy)
        assertTrue(log.parts.all { it.length <= 3_000 }); assertEquals(500_000, log.parts.sumOf { it.length } + log.parts.size - 1)
        val table = read("a.csv", ("name,figure\n" + "tea,12345\n".repeat(100_000)).toByteArray()) as Content.Table
        assertNotNull(table.part); assertTrue("no half row", table.rows.drop(1).all { it == listOf("tea", "12345") })
        assertTrue("one endless block would hold up the screen", read("a.md", "word ".repeat(10_000).toByteArray()) is Content.Words)
        val list = read("a.md", ((1..500).joinToString("\n") { "$it. step" } + "\n\nEnd.").toByteArray()) as Content.Text
        assertEquals("a long list in pieces, and it goes on counting", listOf(1, 41, 81), list.blocks.take(3).map { (it as us.fatykhov.nous.companion.core.Block.ListBlock).start })
        read("a.txt", ByteArray(700_000) { (it * 31).toByte() })   // no words at all
    }

    @Test fun a_tap_on_its_name_reads_a_document_with_every_way_out_around_it() {
        val file = chatFile("notes.md", "# Tea\n\nGreen, **not** black.")
        rule.runOnUiThread { rule.activity.setContentView(androidx.compose.ui.platform.ComposeView(rule.activity).apply { setContent { NousThemed(Themes.day) {
            graph.reading.let { if (it == null) ReplyFile(file, graph) else FileFrame(graph, it.file.name, "Close", { graph.reading = null }, it.file) { FileContent(graph, it.file) } }
        } } }) }
        rule.onNodeWithText("notes.md").performClick()
        wait { said("Green, not black.") }
        for (word in listOf("Open with", "Save to device", "Share", "Copy")) rule.onNodeWithText(word).assertHasClickAction()
        rule.onNodeWithText("Close").performClick(); rule.waitForIdle()
        assertNull(graph.reading)
    }

    @Test fun a_table_and_a_text_are_shown() {
        open("costs.csv", "Item,Cost\nTea,4.50\nBread,3.20"); wait { said("Bread") && said("4.50") && said("Item") }
        open("uneven.csv", "Item,Cost\n" + ("a rather long name of a thing that is bought, " + "4\n").repeat(700) + "Tea,1,late\n"); wait { said("Cost") }
        rule.onNode(androidx.compose.ui.test.hasScrollToNodeAction()).performScrollToNode(androidx.compose.ui.test.hasText("late", substring = true))
        assertTrue("a column that begins further down has room", rule.onNodeWithText("late", useUnmergedTree = true).getUnclippedBoundsInRoot().run { right - left } > 15.dp)
        open("run.log", "started\nended"); wait { said("started\nended") }
    }

    private fun web(): WebView? = WindowInspector.getGlobalWindowViews().firstNotNullOfOrNull(::webIn)
    private fun webIn(view: View): WebView? = view as? WebView ?: (view as? ViewGroup)?.let { group -> (0 until group.childCount).firstNotNullOfOrNull { webIn(group.getChildAt(it)) } }
    private fun asks(url: String, tapped: Boolean = false, page: Boolean = false) = object : WebResourceRequest {
        override fun getUrl(): Uri = Uri.parse(url)
        override fun isForMainFrame() = page
        override fun isRedirect() = false
        override fun hasGesture() = tapped
        override fun getMethod() = "GET"
        override fun getRequestHeaders() = emptyMap<String, String>()
    }
    private fun answer(url: String, page: Boolean = false) = web()!!.let { it.webViewClient.shouldInterceptRequest(it, asks(url, page = page)) }
    private fun leads(url: String, tapped: Boolean, page: Boolean = true) = rule.runOnUiThread<Boolean> { web()!!.let { it.webViewClient.shouldOverrideUrlLoading(it, asks(url, tapped, page)) } }

    @Test fun a_page_out_of_a_file_stands_alone() {
        graph.settings.baseUrl = "https://nous.example"
        open("report.html", "<h1>Tea</h1>"); wait { web() != null }
        assertEquals("https://file.invalid/", shadowOf(web()).lastLoadedUrl)
        val page = answer("https://file.invalid/", page = true)!!
        assertEquals("<h1>Tea</h1>", page.data.use { it.readBytes().decodeToString() }); assertEquals("text/html", page.mimeType)
        val rules = page.responseHeaders["Content-Security-Policy"]!!
        assertTrue("an origin that is nobody's", rules.startsWith("sandbox allow-scripts allow-popups;")); assertFalse("wss" in rules || "allow-same-origin" in rules || "*" in rules)
        web()!!.settings.run { assertFalse(allowFileAccess || allowContentAccess || domStorageEnabled) }
        assertNull(shadowOf(web()).getJavascriptInterface("anything"))
        assertFalse(android.webkit.CookieManager.getInstance().acceptCookie())
        for (url in listOf("https://cdn.example.com/chart.js", "http://cdn.example.com/a", "https://nous.example/health", "https://file.invalid/other", "file:///data/data/x", "content://x/y")) assertEquals(url, 403, answer(url)!!.statusCode)
        assertNull("what the page itself holds", answer("data:image/png;base64,AAAA"))
    }

    @Test fun it_loads_from_the_internet_only_after_the_press_and_never_from_nous() {
        graph.settings.baseUrl = "https://nous.example"
        open("report.html", "<h1>Tea</h1>"); wait { web() != null }
        assertFalse(said("Load them"))
        answer("https://cdn.example.com/chart.js"); answer("https://fonts.example.org/a.css")
        wait { said("Parts of this page are on the internet: cdn.example.com, fonts.example.org") }
        val before = web()
        rule.onNodeWithText("Load them").performClick(); wait { web().let { it != null && it !== before } }
        assertFalse(said("Load them"))
        for (url in listOf("https://nous.example/health", "https://NOUS.example/a", "http://cdn.example.com/a", "file:///a")) assertEquals(url, 403, answer(url)!!.statusCode)
        assertEquals("a page sends nothing", 403, web()!!.let { it.webViewClient.shouldInterceptRequest(it, object : WebResourceRequest by asks("https://cdn.example.com/a") { override fun getMethod() = "POST" }) }!!.statusCode)
        // Another file is asked for anew.
        open("other.html", "<p>"); wait { web().let { it != null && shadowOf(it).lastLoadedUrl != null } && graph.reading!!.file.name == "other.html" }
        rule.waitForIdle(); assertEquals(403, answer("https://cdn.example.com/chart.js")!!.statusCode)
    }

    @Test fun scripts_and_early_connections_wait_for_the_press() {
        val whole = "<link rel=preconnect href=https://cdn.example.com><h1>Tea</h1><script>chart()</script>"
        open("report.html", whole); wait { web() != null && said("The scripts of this page are off, because they can reach the internet. It asks for cdn.example.com.") }
        fun page() = answer("https://file.invalid/", page = true)!!.data.use { it.readBytes().decodeToString() }
        assertFalse(web()!!.settings.javaScriptEnabled); assertEquals(whole.replace("<link", "<meta"), page())
        val before = web()
        rule.onNodeWithText("Allow").performClick(); wait { web().let { it != null && it !== before } }
        assertTrue(web()!!.settings.javaScriptEnabled); assertEquals(whole, page()); assertFalse(said("scripts of this page"))
        // Without scripts none are switched on, and what was taken out can come back.
        open("plain.html", "<link rel=stylesheet href='data:text/css,p{}'><p>Tea"); wait { said("Parts of this page are not shown yet.") }
        rule.onNodeWithText("Load them").performClick(); wait { !said("Load them") && web() != null }
        assertFalse(web()!!.settings.javaScriptEnabled); assertTrue("<link" in page())
    }

    @Test fun sound_and_video_wait_for_the_press_too() {
        open("report.html", "<video src=https://cdn.example.com/a.mp4></video>"); wait { web() != null && said("Parts of this page are on the internet: cdn.example.com") }
        fun rules() = answer("https://file.invalid/", page = true)!!.responseHeaders["Content-Security-Policy"]!!
        assertTrue(rules().endsWith("; media-src data: blob:"))
        val before = web()
        rule.onNodeWithText("Load them").performClick(); wait { web().let { it != null && it !== before } }
        assertFalse("media-src" in rules())
    }

    @Test fun what_a_page_may_load_comes_through_the_app_and_never_from_nous() {
        val asked = mutableListOf<okhttp3.Request>()
        val client = okhttp3.OkHttpClient.Builder().followRedirects(false).followSslRedirects(false).addInterceptor { chain ->
            val url = chain.request().url; asked += chain.request()
            fun answer(code: Int, body: String, vararg headers: String) = okhttp3.Response.Builder().request(chain.request()).protocol(okhttp3.Protocol.HTTP_2).code(code).message(" \u00e4").headers(okhttp3.Headers.headersOf(*headers)).body(body.toResponseBody("text/css; charset=utf-8".toMediaType())).build()
            when (url.encodedPath) {
                "/a" -> answer(302, "", "Location", "/b"); "/home" -> answer(302, "", "Location", "https://nous.example/health"); "/plain" -> answer(302, "", "Location", "http://cdn.example.com/b")
                "/round" -> answer(302, "", "Location", "/round"); "/dot" -> answer(302, "", "Location", "https://nous.example./health"); "/odd" -> answer(304, ""); "/no" -> answer(404, "no"); "/lost" -> throw java.io.IOException("lost")
                else -> answer(200, "p{}", "Access-Control-Allow-Origin", "*")
            }
        }.build()
        fun get(path: String) = fetched(client, "https://cdn.example.com$path", setOf("nous.example"))
        val got = get("/a")
        assertEquals(listOf<Any?>(200, "Loaded", "text/css", "utf-8", "p{}", "*"), listOf(got.statusCode, got.reasonPhrase, got.mimeType, got.encoding.lowercase(), got.data.readBytes().decodeToString(), got.responseHeaders["access-control-allow-origin"] ?: got.responseHeaders["Access-Control-Allow-Origin"]))
        for (path in listOf("/home", "/dot", "/plain", "/round", "/odd", "/lost")) assertEquals(path, 403, get(path).statusCode)
        assertEquals(404, get("/no").statusCode)
        assertTrue(asked.all { it.url.host == "cdn.example.com" && it.isHttps && it.headers.size == 0 })
    }

    @Test fun a_link_opens_outside_after_a_press_and_nothing_else_leads_away() {
        open("report.html", "<a>"); wait { web() != null }
        fun left() = shadowOf(app).nextStartedActivity?.takeIf { it.action == Intent.ACTION_VIEW }?.dataString
        assertTrue(leads("https://example.com/a", tapped = false)); assertNull(left())
        assertTrue(leads("https://example.com/a", tapped = true)); assertEquals("https://example.com/a", left())
        for (url in listOf("intent://x#Intent;end", "file:///data/x", "nouscompanion://s/1", "https://file.invalid/other.html")) { assertTrue(url, leads(url, tapped = true)); assertNull(url, left()) }
    }

    @Test fun many_addresses_are_named_in_one_line() {
        assertEquals("a, b, c", named(listOf("a", "b", "c"))); assertEquals("a, b and 2 more", named(listOf("a", "b", "c", "d")))
    }
}
