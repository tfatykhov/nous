package us.fatykhov.nous.companion.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.produceState
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.About
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Update
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.data.AppGraph
import java.time.Instant
import java.time.LocalDate

/** The day of a moment (ISO 8601) where the device is, or null for one that cannot be read. */
@Composable
internal fun dayOf(at: String): LocalDate? = ActivityRules.parseIsoMs(at)?.let { Instant.ofEpochMilli(it).atZone(LocalZone.current).toLocalDate() }

/** A tablet shows the list for days. */
@Composable
internal fun today(): LocalDate {
    val zone = LocalZone.current; val life = LocalLifecycleOwner.current
    val today by produceState(LocalDate.now(zone), zone, life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { while (true) { value = LocalDate.now(zone); delay(30_000) } } }
    return today
}

/** The [rows] in one block for each of their [days], under its name. */
internal fun <T> LazyListScope.byDay(rows: List<T>, days: List<LocalDate?>, today: LocalDate, key: (T) -> Any, row: @Composable (T) -> Unit) = itemsIndexed(rows, key = { _, it -> key(it) }) { i, one ->
    val t = LocalNousTheme.current
    val first = i == 0 || days[i - 1] != days[i]; val last = i == rows.lastIndex || days[i + 1] != days[i]
    Column(Modifier.widthIn(max = LocalLine.current).fillMaxWidth()) {
        if (first) Text(
            days[i]?.let { dayWords(it, today) } ?: "At an unknown time",
            Modifier.padding(top = if (i == 0) 0.dp else 24.dp, bottom = 8.dp).semantics { heading() }, style = NousType.group, color = t.text,
        )
        val top = if (first) Dimens.card else 0.dp; val low = if (last) Dimens.card else 0.dp
        Column(Modifier.clip(RoundedCornerShape(top, top, low, low)).background(t.surface)) {
            if (!first) Hairline(Modifier.padding(horizontal = 16.dp))
            row(one)
        }
    }
}

/** What work in the background has brought, by days, the newest first. */
@Composable
internal fun UpdatesScreen(graph: AppGraph, list: LazyListState, openCards: () -> Unit, open: (Long) -> Unit) {
    val t = LocalNousTheme.current
    val openSettings = LocalOpenSettings.current
    val updates = graph.updates
    val state = rememberShown(graph) { graph.chat.state }
    LifecycleResumeEffect(graph) {
        graph.updates.onScreen(true)
        onPauseOrDispose { graph.updates.onScreen(false) }
    }
    val rows = updates.rows
    Column(Modifier.fillMaxSize()) {
        TopBar(
            "Updates", connectionOf(state), Refusal.NOT_PAIRED.takeIf { state == ChatState.NOT_PAIRED },
            action = if (rows.any { it.unread }) { { BarButton("Mark all as read", enabled = !updates.saving) { graph.updates.readAll() } } } else null,
        )
        if (!state.open) { ChatClosed({ graph.chat }, openCards, openSettings); return@Column }
        if (updates.failed) Trouble("Could not load updates.") { graph.updates.load() }
        else if (updates.readFailed) Trouble("Could not mark as read.") { graph.updates.markAgain() }
        val today = today()
        val days = rows.map { dayOf(it.createdAt) }
        // The list holds on to the row at its top, and a new one would come in unseen above it.
        DisposableEffect(rows.firstOrNull()?.id) {
            if (list.firstVisibleItemIndex == 0 && list.firstVisibleItemScrollOffset == 0) list.requestScrollToItem(0)
            onDispose { }
        }
        LazyColumn(
            Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal)), list,
            PaddingValues(Dimens.edge), horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            if (rows.isEmpty() && !updates.failed) item(key = "none") {
                Text(
                    if (updates.loading || updates.unread == null) "Loading updates." else "Nothing yet. Reports from background work appear here.",
                    Modifier.widthIn(max = LocalLine.current).fillMaxWidth(), style = NousType.body, color = t.muted,
                )
            }
            byDay(rows, days, today, { it.id }) { update -> UpdateRow(update) { open(update.id) } }
            if (updates.more) item(key = "older") { TextButton("Load older updates", enabled = !updates.loading) { graph.updates.loadOlder() } }
        }
    }
}

@Composable
private fun UpdateRow(update: Update, open: () -> Unit) {
    val t = LocalNousTheme.current
    Column(
        Modifier.fillMaxWidth().clickable(onClickLabel = "open", role = Role.Button, onClick = open).padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(update.title, style = if (update.unread) NousType.group else NousType.body, color = t.text)
        About(update, if (update.unread) "Unread" else null, ActivityRules.parseIsoMs(update.createdAt)?.let { Words.clock(it, LocalZone.current) })
        if (update.preview.isNotEmpty()) Text(update.preview, style = NousType.small, color = t.muted, maxLines = 2, overflow = TextOverflow.Ellipsis)
    }
}

/** Where it is from, when it came, and in words what sets it apart. */
@Composable
private fun About(update: Update, unread: String?, time: String?) {
    val t = LocalNousTheme.current
    FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        for (word in listOf(update.source, time.orEmpty())) if (word.isNotEmpty()) Text(word, style = NousType.small, color = t.muted)
        if (update.kind == "warning") Text("Warning", style = NousType.smallStrong, color = t.crit)
        if (unread != null) Text(unread, style = NousType.smallStrong, color = t.accent)
    }
}

@Composable
internal fun Trouble(words: String, again: () -> Unit) = Box(Modifier.fillMaxWidth(), Alignment.TopCenter) {
    FlowRow(Modifier.widthIn(max = LocalLine.current + Dimens.edge * 2).fillMaxWidth().padding(start = Dimens.edge, end = 4.dp), itemVerticalAlignment = Alignment.CenterVertically) {
        Text(words, Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = LocalNousTheme.current.crit)
        TextButton("Try again", again)
    }
}

/** One update in full, drawn like a reply. [ask] takes it along into the chat. */
@Composable
internal fun ReportScreen(graph: AppGraph, id: Long, onBack: () -> Unit, openCards: () -> Unit, ask: (About) -> Unit) {
    val t = LocalNousTheme.current
    val openSettings = LocalOpenSettings.current
    val open = rememberShown(graph) { graph.chat.state.open }
    BackHandler(onBack = onBack)
    LaunchedEffect(id, open) { if (open) graph.updates.open(id) }
    val updates = graph.updates
    val report = updates.report?.takeIf { it.update.id == id }
    Column(Modifier.fillMaxSize()) {
        TopBar("Update", onBack = onBack, action = report?.let { { BarButton("Ask about this") { ask(About(id, it.update.title)) } } })
        if (!open) { ChatClosed({ graph.chat }, openCards, openSettings); return@Column }
        if (updates.readFailed) Trouble("Could not mark as read.") { graph.updates.markAgain() }
        Page(gap = 12.dp) {
            if (report == null) {
                val trouble = updates.trouble
                Text(trouble ?: "Loading", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = t.muted)
                if (trouble != null) TextButton("Try again") { graph.updates.open(id) }
                return@Page
            }
            val update = report.update
            Column(Modifier.padding(bottom = 8.dp), Arrangement.spacedBy(4.dp)) {
                Text(update.title, Modifier.semantics { heading() }, style = NousType.headline, color = t.text)
                val time = ActivityRules.parseIsoMs(update.createdAt)?.let { Words.clock(it, LocalZone.current) }
                About(update, null, listOfNotNull(dayOf(update.createdAt)?.let { dayWords(it, today()) }, time).joinToString(", "))
            }
            for (part in report.parts) when (part) {
                is ChatPart.Text -> ReplyText(part, graph, speaker = false, status = null, sign = null, copy = null, growing = false)
                is ChatPart.Chart -> ReplyChart(part.chart)
                else -> Quiet(NEWER_APP)
            }
        }
    }
}
