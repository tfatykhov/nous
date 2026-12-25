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
import androidx.compose.ui.semantics.selected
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

/** The name of the block for a day. */
internal fun blockOf(day: LocalDate?, today: LocalDate) = day?.let { dayWords(it, today) } ?: "At an unknown time"

/** The [rows] in blocks. [names] has the name of each row's block; those of one block follow each other. */
internal fun <T> LazyListScope.inBlocks(rows: List<T>, names: List<String>, key: (T) -> Any, row: @Composable (T) -> Unit) = itemsIndexed(rows, key = { _, it -> key(it) }) { i, one ->
    val t = LocalNousTheme.current
    val first = i == 0 || names[i - 1] != names[i]; val last = i == rows.lastIndex || names[i + 1] != names[i]
    Column(Modifier.widthIn(max = LocalLine.current).fillMaxWidth()) {
        if (first) Text(
            names[i],
            Modifier.padding(top = if (i == 0) 0.dp else 24.dp, bottom = 8.dp).semantics { heading() }, style = NousType.group, color = t.text,
        )
        val top = if (first) Dimens.card else 0.dp; val low = if (last) Dimens.card else 0.dp
        Column(Modifier.clip(RoundedCornerShape(top, top, low, low)).background(t.surface)) {
            if (!first) Hairline(Modifier.padding(horizontal = 16.dp))
            row(one)
        }
    }
}

/** Where the reader is in the list, and what stands under "Needs a look". Kept above the routes: one that was opened has not moved when they come back to the list. */
internal class UpdatesPlace {
    val list = LazyListState()
    private val look = mutableSetOf<Long>()
    private var day: LocalDate? = null

    /** The ids of [rows] that need a look: unread or of [today], and once there until the list is left or the day ends. */
    fun look(rows: List<Update>, days: Map<Long, LocalDate?>, today: LocalDate): Set<Long> {
        if (day != today) { look.clear(); day = today }
        for (one in rows) if (one.needsLook && (one.unread || days[one.id] == today)) look += one.id
        return look
    }
    fun left() = look.clear()
}

private val GROUP_WORDS = mapOf(null to "All", "checks" to "Checks", "tasks" to "Tasks", "goals" to "Goals")

/** What work in the background has brought: first what needs a look, then the rest by days, the newest first. [shown] is the one that stands beside the list. */
@Composable
internal fun UpdatesScreen(graph: AppGraph, place: UpdatesPlace, shown: Long?, openCards: () -> Unit, open: (Long) -> Unit) {
    val list = place.list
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
            action = if ((updates.unread ?: 0) > 0 && rows.isNotEmpty() && updates.group == null) { { BarButton("Mark all as read", enabled = !updates.saving) { graph.updates.readAll() } } } else null,
        )
        if (!state.open) { ChatClosed({ graph.chat }, openCards, openSettings); return@Column }
        if (updates.failed) Trouble("Could not load updates.") { graph.updates.load() }
        else if (updates.readFailed) Trouble("Could not mark as read.") { graph.updates.markAgain() }
        val today = today()
        val days = rows.associate { it.id to dayOf(it.createdAt) }
        val look = place.look(rows, days, today)
        val sorted = rows.filter { it.id in look } + rows.filter { it.id !in look }
        // The list holds on to the row at its top, and a new one would come in unseen above it.
        DisposableEffect(rows.firstOrNull()?.id) {
            if (list.firstVisibleItemIndex == 0 && list.firstVisibleItemScrollOffset == 0) list.requestScrollToItem(0)
            onDispose { }
        }
        LazyColumn(
            Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal)), list,
            PaddingValues(Dimens.edge), horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            if (updates.grouped) item(key = "groups") {
                FlowRow(Modifier.widthIn(max = LocalLine.current).fillMaxWidth().padding(bottom = 16.dp), Arrangement.spacedBy(8.dp), Arrangement.spacedBy(8.dp)) {
                    for ((group, name) in GROUP_WORDS) Filter(name, updates.group == group) { list.requestScrollToItem(0); graph.updates.choose(group) }
                }
            }
            if (rows.isEmpty() && !updates.failed) item(key = "none") {
                Text(
                    if (updates.loading || updates.unread == null) "Loading updates." else if (updates.group != null) "No updates in this group." else "Nothing yet. Reports from background work appear here.",
                    Modifier.widthIn(max = LocalLine.current).fillMaxWidth(), style = NousType.body, color = t.muted,
                )
            }
            inBlocks(sorted, sorted.map { if (it.id in look) "Needs a look" else blockOf(days[it.id], today) }, { it.id }) { one ->
                UpdateRow(one, days[one.id]?.takeIf { one.id in look && it != today }?.let { dayWords(it, today) }, one.id == shown) { open(one.id) }
            }
            if (updates.more) item(key = "older") { TextButton("Load older updates", enabled = !updates.loading) { graph.updates.loadOlder() } }
        }
    }
}

/** [day]: named where the block does not. */
@Composable
private fun UpdateRow(update: Update, day: String?, shown: Boolean, open: () -> Unit) {
    val t = LocalNousTheme.current
    Column(
        Modifier.fillMaxWidth().then(if (shown) Modifier.background(t.mine) else Modifier).clickable(onClickLabel = "open", role = Role.Button, onClick = open)
            .semantics { if (shown) selected = true }.padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(update.title, style = if (update.unread) NousType.group else NousType.body, color = t.text)
        About(update, if (update.unread) "Unread" else null, listOfNotNull(day, ActivityRules.parseIsoMs(update.createdAt)?.let { Words.clock(it, LocalZone.current) }).joinToString(", "))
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

/** One update in full, drawn like a reply. [ask] takes it along into the chat. [byList]: its list stands beside it, so there is nothing to hide. */
@Composable
internal fun ReportScreen(graph: AppGraph, id: Long, byList: Boolean, onBack: () -> Unit, openCards: () -> Unit, ask: (About) -> Unit) {
    val t = LocalNousTheme.current
    val openSettings = LocalOpenSettings.current
    val open = rememberShown(graph) { graph.chat.state.open }
    BackHandler(onBack = onBack)
    val updates = graph.updates
    LaunchedEffect(id, open, updates.rev) { if (open) graph.updates.open(id) }   // a file can come while it is being read
    val report = updates.report?.takeIf { it.update.id == id }
    Column(Modifier.fillMaxSize()) {
        TopBar("Update", onBack = onBack.takeUnless { byList }, action = report?.takeIf { open }?.let { { BarButton("Ask about this") { ask(About(id, it.update.title)) } } })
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
            report.parts.forEachIndexed { i, part -> when (part) {
                is ChatPart.Text -> ReplyText(part, graph, speaker = false, status = null, sign = null, copy = null, growing = false)
                is ChatPart.Chart -> ReplyChart(part.chart)
                is ChatPart.File -> ReplyFile(part.file, graph, below = report.parts.rowAt(i - 1))
                else -> Quiet(NEWER_APP)
            } }
        }
    }
}
