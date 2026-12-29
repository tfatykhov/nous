package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import android.widget.FrameLayout
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.lifecycle.compose.LifecycleStartEffect
import kotlinx.coroutines.Job
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.longOrNull
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import us.fatykhov.nous.companion.core.ActionResult
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.core.PageNews
import us.fatykhov.nous.companion.core.PageStatus
import us.fatykhov.nous.companion.core.PageTalk
import us.fatykhov.nous.companion.core.PageUpdates
import us.fatykhov.nous.companion.core.Pages
import us.fatykhov.nous.companion.core.encodeURIComponent
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.UrlOpener
import java.io.IOException

/** A page that Nous made, as a card: what it is, and the way to it. Nothing of the page itself is loaded before the press. */
@Composable
fun PageFrameView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val graph = host.graph; val t = LocalNousTheme.current
    val title = rememberShown(host) { titleOf(host) }
    var failed by remember { mutableStateOf<ActionResult?>(null) }
    Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Column {
            Text("Page made by Nous", style = NousType.small, color = t.muted)
            Text(title, style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() })
        }
        host.text(node.props["summary"], node.scope).let { if (it.isNotEmpty()) Text(it, style = NousType.body, color = t.text) }
        Pages.words(node.props["reads"]).let { if (it.isNotEmpty()) Text("Reads: " + it.joinToString("; "), style = NousType.small, color = t.muted) }
        FlowRow(Modifier.fillMaxWidth(), Arrangement.SpaceBetween, Arrangement.spacedBy(8.dp), itemVerticalAlignment = Alignment.CenterVertically) {
            if (remember(graph.page) { PageCheck.known(graph.appContext) } == false) InChrome(graph, host.surfaceId)
            else NousButton({ graph.page = host.surfaceId }, Modifier.semantics { contentDescription = "Open, $title" }) { Text("Open") }
            CloseForGood(title, node.componentId) { failed = it }
        }
        failed?.let { ActionError(it.message, it.refusal) }
    }
}

@Composable
private fun InChrome(graph: AppGraph, id: String) = NousButton({ UrlOpener.open(graph.appContext, graph.webBaseUrl() + "/companion/a/" + encodeURIComponent(id), first = "com.android.chrome") }) { Text("Open this in Chrome") }

private fun titleOf(host: SurfaceHost) = host.surface?.title.orEmpty().ifBlank { "Page" }

/** The address of a link that the card declares, if it may be opened. The page only knows its name. */
internal fun pageLink(links: JsonElement?, id: String): String? =
    (links as? JsonArray)?.firstOrNull { (it as? JsonObject)?.get("id")?.stringOrNull == id }?.let { (it as JsonObject)["url"]?.stringOrNull }
        ?.toHttpUrlOrNull()?.takeIf { it.isHttps && it.username.isEmpty() && it.password.isEmpty() }?.toString()

private fun Color.css() = "#%06x".format(toArgb() and 0xffffff)

/** One page over the whole screen. */
@Composable
internal fun PageScreen(graph: AppGraph, id: String) {
    val close = { graph.page = null }
    WholeScreen(LocalNousTheme.current, close, {}) { key(id) { OpenPage(graph, id, close) } }
}

@Composable
private fun OpenPage(graph: AppGraph, id: String, close: () -> Unit) {
    val t = LocalNousTheme.current
    val host = remember(graph, id) { SurfaceHost(graph, id) }
    val live = rememberShown(graph) { graph.store.connection == Connection.LIVE }
    val there = rememberShown(host) { host.surface != null }
    // Closed while it was connected: that stays so when the connection goes.
    val gone = remember { booleanArrayOf(false) }.also { if (there) it[0] = false else if (live) it[0] = true }[0]
    // Kept for the time that the app connects anew.
    val card = rememberShown(host) { host.surface?.components?.values?.firstOrNull { it["component"]?.stringOrNull == "PageFrame" } }
    val last = remember { arrayOf(card) }.also { if (card != null) it[0] = card }[0]
    val name = rememberShown(host) { host.surface?.let { titleOf(host) } }
    val title = remember { arrayOf("Page") }.also { if (name != null) it[0] = name }[0]
    val meta = rememberShown(host) { (host.surface?.dataModel as? JsonObject)?.get("meta") }
    val isLive = ((meta as? JsonObject)?.get("live") as? JsonPrimitive)?.booleanOrNull == true
    val zone = LocalZone.current
    var tries by remember { mutableIntStateOf(0) }
    var status by remember { mutableStateOf(PageStatus.LOADING) }
    var problem by remember { mutableStateOf("") }
    var refused by remember { mutableStateOf<ActionResult?>(null) }
    var asked by remember { mutableStateOf<String?>(null) }
    val quiet = remember { longArrayOf(0) }   // a page that asks again and again must not stand in the way of Close
    val answered = { asked = null; quiet[0] = SystemClock.elapsedRealtime() + 3_000 }
    var busy by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()
    val holds by produceState<Boolean?>(null) { value = PageCheck.holds(graph.appContext) }
    var refreshing by remember { mutableStateOf<Job?>(null) }
    // Also ends a refresh for the version before.
    val fresh = { refreshing?.cancel(); busy = false; status = PageStatus.LOADING; problem = ""; refused = null; asked = null }
    val again: () -> Unit = { fresh(); tries++ }
    val version = (last?.get("version") as? JsonPrimitive)?.intOrNull
    var news by remember(version, tries) { mutableStateOf(PageNews()) }
    val updates = remember(version, tries) {
        PageUpdates(scope, (last?.get("refreshSeconds") as? JsonPrimitive)?.longOrNull ?: 0,
            { Pages.composedAt((host.surface?.dataModel as? JsonObject)?.get("meta"))?.let { System.currentTimeMillis() - it } }, SystemClock::elapsedRealtime,
            { graph.engine.callAgentFunction(id, "app.refresh", Pages.AUTO) }) { news = it; if (!it.failed) refused = null }
    }
    LifecycleStartEffect(updates) { updates.front(true); onStopOrDispose { updates.front(false) } }
    val running = holds == true && !gone && (status == PageStatus.LOADING || status == PageStatus.READY)
    LaunchedEffect(updates, live, running, status) { updates.see(running && status == PageStatus.READY, live) }
    val refresh: () -> Unit = {
        if (!isLive) again() else {
            busy = true; refused = null; updates.pressed()
            refreshing = scope.launch {
                val got = graph.engine.callAgentFunction(id, "app.refresh", JsonObject(emptyMap()))
                ensureActive()
                if (!got.ok) refused = ActionResult(false, got.message, refusal = got.refusal)
                busy = false
                updates.answered(got)
            }
        }
    }
    BoxWithConstraints(Modifier.fillMaxSize().background(t.bg).windowInsetsPadding(WindowInsets.safeDrawing)) {
        val beside = maxWidth >= 160.dp + 200.dp * LocalDensity.current.fontScale
        @Composable fun Actions() { TextButton(if (busy) "Refreshing" else "Refresh", enabled = running && live && !busy, onClick = refresh); TextButton("Close", close) }
        Column(Modifier.fillMaxSize()) {
            Row(Modifier.fillMaxWidth().padding(start = Dimens.edge, end = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                Column(Modifier.weight(1f).padding(vertical = 8.dp)) {
                    Text(title, Modifier.semantics { heading() }, style = NousType.rowValue, color = t.text, maxLines = 2, overflow = TextOverflow.Ellipsis)
                    if (!gone) Text(if (live) Pages.age(meta, zone, news) else "Offline", style = NousType.small, color = if (live && !(isLive && news.failed)) t.muted else t.warn)
                }
                if (beside) Actions()
            }
            if (!beside) FlowRow(Modifier.fillMaxWidth().padding(horizontal = 4.dp), Arrangement.SpaceBetween) { Actions() }
            Hairline()
            val note = refused?.message ?: if (problem.isNotEmpty() && running) "This page has a problem: $problem" else null
            if (note != null) Text(note, Modifier.padding(horizontal = Dimens.edge, vertical = 8.dp).semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.crit, maxLines = 3, overflow = TextOverflow.Ellipsis)
            Box(Modifier.weight(1f).fillMaxWidth(), Alignment.Center) {
                when {
                    gone || holds == true && (version == null || status == PageStatus.UNAVAILABLE) -> Said("This page is unavailable.")
                    holds == false -> Said(host.text(last?.get("summary"), null).ifEmpty { "This page cannot be shown here." }) { InChrome(graph, id) }
                    status == PageStatus.STOPPED -> Said("This page stopped responding") { NousButton(again, kind = ButtonKind.Primary) { Text("Reload") } }
                    status == PageStatus.LATE -> Said("This page did not open.") { NousButton(again, kind = ButtonKind.Primary) { Text("Try again") } }
                    else -> {
                        if (holds == true && version != null) key(version, tries) {
                            Frame(graph, host, Pages.path(id, version), live, Pages.words(last["queries"]), { status = it }, { name -> if (asked == null && SystemClock.elapsedRealtime() >= quiet[0]) asked = pageLink(last["links"], name) }) { problem = it }
                        }
                        // Over the page, which is see-through and has no colours yet. Hidden itself it might draw nothing and never be ready.
                        if (status == PageStatus.LOADING) Box(Modifier.fillMaxSize().background(t.bg), Alignment.Center) { Text("Opening page…", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = t.muted) }
                    }
                }
            }
        }
    }
    asked?.let { url -> AskFirst("Open this link?", url, "Open link", "Cancel", onConfirm = { answered(); UrlOpener.open(graph.appContext, url) }, onDismiss = answered, danger = false) }
    // Another version under the same card begins anew.
    val shown = remember { arrayOf(version) }
    LaunchedEffect(version) { if (shown[0] != version) { shown[0] = version; fresh() } }
}

@Composable
private fun Said(words: String, action: @Composable () -> Unit = {}) = Column(Modifier.verticalScroll(rememberScrollState()).padding(Dimens.edge), Arrangement.spacedBy(16.dp), Alignment.CenterHorizontally) {
    Text(words, Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = LocalNousTheme.current.text, textAlign = TextAlign.Center)
    action()
}

/** The page itself. It goes with this place, and with it all that it kept. */
@Composable
private fun Frame(graph: AppGraph, host: SurfaceHost, path: String, live: Boolean, queries: List<String>, status: (PageStatus) -> Unit, link: (String) -> Unit, error: (String) -> Unit) {
    val t = LocalNousTheme.current
    val scope = rememberCoroutineScope()
    val tell by rememberUpdatedState(status); val open by rememberUpdatedState(link)
    var web by remember { mutableStateOf<PageWeb?>(null) }
    val talk = remember { PageTalk(scope, { web?.say(it) }, { if (it == PageStatus.READY) web?.drawn { tell(it) } else tell(it) }, { open(it) }, error, queries) { query, inputs -> graph.engine.callAgentFunction(host.surfaceId, "app.query", Pages.question(query, inputs)) } }
    val data = rememberShown(host) { host.surface?.dataModel }
    val colors = mapOf("--bg" to t.bg, "--surface" to t.surface, "--text" to t.text, "--muted" to t.muted, "--accent" to t.accent, "--border" to t.border).mapValues { it.value.css() }
    SideEffect { talk.online(live); if (data != null) talk.data(data) }
    LaunchedEffect(colors) { talk.theme(colors) }
    AndroidView(
        { context ->
            FrameLayout(context).apply {
                val home = graph.settings.baseUrl.toHttpUrlOrNull()
                if (home == null) post { tell(PageStatus.UNAVAILABLE) } else try {
                    val agent = withoutDevice(android.webkit.WebSettings.getDefaultUserAgent(context))
                    web = PageWeb(context, home.resolve("/").toString().trimEnd('/'), path, { page ->
                        val got = try { served(graph.http.files, home.resolve(if (page) path else "$path/shell")!!, agent, page) } catch (_: IOException) { post { if (isAttachedToWindow) tell(PageStatus.LATE) }; return@PageWeb null }
                        if (got == null) post { if (isAttachedToWindow) tell(PageStatus.UNAVAILABLE) }
                        got
                    }, talk::heard, { tell(PageStatus.STOPPED) }).also { addView(it.web) }
                } catch (_: Exception) { post { tell(PageStatus.UNAVAILABLE) } }   // a device can be without a web view
            }
        },
        Modifier.fillMaxSize(),
        onRelease = {
            it.removeAllViews()
            // Not when the next version takes its place: that one already loads in the same process.
            val stuck = talk.hangs || !talk.answers && graph.page == null
            talk.stop(); web?.end(stuck)
        },
    )
    LifecycleStartEffect(web) {
        web?.see(true); talk.see(true)
        onStopOrDispose { talk.see(false); web?.see(false) }
    }
}
