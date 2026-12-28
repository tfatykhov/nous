package us.fatykhov.nous.companion.ui

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.os.SystemClock
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.JsPromptResult
import android.webkit.JsResult
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.DialogWindowProvider
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.compose.LifecycleStartEffect
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.data.Watching

/** A video in the player of YouTube or Vimeo, over the whole screen. The way to their own page stays below it: not every video may be played elsewhere. */
@Composable
internal fun WebVideo(graph: AppGraph, shown: Watching) = OnDark(graph, shown.title, { graph.watching = null }) {
    var tries by remember(shown) { mutableIntStateOf(0) }
    Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) { key(shown, tries) { Player(graph, shown.page) { tries++ } } }
    // Below and never over the player, which YouTube's rules forbid.
    Box(Modifier.align(Alignment.CenterHorizontally)) { TextButton("Open on ${shown.page.name}") { UrlOpener.open(graph.appContext, shown.page.url) } }
}

@Composable
private fun Player(graph: AppGraph, page: CardMedia.Page, again: () -> Unit) {
    val t = LocalNousTheme.current
    val look = remember { PlayerLook() }
    if (look.broken) {
        Column(Modifier.padding(Dimens.edge), horizontalAlignment = Alignment.CenterHorizontally) {
            Text("This video could not be loaded.", style = NousType.body, color = t.text)
            TextButton("Try again", onClick = again)
        }
        return
    }
    // The page has no ground of its own: the word stays behind it until the player covers it, also during Vimeo's check for robots.
    Text("Loading", if (look.there) Modifier.clearAndSetSemantics {} else Modifier, style = NousType.body, color = t.muted)
    AndroidView(
        // A device can be without a web view, or have it switched off.
        { context -> FrameLayout(context).apply { try { look.web = playerOf(context, page, look) { UrlOpener.open(graph.appContext, it) }.also(::addView) } catch (_: Exception) { look.broken = true } } },
        Modifier.aspectRatio(16 / 9f),
        onRelease = { it.removeAllViews(); look.end() },
    )
    // In the background it stands still, its sound too. YouTube's player goes on by itself on the way back, which surprises after a while: then it is closed.
    val window = (LocalView.current.parent as? DialogWindowProvider)?.window
    LifecycleStartEffect(look.web) {
        if (look.leftAt.let { it != null && SystemClock.elapsedRealtime() - it > AWAY_MS }) {
            window?.decorView?.visibility = View.GONE   // now, before anything is drawn: a tap meant for the player must not land on what lies below
            graph.watching = null
        } else look.web?.onResume()
        // A web view stops a film by itself, but not a sound without a picture.
        onStopOrDispose { look.leftAt = SystemClock.elapsedRealtime(); look.web?.run { evaluateJavascript("document.querySelectorAll('video,audio').forEach(it => it.pause())", null); onPause() } }
    }
    BackHandler(look.full != null) { look.leaveFull() }
    if (look.full != null && window != null) DisposableEffect(window) {
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars.hide(WindowInsetsCompat.Type.systemBars())
        onDispose { bars.show(WindowInsetsCompat.Type.systemBars()) }
    }
}

private const val AWAY_MS = 60_000L

private class PlayerLook {
    var web by mutableStateOf<WebView?>(null)
    var there by mutableStateOf(false)
    var broken by mutableStateOf(false)
    /** When the app was last left, on the clock that also runs while the device sleeps. */
    var leftAt: Long? = null
    /** What the player shows on the whole screen, after a press on its own button. */
    var full by mutableStateOf<View?>(null); private set
    var leaveFull: () -> Unit = {}

    /** At once and in the window of the player: one that is out of sight for a moment stops its video. */
    fun fill(view: View, leave: () -> Unit) {
        view.setBackgroundColor(android.graphics.Color.BLACK)
        (web?.rootView as? ViewGroup ?: return leave()).addView(view, ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        full = view; leaveFull = leave
    }

    fun small() { (full?.parent as? ViewGroup)?.removeView(full); full = null }

    /** What is left after this goes when the app starts anew. */
    fun end() {
        val gone = web ?: return
        // Not at once: the window may just be going, and it still counts its views.
        full?.let { film -> (film.parent as? ViewGroup)?.run { post { removeView(film) } } }
        full = null; web = null
        gone.clearCache(true)
        WebStorage.getInstance().deleteAllData()
        gone.destroy()
    }
}

/** Only the player's own address can be the page here. Any other leaves the app, and only after a tap. */
private fun playerOf(context: Context, page: CardMedia.Page, look: PlayerLook, leave: (String) -> Unit): WebView {
    val player = Uri.parse(page.player)
    fun own(url: Uri) = url.scheme == "https" && url.authority == player.authority && url.path == player.path
    val web = WebView(context)
    web.setBackgroundColor(android.graphics.Color.TRANSPARENT)
    web.closed()
    web.webViewClient = object : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val url = request.url
            if (!request.isForMainFrame || own(url)) return false   // Vimeo loads its player again after its check for robots
            if (request.hasGesture() && url.scheme == "https") leave(url.toString())
            else if (!look.there) look.broken = true   // it wants another page first, one for consent for example
            return true
        }
        /** A form that is sent does not come by the way above. */
        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest) =
            if (request.isForMainFrame && !own(request.url)) WebResourceResponse("text/plain", "utf-8", null) else null
        override fun onPageCommitVisible(view: WebView, url: String) { look.there = true }
        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) { if (request.isForMainFrame) look.broken = true }
        // 401 is Vimeo's check for robots, which is a page to be shown.
        override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, response: WebResourceResponse) { if (request.isForMainFrame && response.statusCode >= 500) look.broken = true }
        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean { look.small(); look.broken = true; return true }
    }
    web.webChromeClient = object : AsksNothing() {
        override fun onShowCustomView(view: View, callback: CustomViewCallback) = look.fill(view, callback::onCustomViewHidden)
        override fun onHideCustomView() = look.small()
    }
    // YouTube plays only for who names itself, and asks for the app's ID in this form.
    web.loadUrl(page.player, if (page.name == "YouTube") mapOf("Referer" to "https://${context.packageName}") else emptyMap())
    return web
}

/** Scripts may run, but nothing of the app or the device can be reached from them. */
@SuppressLint("SetJavaScriptEnabled")
internal fun WebView.closed() {
    CookieManager.getInstance().setAcceptCookie(false)
    settings.run {
        javaScriptEnabled = true
        allowFileAccess = false; allowContentAccess = false; setGeolocationEnabled(false)
        safeBrowsingEnabled = false   // it would tell Google of each address
        userAgentString = withoutDevice(userAgentString)
    }
}

/** A page gets no right of the device, and none of its questions is shown. */
internal open class AsksNothing : WebChromeClient() {
    override fun onPermissionRequest(request: PermissionRequest) = request.deny()
    override fun onJsAlert(view: WebView, url: String, message: String, result: JsResult) = true.also { result.cancel() }
    override fun onJsConfirm(view: WebView, url: String, message: String, result: JsResult) = true.also { result.cancel() }
    override fun onJsPrompt(view: WebView, url: String, message: String, preset: String?, result: JsPromptResult) = true.also { result.cancel() }
    override fun onJsBeforeUnload(view: WebView, url: String, message: String, result: JsResult) = true.also { result.confirm() }
}

/**
 * Without the model of the device and its build, which no player needs. Browsers send the same words in their place. The word
 * "Version" goes too: a web view that finds its own name whole in this one also gives the model and Android's version to each page that asks.
 */
internal fun withoutDevice(agent: String): String = agent.replace(Regex("Android .*?; wv|Android [^)]*"), "Android 10; K; wv").replace(Regex("Version/\\S+ "), "")
