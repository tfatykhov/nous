package us.fatykhov.nous.companion.ui

import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebMessage
import android.webkit.WebMessagePort
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.HttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import us.fatykhov.nous.companion.core.Pages
import java.io.IOException
import java.net.InetAddress
import java.net.ServerSocket
import java.security.MessageDigest
import java.util.Base64
import kotlin.concurrent.thread

/** A document with all the headers it came with: they are what keeps a page from reaching anybody. */
internal class Served(val headers: Map<String, String>, val body: ByteArray) {
    private fun header(name: String) = headers.entries.firstOrNull { it.key.equals(name, ignoreCase = true) }?.value?.trim().orEmpty()
    private val rules get() = header("Content-Security-Policy")
    /** Whether a server, or one in between, left the rules on it that the page needs. */
    fun guards(page: Boolean) = "default-src 'none'" in rules && (!page || rules.startsWith("sandbox allow-scripts;") && header("Connection-Allowlist") == "()")
}

/** What Nous has at [address], read by the app itself. Null when there is no such page, or one without its rules. */
internal fun served(client: OkHttpClient, address: HttpUrl, agent: String, page: Boolean): Served? =
    client.newCall(Request.Builder().url(address).header("User-Agent", agent).build()).execute().use { got ->
        if (got.code != 200) null else Served(got.headers.names().associateWith { got.headers(it).joinToString(", ") }, got.body.bytes()).takeIf { it.guards(page) }
    }

private fun hashOf(script: String) = "'sha256-${Base64.getEncoder().encodeToString(MessageDigest.getInstance("SHA-256").digest(script.toByteArray()))}'"

/**
 * The app's own document around the shell. Once it stands, the app gives it one end of a channel, and only then does it load the shell.
 * It passes on known words of the page's own window, never the channel.
 */
private const val HOST_SCRIPT = """
let port, frame, owed = false, readyTold = false, errors = 0, linkAt = -1000, second = 0, queries = 0;
const page = () => frame && frame.contentWindow && frame.contentWindow.frames[0];
const say = m => port.postMessage(JSON.stringify(m));
function asks(m, to) {
  if (!Number.isInteger(m.id) || m.id < 0 || m.id > 1e9) return;
  const now = Math.floor(performance.now() / 1000);
  if (now !== second) { second = now; queries = 0; }
  if (queries++ >= 20) return to.postMessage({type: 'answer', id: m.id, ok: false, code: 'busy'}, '*');
  // A press in the page counts for this document too, and the page cannot make one up.
  if (m.type === 'ask') return say({type: 'ask', id: m.id, pressed: navigator.userActivation.isActive, text: typeof m.text === 'string' && m.text.length <= 600 ? m.text : null});
  let inputs = null;
  try { const text = JSON.stringify(m.inputs); if (text.length <= 2000) inputs = JSON.parse(text); } catch {}
  say({type: 'query', id: m.id, query: typeof m.query === 'string' && m.query.length <= 200 ? m.query : null, inputs});
}
addEventListener('message', e => {
  if (!port) {
    if (e.source || e.origin !== '' || e.ports.length !== 1) return;
    port = e.ports[0];
    port.onmessage = m => {
      const to = page(), word = JSON.parse(m.data);
      if (word.type === 'ping') owed = true;
      if (to) to.postMessage(word, '*');
    };
    frame = document.createElement('iframe');
    frame.title = 'Page';
    frame.referrerPolicy = 'no-referrer';
    frame.sandbox = 'allow-scripts allow-same-origin';
    frame.onload = () => say({type: 'loaded', page: !!page()});
    frame.src = location.pathname.replace(/app$/, 'shell');
    document.body.append(frame);
    return;
  }
  const m = e.data;
  if (!e.source || e.source !== page() || e.origin !== 'null' || !m || typeof m !== 'object') return;
  if (m.type === 'pong' && owed) { owed = false; say({type: 'pong'}); }
  if (m.type === 'ready' && !readyTold) { readyTold = true; say({type: 'ready'}); }
  if (m.type === 'error' && typeof m.message === 'string' && errors++ < 10) say({type: 'error', message: m.message.slice(0, 300)});
  if (m.type === 'query' || m.type === 'ask') asks(m, e.source);
  if (m.type === 'link' && typeof m.id === 'string' && performance.now() - linkAt > 500) { linkAt = performance.now(); say({type: 'link', id: m.id.slice(0, 1000)}); }
});
"""
private const val HOST = "<!doctype html><html lang=en><meta name=viewport content='width=device-width'><title>Page</title>" +
    "<style>html,body,iframe{margin:0;border:0;width:100%;height:100%;display:block}</style><body><script>$HOST_SCRIPT</script></body></html>"

/**
 * One page of Nous. The web view asks the app for everything, and gets the documents at [path] of [origin] as [read] gives them, nothing else:
 * no address of the page is ever contacted by the web view itself. What a page does without asking, only its headers stop, which [PageCheck] proves.
 * [heard] gets the words for [us.fatykhov.nous.companion.core.PageTalk]. [free]: ports on this device that the check leaves open.
 */
internal class PageWeb(context: Context, private val origin: String, private val path: String, read: (page: Boolean) -> Served?, heard: (String) -> Unit, gone: () -> Unit, free: Set<Int> = emptySet()) {
    val web = WebView(context)
    private var port: WebMessagePort? = null
    private var ended = false
    /** Its process is gone. Android allows such a web view only to be destroyed. */
    private var dead = false

    init {
        val home = "$path/app"
        val host = Served(mapOf("Content-Security-Policy" to "default-src 'none'; script-src ${hashOf(HOST_SCRIPT)}; style-src 'unsafe-inline'; frame-src $origin$path/shell; form-action 'none'; base-uri 'none'", "Referrer-Policy" to "no-referrer"), HOST.toByteArray())
        val plain = Uri.decode(path)
        fun freed(url: Uri) = url.scheme == "https" && url.host == "127.0.0.1" && url.port in free
        fun own(url: Uri) = "${url.scheme}://${url.encodedAuthority}" == origin && url.query == null
        web.setBackgroundColor(android.graphics.Color.TRANSPARENT)
        web.closed()
        web.settings.run { useWideViewPort = true; cacheMode = WebSettings.LOAD_NO_CACHE }
        web.webChromeClient = AsksNothing()
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = request.isForMainFrame || !own(request.url) && !freed(request.url)
            /** Every request comes by here, on a thread of its own. */
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val url = request.url
                if (url.scheme == "data" || url.scheme == "blob" || freed(url)) return null
                val document = if (!own(url) || request.method != "GET") null else when (url.path) {
                    "$plain/app" -> host.takeIf { request.isForMainFrame }
                    "$plain/shell" -> if (request.isForMainFrame) null else read(false)
                    plain -> if (request.isForMainFrame) null else read(true)
                    else -> null
                }
                return if (document == null) nothing() else WebResourceResponse("text/html", "utf-8", 200, "OK", document.headers, document.body.inputStream())
            }
            override fun onPageFinished(view: WebView, url: String) {
                if (port != null || ended || url != origin + home) return
                val (mine, its) = view.createWebMessageChannel()
                port = mine
                mine.setWebMessageCallback(object : WebMessagePort.WebMessageCallback() {
                    override fun onMessage(port: WebMessagePort, message: WebMessage) { if (!ended) message.data?.let(heard) }
                }, Handler(Looper.getMainLooper()))
                view.postWebMessage(WebMessage("", arrayOf(its)), Uri.parse(origin))
            }
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean { dead = true; if (!ended) gone(); return true }
        }
        web.loadUrl(origin + home)
    }

    fun say(words: String) { if (!ended && !dead) port?.postMessage(WebMessage(words)) }

    /** [then] comes when the next drawing shows the page as it is now. A page has taken its colours before the web view has drawn them. */
    fun drawn(then: () -> Unit) {
        if (!ended && !dead) web.postVisualStateCallback(0, object : WebView.VisualStateCallback() { override fun onComplete(requestId: Long) { if (!ended) then() } })
    }

    fun see(now: Boolean) { if (!ended && !dead) { if (now) web.onResume() else web.onPause() } }

    /** [stuck]: its scripts may never end. Every web view of the app shares their process, so the next page would wait for them. */
    fun end(stuck: Boolean = false) {
        if (ended) return
        ended = true
        port?.close()
        if (!dead) web.clearCache(true)
        WebStorage.getInstance().deleteAllData()
        if (stuck && !dead && Build.VERSION.SDK_INT >= 29) web.webViewRenderProcess?.terminate()
        web.destroy()
    }
}

/**
 * Whether this web view keeps to the rules that a page of Nous comes with. The app cannot know that from its version alone: it opens ports on this
 * device and loads two tiny pages that try to reach them. The one without the rules must arrive in each way, the one with them in none.
 */
internal object PageCheck {
    /** The headers of `nous/a2ui/page_frame.py` (`tests/test_android_pages_contract.py` compares them). */
    const val PAGE_RULES = "sandbox allow-scripts; default-src 'none'; script-src HASHES 'wasm-unsafe-eval'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; frame-src 'none'; worker-src blob:; object-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    const val SHELL_RULES = "default-src 'none'; style-src 'unsafe-inline'; frame-src ADDRESS; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
    private const val ORIGIN = "https://page.invalid"
    private val one = Mutex()

    private fun kept(context: Context) = context.getSharedPreferences("page-check", Context.MODE_PRIVATE)
    /** Of the web view, and of the app, whose check may be another one. */
    private fun version(context: Context): String? = try { WebView.getCurrentWebViewPackage()?.run { "$packageName $versionName, ${context.packageManager.getPackageInfo(context.packageName, 0).lastUpdateTime}" } } catch (_: Exception) { null }

    /** False: no page opens with this web view. Null: that is not known yet. */
    fun known(context: Context): Boolean? {
        val version = version(context) ?: return false
        if (!Pages.supports(try { WebSettings.getDefaultUserAgent(context) } catch (_: Exception) { "" })) return false
        return if (kept(context).getString("version", null) == version) kept(context).getBoolean("holds", false) else null
    }

    /** On the main thread. No result is no yes, but is asked for again the next time. */
    suspend fun holds(context: Context): Boolean = one.withLock {
        known(context)?.let { return it }
        val version = version(context)
        val result = measure(context) ?: return false
        kept(context).edit().putString("version", version).putBoolean("holds", result).apply()
        result
    }

    /** Null when it cannot be told: the page without the rules did not arrive in each way, or the other one never began. */
    suspend fun measure(context: Context): Boolean? {
        val doors = try { withContext(Dispatchers.IO) { List(2) { List(WAYS) { Door() } } } } catch (_: IOException) { return null }
        val (shut, open) = doors
        val webs = mutableListOf<PageWeb>()
        try {
            var began = false
            webs += PageWeb(context, ORIGIN, "/with", { page -> document(shut, "/with", page, rules = true) }, { if ("\"ready\"" in it) began = true }, {}, shut.map { it.port }.toSet())
            webs += PageWeb(context, ORIGIN, "/without", { page -> document(open, "/without", page, rules = false) }, {}, {}, open.map { it.port }.toSet())
            return withTimeoutOrNull(15_000) {
                while (!(began && open.all { it.came })) { if (shut.any { it.came }) return@withTimeoutOrNull false; delay(100) }
                delay(2_000)   // the page with the rules began first, and needs no longer than the other one
                shut.none { it.came }
            }
        } catch (_: Exception) {
            currentCoroutineContext().ensureActive()
            return null
        } finally {
            webs.forEach { it.end() }
            doors.flatten().forEach { it.close() }
        }
    }

    private const val WAYS = 3

    /** A change of the address, a request, and a connection of a call, which asks nobody. Each goes to a port of its own; that it gets there is enough, nobody answers. */
    private fun document(doors: List<Door>, path: String, page: Boolean, rules: Boolean): Served {
        val (address, request, call) = doors.map { it.port }
        val script = """
            setTimeout(() => { location = 'https://127.0.0.1:$address/'; }, 1500);
            top.postMessage({type: 'ready'}, '*');
            fetch('https://127.0.0.1:$request/', {mode: 'no-cors'}).catch(() => 0);
            const call = new RTCPeerConnection({iceServers: [{urls: 'turn:127.0.0.1:$call?transport=tcp', username: 'a', credential: 'a'}]});
            call.createDataChannel('a');
            call.createOffer().then(o => call.setLocalDescription(o));
        """.trimIndent()
        val body = if (page) "<!doctype html><script>$script</script>" else "<!doctype html><iframe src=\"$path\" sandbox=\"allow-scripts\"></iframe>"
        val headers = if (!rules) emptyMap() else if (page) mapOf("Connection-Allowlist" to "()", "Content-Security-Policy" to PAGE_RULES.replace("HASHES", hashOf(script))) else mapOf("Content-Security-Policy" to SHELL_RULES.replace("ADDRESS", ORIGIN + path))
        return Served(headers, body.toByteArray())
    }

    /** A port on this device that notes whether anybody [came]. */
    private class Door : AutoCloseable {
        private val socket = ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"))
        val port = socket.localPort
        @Volatile var came = false; private set
        init { thread(isDaemon = true) { try { while (true) { val guest = socket.accept(); came = true; try { guest.close() } catch (_: IOException) {} } } catch (_: IOException) {} } }   // until it is closed
        override fun close() = socket.close()
    }
}
