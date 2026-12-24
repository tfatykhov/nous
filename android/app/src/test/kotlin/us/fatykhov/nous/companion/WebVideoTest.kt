package us.fatykhov.nous.companion

import android.content.Intent
import android.net.Uri
import android.os.SystemClock
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.view.inspector.WindowInspector
import android.webkit.CookieManager
import android.webkit.JsPromptResult
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import androidx.activity.ComponentActivity
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.util.ReflectionHelpers
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.Watching
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.WebVideo
import us.fatykhov.nous.companion.ui.withoutDevice

/** The player of YouTube or Vimeo: what its page may ask for and where it may lead, and that it ends with the screen. No real address is asked here. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
class WebVideoTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val app = ApplicationProvider.getApplicationContext<TestApp>()
    private lateinit var graph: AppGraph
    private val youtube = "https://www.youtube-nocookie.com/embed/Abcd1234_ef"
    private val vimeo = "https://player.vimeo.com/video/1234567?dnt=1"

    @Before fun start() { graph = AppGraph(app, FakeBox()) }

    private fun open(raw: String): WebView {
        rule.setContent { NousThemed(Themes.day) { graph.watching?.let { WebVideo(graph, it) } } }
        rule.waitForIdle(); assertNull("none is made before the press", web())
        rule.runOnIdle { graph.watching = Watching(CardMedia.video(raw, graph.settings.baseUrl) as CardMedia.Page, "Tides in a minute") }
        rule.waitForIdle()
        return web()!!
    }
    private fun web(): WebView? = WindowInspector.getGlobalWindowViews().firstNotNullOfOrNull(::webIn)
    private fun webIn(view: View): WebView? = view as? WebView ?: (view as? ViewGroup)?.let { group -> (0 until group.childCount).firstNotNullOfOrNull { webIn(group.getChildAt(it)) } }
    private fun asks(url: String, tapped: Boolean = false, page: Boolean = true) = object : WebResourceRequest {
        override fun getUrl(): Uri = Uri.parse(url)
        override fun isForMainFrame() = page
        override fun isRedirect() = false
        override fun hasGesture() = tapped
        override fun getMethod() = "GET"
        override fun getRequestHeaders() = emptyMap<String, String>()
    }
    private fun opened() = shadowOf(app).nextStartedActivity?.takeIf { it.action == Intent.ACTION_VIEW }?.dataString

    @Test fun youtube_is_told_the_id_of_the_app_and_nothing_else() {
        val web = open("https://youtu.be/Abcd1234_ef")
        assertEquals(youtube, shadowOf(web).lastLoadedUrl)
        assertEquals(mapOf("Referer" to "https://${app.packageName}"), shadowOf(web).lastAdditionalHttpHeaders)
        rule.onNodeWithText("Tides in a minute").assertIsDisplayed()
        rule.onNodeWithText("Open on YouTube").performClick()
        assertEquals("https://www.youtube.com/watch?v=Abcd1234_ef", opened())
    }

    @Test fun vimeo_is_told_no_referrer() {
        val web = open("https://vimeo.com/1234567")
        assertEquals(vimeo, shadowOf(web).lastLoadedUrl)
        assertEquals(emptyMap<String, String>(), shadowOf(web).lastAdditionalHttpHeaders.orEmpty())
        rule.onNodeWithText("Open on Vimeo").performClick()
        assertEquals("https://vimeo.com/1234567", opened())
    }

    @Test fun the_page_gets_nothing_of_the_device() {
        val web = open("https://youtu.be/Abcd1234_ef"); val may = web.settings
        assertFalse(may.allowFileAccess); assertFalse(may.allowContentAccess); assertFalse(may.domStorageEnabled); assertFalse(may.supportMultipleWindows())
        assertFalse(CookieManager.getInstance().acceptCookie())
        var denied = false
        shadowOf(web).webChromeClient!!.onPermissionRequest(object : PermissionRequest() {
            override fun getOrigin(): Uri = Uri.parse(youtube)
            override fun getResources() = arrayOf(RESOURCE_PROTECTED_MEDIA_ID, RESOURCE_AUDIO_CAPTURE)
            override fun grant(resources: Array<String>) = throw AssertionError("granted")
            override fun deny() { denied = true }
        })
        assertTrue(denied)
    }

    @Test fun the_model_of_the_device_is_not_named() {
        for (device in listOf("14; SM-X710 Build/UP1A.231005.007; wv", "10; moto g(7) Build/QPU30.52; wv", "16; SM-X710"))
            assertEquals("Mozilla/5.0 (Linux; Android 10; K; wv) AppleWebKit/537.36", withoutDevice("Mozilla/5.0 (Linux; Android $device) AppleWebKit/537.36"))
        val own = "Mozilla/5.0 (Linux; Android 10; K; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/149.0.0.0 Mobile Safari/537.36"
        assertFalse("a web view that finds its own words in ours names the model in its hints", own in withoutDevice(own))
    }

    @Test fun only_the_player_is_a_page_here_and_a_tap_leads_out() {
        val web = open("https://vimeo.com/1234567"); val client = shadowOf(web).webViewClient!!
        assertFalse("its check for robots loads it again", client.shouldOverrideUrlLoading(web, asks("$vimeo&turnstile=1")))
        assertFalse("a frame inside the player", client.shouldOverrideUrlLoading(web, asks("https://challenges.cloudflare.com/x", page = false)))
        for (away in listOf("https://vimeo.com/1234567", "https://player.vimeo.com/video/7654321", "https://player.vimeo.com.evil.example/video/1234567", "http://player.vimeo.com/video/1234567", "https://x@player.vimeo.com/video/1234567")) {
            assertTrue(away, client.shouldOverrideUrlLoading(web, asks(away))); assertNull("not without a tap", opened())
            assertNotNull("nor by a form", client.shouldInterceptRequest(web, asks(away)))
        }
        assertTrue(client.shouldOverrideUrlLoading(web, asks("https://vimeo.com/blog", tapped = true))); assertEquals("https://vimeo.com/blog", opened())
        assertTrue(client.shouldOverrideUrlLoading(web, asks("intent://x#Intent;end", tapped = true))); assertNull(opened())
        assertNull(client.shouldInterceptRequest(web, asks(vimeo))); assertNull(client.shouldInterceptRequest(web, asks("https://f.vimeocdn.com/p.js", page = false)))
    }

    @Test fun it_stands_still_in_the_background_and_ends_on_close() {
        val web = open("https://youtu.be/Abcd1234_ef"); val seen = shadowOf(web)
        rule.activityRule.scenario.moveToState(Lifecycle.State.CREATED); assertTrue(seen.wasOnPauseCalled()); assertTrue(".pause()" in seen.lastEvaluatedJavascript)
        rule.activityRule.scenario.moveToState(Lifecycle.State.RESUMED); assertTrue(seen.wasOnResumeCalled()); assertFalse(seen.wasDestroyCalled())
        rule.onNodeWithText("Close").performClick(); rule.waitForIdle()
        assertNull(graph.watching); assertTrue(seen.wasDestroyCalled()); assertTrue(seen.wasClearCacheCalled()); assertNull(web())
    }

    @Test fun it_is_closed_on_the_way_back_after_more_than_a_minute() {
        val web = open("https://youtu.be/Abcd1234_ef"); val seen = shadowOf(web); val app = rule.activityRule.scenario
        fun away(ms: Long) { app.moveToState(Lifecycle.State.CREATED); SystemClock.setCurrentTimeMillis(SystemClock.uptimeMillis() + ms); app.moveToState(Lifecycle.State.RESUMED); rule.waitForIdle() }
        away(50_000); away(50_000); assertNotNull("each time counts for itself", graph.watching); assertFalse(seen.wasDestroyCalled())
        away(61_000); assertNull(graph.watching); assertTrue(seen.wasDestroyCalled()); assertNull(web())
    }

    @Test fun after_that_minute_nothing_of_it_is_drawn_again() {
        val web = open("https://youtu.be/Abcd1234_ef"); val app = rule.activityRule.scenario
        app.moveToState(Lifecycle.State.CREATED); SystemClock.setCurrentTimeMillis(SystemClock.uptimeMillis() + 61_000)
        rule.mainClock.autoAdvance = false   // no drawing of Compose from here on
        app.moveToState(Lifecycle.State.STARTED); assertNotNull(web()); assertFalse("gone without waiting for a drawing", web.isShown)
        rule.mainClock.autoAdvance = true; rule.waitForIdle(); assertNull(web())
    }

    @Test fun a_script_opens_no_window_and_a_page_before_the_player_is_no_endless_loading() {
        val web = open("https://vimeo.com/1234567"); val seen = shadowOf(web)
        val hidden = Class.forName("android.webkit.JsResult\$ResultReceiver")
        val answer = JsPromptResult::class.java.getConstructor(hidden).newInstance(ReflectionHelpers.createNullProxy(hidden))
        seen.webChromeClient!!.run { assertTrue(onJsAlert(web, vimeo, "x", answer)); assertTrue(onJsConfirm(web, vimeo, "x", answer)); assertTrue(onJsPrompt(web, vimeo, "x", null, answer)); assertTrue(onJsBeforeUnload(web, vimeo, "x", answer)) }
        rule.runOnIdle { assertTrue(seen.webViewClient!!.shouldOverrideUrlLoading(web, asks("https://consent.example/"))) }
        rule.onNodeWithText("This video could not be loaded.").assertIsDisplayed()
    }

    @Test fun it_ends_with_the_messages() {
        val web = open("https://youtu.be/Abcd1234_ef")
        rule.runOnIdle { graph.chat.forget() }; rule.waitForIdle()
        assertTrue(shadowOf(web).wasDestroyCalled()); assertNull(web())
    }

    @Test fun a_player_that_does_not_come_says_so_and_can_be_tried_again() {
        val web = open("https://vimeo.com/1234567"); val client = shadowOf(web).webViewClient!!
        fun answer(status: Int) = WebResourceResponse("text/html", "utf-8", status, "-", emptyMap(), null)
        rule.runOnIdle { client.onReceivedHttpError(web, asks(vimeo), answer(401)); client.onReceivedHttpError(web, asks("https://f.vimeocdn.com/p.js", page = false), answer(503)) }
        assertEquals(0, rule.onAllNodesWithText("This video could not be loaded.").fetchSemanticsNodes().size)
        rule.runOnIdle { client.onReceivedHttpError(web, asks(vimeo), answer(503)) }
        rule.onNodeWithText("This video could not be loaded.").assertIsDisplayed(); rule.onNodeWithText("Open on Vimeo").assertIsDisplayed()
        assertTrue(shadowOf(web).wasDestroyCalled())
        rule.onNodeWithText("Try again").performClick(); rule.waitForIdle()
        assertEquals(vimeo, shadowOf(web()!!).lastLoadedUrl)
        rule.runOnIdle { shadowOf(web()!!).webViewClient!!.onRenderProcessGone(web()!!, object : RenderProcessGoneDetail() { override fun didCrash() = true; override fun rendererPriorityAtExit() = 0 }) }
        rule.onNodeWithText("This video could not be loaded.").assertIsDisplayed()
    }

    @Test fun the_whole_screen_comes_at_once_and_back_leaves_only_that() {
        val web = open("https://youtu.be/Abcd1234_ef"); val chrome = shadowOf(web).webChromeClient!!; val film = View(rule.activity)
        fun fill() = rule.runOnUiThread { chrome.onShowCustomView(film) { chrome.onHideCustomView() }; assertTrue("a player out of sight stops", film.isAttachedToWindow) }
        fun back() = rule.runOnIdle { for (what in listOf(KeyEvent.ACTION_DOWN, KeyEvent.ACTION_UP)) web.rootView.dispatchKeyEvent(KeyEvent(what, KeyEvent.KEYCODE_BACK)) }
        fill(); rule.waitForIdle(); rule.runOnIdle { chrome.onHideCustomView() }
        assertFalse(film.isAttachedToWindow)
        fill(); rule.waitForIdle(); back(); rule.waitForIdle()
        assertFalse(film.isAttachedToWindow); assertNotNull(graph.watching); assertNotNull(web())
        back(); rule.waitForIdle()
        assertNull(graph.watching); assertTrue(shadowOf(web).wasDestroyCalled())
    }

    @Test fun it_can_end_while_it_has_the_whole_screen() {
        val web = open("https://youtu.be/Abcd1234_ef"); val film = View(rule.activity)
        rule.runOnUiThread { shadowOf(web).webChromeClient!!.onShowCustomView(film) {} }; rule.waitForIdle(); assertTrue(film.isAttachedToWindow)
        rule.runOnIdle { graph.watching = null }; rule.waitForIdle()
        assertFalse(film.isAttachedToWindow); assertTrue(shadowOf(web).wasDestroyCalled())
    }
}
