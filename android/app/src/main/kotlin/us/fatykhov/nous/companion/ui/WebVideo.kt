package us.fatykhov.nous.companion.ui

import android.annotation.SuppressLint
import android.content.Context
import android.net.Uri
import android.view.View
import android.webkit.CookieManager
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
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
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
internal fun WebVideo(graph: AppGraph, shown: Watching) = OnDark(shown.title, { graph.watching = null }) {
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
    if (!look.there) Text("Loading", style = NousType.body, color = t.muted)
    AndroidView(
        // A device can be without a web view, or have it switched off.
        { context -> FrameLayout(context).apply { try { look.web = playerOf(context, page, look) { UrlOpener.open(graph.appContext, it) }.also(::addView) } catch (_: Exception) { look.broken = true } } },
        Modifier.aspectRatio(16 / 9f),
        onRelease = { it.removeAllViews(); look.end() },
    )
    // In the background it stands still, its sound too.
    LifecycleStartEffect(look.web) { look.web?.onResume(); onStopOrDispose { look.web?.onPause() } }
    look.full?.let { full ->
        Dialog(look.leaveFull, DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
            (LocalView.current.parent as? DialogWindowProvider)?.window?.let { SideEffect { WindowCompat.getInsetsController(it, it.decorView).run { systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE; hide(WindowInsetsCompat.Type.systemBars()) } } }
            AndroidView({ full }, Modifier.fillMaxSize().background(Color.Black))
        }
    }
}

private class PlayerLook {
    var web by mutableStateOf<WebView?>(null)
    var there by mutableStateOf(false)
    var broken by mutableStateOf(false)
    /** What the player shows on the whole screen, after a press on its own button. */
    var full by mutableStateOf<View?>(null)
    var leaveFull: () -> Unit = {}

    /** Nothing of the visit stays on the device. */
    fun end() {
        val gone = web ?: return
        web = null; full = null
        gone.clearCache(true)
        WebStorage.getInstance().deleteAllData()
        gone.destroy()
    }
}

/** Only the player's own address can be the page here. Any other leaves the app, and only after a tap. */
@SuppressLint("SetJavaScriptEnabled")   // the player is a script; nothing of this app can be reached from it
private fun playerOf(context: Context, page: CardMedia.Page, look: PlayerLook, leave: (String) -> Unit): WebView {
    CookieManager.getInstance().setAcceptCookie(false)
    val player = Uri.parse(page.player)
    fun own(url: Uri) = url.scheme == "https" && url.authority == player.authority && url.path == player.path
    val web = WebView(context)
    web.setBackgroundColor(android.graphics.Color.TRANSPARENT)
    web.settings.run {
        javaScriptEnabled = true
        allowFileAccess = false; allowContentAccess = false; setGeolocationEnabled(false)
        safeBrowsingEnabled = false   // it would tell Google of each address; only two fixed ones are opened here
        userAgentString = withoutDevice(userAgentString)
    }
    web.webViewClient = object : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val url = request.url
            if (!request.isForMainFrame || own(url)) return false   // Vimeo loads its player again after its check for robots
            if (request.hasGesture() && url.scheme == "https") leave(url.toString())
            return true
        }
        /** A form that is sent does not come by the way above. */
        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest) =
            if (request.isForMainFrame && !own(request.url)) WebResourceResponse("text/plain", "utf-8", null) else null
        override fun onPageCommitVisible(view: WebView, url: String) { look.there = true }
        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) { if (request.isForMainFrame) look.broken = true }
        // 401 is Vimeo's check for robots, which is a page to be shown.
        override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, response: WebResourceResponse) { if (request.isForMainFrame && response.statusCode >= 500) look.broken = true }
        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean { look.full = null; look.broken = true; return true }
    }
    web.webChromeClient = object : WebChromeClient() {
        override fun onPermissionRequest(request: PermissionRequest) = request.deny()
        override fun onShowCustomView(view: View, callback: CustomViewCallback) { look.leaveFull = callback::onCustomViewHidden; look.full = view }
        override fun onHideCustomView() { look.full = null }
    }
    // YouTube plays only for who names itself, and asks for the app's ID in this form.
    web.loadUrl(page.player, if (page.name == "YouTube") mapOf("Referer" to "https://${context.packageName}") else emptyMap())
    return web
}

/** Without the model of the device and its build, which no player needs. Browsers send the same words in their place. */
internal fun withoutDevice(agent: String): String = agent.replace(Regex("Android .*?; wv|Android [^)]*"), "Android 10; K; wv")
