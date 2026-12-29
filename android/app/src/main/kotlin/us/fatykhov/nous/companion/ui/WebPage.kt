package us.fatykhov.nous.companion.ui

import android.content.Context
import android.net.Uri
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.mutableStateSetOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.LifecycleStartEffect
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Saveable
import us.fatykhov.nous.companion.data.UrlOpener
import java.io.IOException
import java.io.InputStream

/** The address a page of a file stands at. Names that end like this lead nowhere, on any network. */
private const val HOME = "file.invalid"

/**
 * Its scripts run in an origin of its own that shares nothing with anybody, and what it loads comes by [WebViewClient.shouldInterceptRequest].
 * Early connections and WebRTC do not come by there, and nothing in a web view switches them off (measured on web view 149). So before the
 * press there are no scripts at all, and the page is a [us.fatykhov.nous.companion.core.StillPage].
 */
private val RULES = mapOf(
    "Content-Security-Policy" to "sandbox allow-scripts allow-popups; default-src https: data: blob: 'unsafe-inline' 'unsafe-eval'; frame-src 'none'; base-uri 'none'; object-src 'none'",
    "Referrer-Policy" to "no-referrer", "X-DNS-Prefetch-Control" to "off",
)

/** Before the press. An older web view can fetch sound and video without asking the app. */
private val STILL_RULES = RULES.mapValues { (name, rule) -> if (name == "Content-Security-Policy") "$rule; media-src data: blob:" else rule }

private class PageLook {
    /** The addresses the page has asked for something in vain. */
    val wanted = mutableStateSetOf<String>()
    var web by mutableStateOf<WebView?>(null)
    var broken by mutableStateOf(false)
}

/** A page out of a file. It can come from a mail or from the web, so it gets nothing of the app, and from the internet nothing before the press. */
@Composable
internal fun ColumnScope.WebPage(graph: AppGraph, file: Saveable, page: Content.Page) {
    val t = LocalNousTheme.current
    val once = file.source.key to "the internet"   // like the addresses of a card: until the app starts anew
    val allowed = once in graph.allowed
    key(allowed) {
        val look = remember { PageLook() }
        val hosts = (page.still.hosts + look.wanted).sorted()
        if (!allowed && (page.still.run { scripts || less } || hosts.isNotEmpty())) Row(Modifier.fillMaxWidth().background(t.surfaceHover).padding(start = Dimens.edge, end = 4.dp).semantics { liveRegion = LiveRegionMode.Polite }, verticalAlignment = Alignment.CenterVertically) {
            Text(
                if (!page.still.scripts) if (hosts.isEmpty()) "Parts of this page are not shown yet." else "Parts of this page are on the internet: ${named(hosts)}"
                else (if (page.still.cut) "This is the beginning of the page. Its scripts are off, because they can reach the internet." else "The scripts of this page are off, because they can reach the internet.") + if (hosts.isEmpty()) "" else " It asks for ${named(hosts)}.",
                Modifier.weight(1f).padding(vertical = 10.dp), style = NousType.small, color = t.text,
            )
            TextButton(if (page.still.scripts) "Allow" else "Load them") { graph.allowed += once }
        }
        Box(Modifier.weight(1f).fillMaxWidth(), Alignment.Center) {
            if (look.broken) Text("This page cannot be shown here.", Modifier.padding(Dimens.edge), style = NousType.body, color = t.text, textAlign = TextAlign.Center)
            else AndroidView(
                // A device can be without a web view, or have it switched off.
                { context -> FrameLayout(context).apply { try { addView(pageOf(context, page, look, graph.http.elsewhere, if (allowed) (graph.people?.connected.orEmpty() + graph).flatMap { listOf(it.settings.baseUrl, it.webBaseUrl()) }.mapNotNull(::hostOf).toSet() else null) { UrlOpener.open(graph.appContext, it) }) } catch (_: Exception) { look.broken = true } } },
                Modifier.fillMaxSize(),
                onRelease = { it.removeAllViews(); look.web?.run { clearCache(true); WebStorage.getInstance().deleteAllData(); destroy() } },
            )
        }
        LifecycleStartEffect(look.web) { look.web?.onResume(); onStopOrDispose { look.web?.onPause() } }
    }
}

/** "a.com, b.com and 2 more". */
internal fun named(hosts: List<String>) = if (hosts.size <= 3) hosts.joinToString(", ") else hosts.take(2).joinToString(", ") + " and ${hosts.size - 2} more"

/** Read as [fetched] reads it. A dot at the end leads to the same place. */
private fun hostOf(address: String) = address.toHttpUrlOrNull()?.host?.trimEnd('.')

/** [never]: null while nothing may be loaded, else the addresses that stay closed also then, which are those of Nous. */
private fun pageOf(context: Context, page: Content.Page, look: PageLook, client: OkHttpClient, never: Set<String>?, leave: (String) -> Unit): WebView {
    val web = WebView(context)
    web.closed()
    web.settings.run { useWideViewPort = true; loadWithOverviewMode = true; builtInZoomControls = true; displayZoomControls = false; javaScriptEnabled = never != null && page.still.scripts }
    web.webViewClient = object : WebViewClient() {
        /** Nothing but the file itself is ever the page here. A link leaves the app after a press. */
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            if (!request.isForMainFrame) return false
            if (request.hasGesture() && request.url.host != HOME) leave(request.url.toString())
            return true
        }
        /** Every request comes by here, on a thread of its own. */
        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
            val url = request.url; val host = url.host?.lowercase()
            if (url.scheme == "data") return null
            if (host == HOME) return if (request.isForMainFrame && url.path == "/") try { if (never == null) answer("utf-8", page.still.text.byteInputStream(), STILL_RULES) else answer(if (page.utf8) "utf-8" else null, page.file.inputStream()) } catch (_: IOException) { nothing() } else nothing()
            if (never == null && host != null) view.post { look.wanted += host }
            return if (never != null && request.method == "GET") fetched(client, url.toString(), never) else nothing()
        }
        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean { look.broken = true; return true }
    }
    web.webChromeClient = AsksNothing()
    web.loadUrl("https://$HOME/")
    look.web = web
    return web
}

private fun answer(letters: String?, page: InputStream, rules: Map<String, String> = RULES) = WebResourceResponse("text/html", letters, 200, "OK", rules, page)

/**
 * What a page asks for, once it may. The app fetches it itself, with the client that never has the token: a web view would tell every
 * address the id of the app, and follow it to Nous's own. Whose page it is and where it came from, nobody learns.
 */
internal fun fetched(client: OkHttpClient, address: String, never: Set<String>): WebResourceResponse {
    var at = address.toHttpUrlOrNull() ?: return nothing()
    repeat(5) {   // the scripts of charts often stand behind an address that leads on
        if (!at.isHttps || at.host.trimEnd('.') in never) return nothing()
        val got = try { client.newCall(Request.Builder().url(at).build()).execute() } catch (_: IOException) { return nothing() }
        if (got.code in 200..299 || got.code in 400..599) {
            val type = got.body.contentType()
            return WebResourceResponse(type?.let { "${it.type}/${it.subtype}" }, type?.charset()?.name(), got.code, "Loaded", got.headers.toMap(), got.body.byteStream())
        }
        got.use { at = it.header("Location")?.let(at::resolve) ?: return nothing() }
    }
    return nothing()
}

internal fun nothing() = WebResourceResponse("text/plain", "utf-8", 403, "Not loaded", emptyMap(), "".byteInputStream())
