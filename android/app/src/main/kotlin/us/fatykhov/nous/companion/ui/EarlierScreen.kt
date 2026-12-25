package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.buildAnnotatedString
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.text.withStyle
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.LifecycleStartEffect
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.Conversation
import us.fatykhov.nous.companion.core.Days
import us.fatykhov.nous.companion.core.Earlier
import us.fatykhov.nous.companion.core.Hit
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.data.AppGraph
import kotlinx.coroutines.flow.first
import java.time.LocalDate
import java.time.YearMonth
import java.time.format.DateTimeFormatter
import java.util.Locale

/** Where the reader is in the list and in the conversation last opened. Kept above the routes, so the place survives a look at a card. */
class EarlierPlace {
    val list = LazyListState()
    /** The message that a search led to, until the reader scrolls. */
    internal var found by mutableStateOf<Long?>(null)
    private var session: String? = null
    private var reader = ChatPlace(first = 0)
    fun reader(session: String): ChatPlace {
        if (session != this.session) { this.session = session; reader = ChatPlace(first = 0) }
        return reader
    }
}

/**
 * The conversations before the current one, by days, the newest first, or the messages with the words that were searched for.
 * [shown] is the conversation that stands beside the list; [open] with null closes it.
 */
@Composable
internal fun EarlierScreen(graph: AppGraph, place: EarlierPlace, shown: String?, onBack: () -> Unit, openCards: () -> Unit, open: (String?) -> Unit) {
    val t = LocalNousTheme.current
    val openSettings = LocalOpenSettings.current
    val chatOpen = rememberShown(graph) { graph.chat.state.open }
    val zone = LocalZone.current; val today = today()
    val start = rememberShown(graph) { graph.chat.start }   // when another conversation begins, the one before it comes into the list
    LifecycleResumeEffect(graph, zone, start, chatOpen) {
        if (chatOpen) graph.earlier.load(zone)
        onPauseOrDispose { }
    }
    val named = mapOf("Today" to Days(today, today), "Yesterday" to today.minusDays(1).let { Days(it, it) }, "Last 7 days" to Days(today.minusDays(6), today))
    var choosing by rememberSaveable { mutableStateOf(false) }
    val earlier = graph.earlier; val list = earlier.list; val rows = list.rows
    val search = earlier.search; val hits = search.hits
    /** Another search, or none: the message that was found goes with its row. */
    fun anew(what: Earlier.Search.() -> Unit) {
        val opened = search.opened
        choosing = false
        graph.earlier.search.what()
        place.list.requestScrollToItem(0)
        if (opened != null && opened.session == shown && search.opened == null) open(null)
    }
    fun open(hit: Hit) { graph.earlier.search.open(hit); graph.past = hit.session to hit.id; open(hit.session) }
    fun show(days: Days?) { choosing = false; place.list.requestScrollToItem(0); graph.earlier.load(zone, days) }
    Column(Modifier.fillMaxSize()) {
        TopBar("Earlier", onBack = onBack)
        if (!chatOpen) { ChatClosed({ graph.chat }, openCards, openSettings); return@Column }
        if (search.failed) Trouble("Could not search for \"${search.asked}\".") { graph.earlier.search.more() }
        else if (list.failed && !search.on) Trouble("Could not load earlier conversations.") { graph.earlier.list.again() }
        val names = (if (search.on) hits.map { it.at } else rows.map { it.at }).map { blockOf(dayOf(it), today) }
        LazyColumn(
            Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal)), place.list,
            PaddingValues(Dimens.edge), horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            item(key = "search") { SearchField(graph, today, { if (search.on && it.isBlank()) anew { type(it) } else graph.earlier.search.type(it) }, { anew { find() } }) { anew { clear() } } }
            if (search.on) {
                inBlocks(hits, names, { it.id }) { hit -> HitRow(hit, hit.inCurrent(start), hit.id == search.opened?.id) { open(hit) } }
                if (hits.isNotEmpty() && search.before != null || search.before != null && !search.loading) item(key = "older") {
                    TextButton(if (search.loading) "Searching…" else "Show older", enabled = !search.loading && !search.failed) { graph.earlier.search.more() }
                }
                return@LazyColumn
            }
            item(key = "days") {
                Column(Modifier.widthIn(max = LocalLine.current).fillMaxWidth().padding(bottom = 16.dp), Arrangement.spacedBy(8.dp)) {
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                        for ((name, of) in named) Filter(name, earlier.days == of) { show(of) }
                        Filter("Choose dates", choosing) { choosing = !choosing }
                        if (earlier.days != null) TextButton("Show all") { show(null) }
                    }
                    if (choosing) Calendar(graph, today) { show(it) }
                    earlier.days?.takeIf { it !in named.values }?.let { Text(wordsOf(it, today), style = NousType.rowValue, color = t.text) }
                }
            }
            inBlocks(rows, names, { it.session }) { one -> ConversationRow(one, one.session == shown) { open(one.session) } }
            item(key = "end") {
                Column(Modifier.widthIn(max = LocalLine.current).fillMaxWidth(), horizontalAlignment = Alignment.CenterHorizontally) {
                    if (list.more) TextButton("Show more", enabled = !list.loading) { graph.earlier.list.loadMore() }
                    else if (rows.isEmpty() && !list.failed) Text(
                        if (list.loading) "Loading conversations." else if (earlier.days != null) "No conversations on these days." else "No earlier conversations yet.",
                        Modifier.fillMaxWidth().semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = t.muted,
                    )
                }
            }
        }
    }
}

/** The current conversation can have changed since the message was found. */
private fun Hit.inCurrent(start: Long?) = current && (start == null || id >= start)

/** The words to search for, and what came of it. The one button searches for them, and afterwards, until there are others, takes them away. */
@Composable
private fun SearchField(graph: AppGraph, today: LocalDate, type: (String) -> Unit, find: () -> Unit, clear: () -> Unit) {
    val t = LocalNousTheme.current; val keyboard = LocalSoftwareKeyboardController.current
    val search = graph.earlier.search   // asked for here: handed over, it is the same one each time, and a change would not be seen
    val go = { keyboard?.hide(); find() }   // it makes room for what is found; the focus stays, or a keyboard of the tablet would go on at Back
    Column(Modifier.widthIn(max = LocalLine.current).fillMaxWidth().padding(bottom = 16.dp), Arrangement.spacedBy(8.dp)) {
        Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
            NousField(
                search.words, type, Modifier.weight(1f).semantics { if (search.words.isEmpty()) contentDescription = "Search messages" }, placeholder = "Search messages",
                keyboard = KeyboardOptions(imeAction = ImeAction.Search), actions = KeyboardActions(onSearch = { go() }),
            )
            if (search.same) NousButton(clear) { Text("Clear") }
            else NousButton(go, enabled = search.words.isNotBlank(), kind = ButtonKind.Primary) { Text("Search") }
        }
        val what = "for \"${search.asked}\""   // the field may hold other words by now
        val words = when {
            search.tooLong -> "Use up to 120 characters."
            !search.on || search.failed -> ""
            search.loading -> "Searching…"
            search.hits.isNotEmpty() -> (if (search.hits.size == 1) "1 message" else "${search.hits.size} messages") + if (search.before != null) " found so far $what." else " found $what."
            search.before != null -> search.back?.let { dayOf(it) }?.let { "Nothing found $what back to ${dateWords(it, today)}." }.orEmpty()
            else -> "No messages found $what."
        }
        if (words.isNotEmpty()) Text(words, Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.muted)
    }
}

/** A message with the words, and what stands around them. */
@Composable
private fun HitRow(hit: Hit, current: Boolean, shown: Boolean, open: () -> Unit) {
    val t = LocalNousTheme.current
    Column(
        Modifier.fillMaxWidth().then(if (shown) Modifier.background(t.mine) else Modifier).clickable(onClickLabel = "read", role = Role.Button, onClick = open)
            .semantics { if (shown) selected = true }.padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            val time = ActivityRules.parseIsoMs(hit.at)?.let { Words.clock(it, LocalZone.current) }
            for (word in listOfNotNull(time, if (hit.mine) "You" else "Nous", "Current conversation".takeIf { current })) Text(word, style = NousType.small, color = t.muted)
        }
        Text(
            buildAnnotatedString {
                append(when (hit.field) { "name" -> "File: "; "caption" -> "Caption: "; "title" -> "Title: "; else -> "" })
                append(hit.left)
                withStyle(NousType.strong.copy(textDecoration = TextDecoration.Underline)) { append(hit.match) }
                append(hit.right)
            },
            style = NousType.body, color = t.text,
        )
    }
}

/** One of several choices. */
@Composable
internal fun Filter(name: String, chosen: Boolean, choose: () -> Unit) =
    NousButton(choose, Modifier.semantics { selected = chosen }, kind = if (chosen) ButtonKind.Chosen else ButtonKind.Default, contentPadding = PaddingValues(horizontal = 14.dp, vertical = 10.dp)) { Text(name) }

@Composable
private fun ConversationRow(one: Conversation, shown: Boolean, open: () -> Unit) {
    val t = LocalNousTheme.current
    Column(
        Modifier.fillMaxWidth().then(if (shown) Modifier.background(t.mine) else Modifier).clickable(onClickLabel = "read", role = Role.Button, onClick = open)
            .semantics { if (shown) selected = true }.padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(one.title, style = NousType.body, color = t.text, maxLines = 2, overflow = TextOverflow.Ellipsis)
        FlowRow(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            val time = ActivityRules.parseIsoMs(one.at)?.let { Words.clock(it, LocalZone.current) }
            for (word in listOfNotNull(time, if (one.messages == 1) "1 message" else "${one.messages} messages", "Telegram".takeIf { one.telegram })) Text(word, style = NousType.small, color = t.muted)
        }
    }
}

private fun wordsOf(days: Days, today: LocalDate) = if (days.from == days.to) dayWords(days.from, today) else "${dayWords(days.from, today)} to ${dayWords(days.to, today)}"

private val MONTH = DateTimeFormatter.ofPattern("MMMM yyyy", Locale.US)

/** A month in which the days with conversations can be pressed: one day, or the first and the last. */
@Composable
private fun Calendar(graph: AppGraph, today: LocalDate, show: (Days) -> Unit) {
    val t = LocalNousTheme.current; val zone = LocalZone.current
    val before = graph.earlier.days
    var month by rememberSaveable { mutableStateOf(YearMonth.from(before?.from ?: today)) }
    var from by rememberSaveable { mutableStateOf(before?.from) }
    var to by rememberSaveable { mutableStateOf(before?.to) }
    var ending by rememberSaveable { mutableStateOf(false) }   // the next day pressed is the other end
    LaunchedEffect(graph, month, zone) { graph.earlier.count(month, zone) }
    val chosen = from?.let { a -> to?.let { b -> Days(minOf(a, b), maxOf(a, b)) } }
    fun press(day: LocalDate) { if (!ending) from = day; to = day; ending = !ending }
    NousCard(gap = 8.dp) {
        FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {   // large letters take two lines
            Text(month.format(MONTH), Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.group, color = t.text)
            Row {
                TextButton("Previous", spoken = "Previous month") { month = month.minusMonths(1) }
                TextButton("Next", enabled = month < YearMonth.from(today), spoken = "Next month") { month = month.plusMonths(1) }
            }
        }
        if (graph.earlier.countsFailed) {
            Text("Could not load the calendar.", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.crit)
            TextButton("Try again") { graph.earlier.count(month, zone) }
            return@NousCard
        }
        Column {
            Row { for (name in listOf("Su", "Mo", "Tu", "We", "Th", "Fr", "Sa")) Text(name, Modifier.weight(1f).clearAndSetSemantics { }, style = NousType.small, color = t.muted, textAlign = TextAlign.Center) }
            val blank = month.atDay(1).dayOfWeek.value % 7   // the week begins on Sunday
            for (week in (List(blank) { null } + (1..month.lengthOfMonth()).map(month::atDay)).chunked(7)) Row {
                for (day in week) if (day == null) Spacer(Modifier.weight(1f)) else {
                    val count = graph.earlier.counts?.get(day) ?: 0
                    DayCell(day, today, count, chosen != null && day in chosen.from..chosen.to, Modifier.weight(1f)) { press(day) }
                }
                if (week.size < 7) Spacer(Modifier.weight(7f - week.size))
            }
        }
        Text(chosen?.let { wordsOf(it, today) } ?: "Press a day, or the first and the last one.", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.muted)
        if (chosen != null) NousButton({ show(chosen) }, kind = ButtonKind.Primary) { Text("Show conversations") }
    }
}

/** A day without conversations is only there to be seen. */
@Composable
private fun DayCell(day: LocalDate, today: LocalDate, count: Int, chosen: Boolean, modifier: Modifier, press: () -> Unit) {
    val t = LocalNousTheme.current; val some = count > 0
    Box(
        modifier.heightIn(min = Dimens.touch).clip(RoundedCornerShape(Dimens.tile)).then(if (chosen) Modifier.background(t.mine) else Modifier).then(if (chosen && some) Modifier.border(1.dp, t.accent, RoundedCornerShape(Dimens.tile)) else Modifier)
            .then(if (some) Modifier.clickable(role = Role.Button, onClick = press) else Modifier)
            .clearAndSetSemantics { if (some) { contentDescription = "${dayWords(day, today)}, $count ${if (count == 1) "conversation" else "conversations"}"; selected = chosen } },
        contentAlignment = Alignment.Center,
    ) {
        Text(
            "${day.dayOfMonth}", style = if (some) NousType.rowValue else NousType.row, color = if (some) t.text else t.muted,
            textDecoration = if (some) TextDecoration.Underline else null,
        )
    }
}

/** Beside a list. Without [words] the list says what is wrong. */
@Composable
internal fun NothingChosen(words: String?) = Box(Modifier.fillMaxSize(), Alignment.Center) {
    if (words != null) Text(words, Modifier.padding(Dimens.edge), style = NousType.body, color = LocalNousTheme.current.muted)
}

/** One conversation before the current one, from its first message on. For reading: no field, no Stop, and a card only names itself. */
@Composable
internal fun ConversationScreen(graph: AppGraph, session: String?, place: EarlierPlace, onBack: () -> Unit, openCards: () -> Unit, openCard: (String) -> Unit) {
    val t = LocalNousTheme.current
    val openSettings = LocalOpenSettings.current
    val beside = LocalHead.current == Head.BESIDE   // the list
    val chatOpen = rememberShown(graph) { graph.chat.state.open }
    if (beside && (!chatOpen || session == null)) {   // the list says why there is no chat
        val search = graph.earlier.search
        NothingChosen((if (search.on) "Choose a message to read.".takeIf { search.hits.isNotEmpty() } else "Choose a conversation to read.").takeIf { chatOpen })
        return
    }
    if (session == null) return
    val start = rememberShown(graph) { graph.chat.start }
    val answering = rememberShown(graph, session) { graph.chat.previous.any { it.session == session } }   // its end is read once it is there
    LifecycleResumeEffect(graph, session, answering, chatOpen) {
        if (chatOpen) graph.earlier.open(session)
        onPauseOrDispose { graph.earlier.reader.stop() }
    }
    AskForVoice(graph)
    LifecycleStartEffect(graph, session) { onStopOrDispose { graph.sounds.hush() } }
    val earlier = graph.earlier; val reader = earlier.reader
    val here = earlier.session == session
    val rows = remember(reader.rows, reader.more, here, LocalZone.current) { if (here) pastRows(reader.rows, reader.more) else emptyList() }
    val at = remember(session) { place.reader(session) }
    // To the answer whose alert was tapped or the message that was found, as many pages down as it takes.
    val hit = earlier.search.opened?.takeIf { it.session == session }
    val sought = graph.past?.takeIf { here && it.first == session }?.second
    val found = if (sought == null) -1 else rows.indexOfFirst { it.message?.id == sought }
    LaunchedEffect(at, sought, found, rows.size, reader.loading, reader.failed) {
        if (sought == null || reader.loading || reader.failed) return@LaunchedEffect
        if (found < 0 && reader.more && reader.rows.last().id < sought) { graph.earlier.reader.loadMore(); return@LaunchedEffect }
        if (found >= 0) at.list.requestScrollToItem(found)
        place.found = sought.takeIf { found >= 0 && it == hit?.id }
        graph.past = null
    }
    LaunchedEffect(at, place.found) {
        if (place.found == null) return@LaunchedEffect
        snapshotFlow { at.list.isScrollInProgress }.first { it }
        place.found = null
    }
    // The next page comes with the reader's own scrolling, near the end of what is there. A lost one waits for "Try again".
    LaunchedEffect(at) {
        snapshotFlow { at.list.run { isScrollInProgress && layoutInfo.run { (visibleItemsInfo.lastOrNull()?.index ?: 0) >= totalItemsCount - 10 } } }.collect { near ->
            if (near && graph.earlier.session == session && !graph.earlier.reader.failed) graph.earlier.reader.loadMore()
        }
    }
    val lost = here && reader.failed; val lostMore = lost && !reader.anew && sought == null
    Column(Modifier.fillMaxSize()) {
        TopBar(if (hit?.inCurrent(start) == true) "Current conversation" else earlier.list.rows.firstOrNull { chatOpen && it.session == session }?.title ?: "Earlier conversation", onBack = onBack.takeUnless { beside })
        if (!chatOpen) { ChatClosed({ graph.chat }, openCards, openSettings); return@Column }
        if (lost && !lostMore) Trouble("Could not load this conversation.") { graph.earlier.reader.again() }
        // Not from its beginning meanwhile: the reader would see that, and then something else.
        if (sought != null) {
            if (!reader.failed) Box(Modifier.fillMaxSize(), Alignment.Center) {
                Text("Loading messages.", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = t.muted)
            }
            return@Column
        }
        if (hit != null && rows.isNotEmpty() && rows.none { it.message?.id == hit.id }) Text(
            "This message is no longer available.",
            Modifier.padding(horizontal = Dimens.edge, vertical = 12.dp).semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.muted,
        )
        LazyColumn(
            Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal)), at.list,
            PaddingValues(Dimens.edge), verticalArrangement = Arrangement.spacedBy(messageGap), horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            items(rows, key = { it.key }) { ChatRowView(if (hit != null && it.message?.id == hit.id && place.found == hit.id) it.copy(found = true) else it, graph, { graph.chat }, at, {}, openCard) }
            // Another key once there are rows: the list holds on to a key, and would open at its end.
            item(key = if (rows.isEmpty()) "none" else "end") {
                if (rows.isEmpty() && !reader.failed) Text(
                    if (!here || reader.loading) "Loading messages." else "This conversation is no longer kept.",
                    Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.body, color = t.muted,
                )
                else if (lostMore) FlowRow(horizontalArrangement = Arrangement.Center, itemVerticalAlignment = Alignment.CenterVertically) {   // here and as high as the button, so that it moves nothing
                    Text("Could not load more messages.", Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = t.crit)
                    TextButton("Try again") { graph.earlier.reader.again() }
                }
                else if (reader.more) TextButton("Show more messages", enabled = !reader.loading) { graph.earlier.reader.loadMore() }
            }
        }
    }
}

/** A card or an app in an earlier conversation. It is not drawn here: what it asks is answered where the cards are. */
@Composable
internal fun PastCard(part: ChatPart.Surface, open: (String) -> Unit) {
    val title = part.title.ifBlank { "Card" }
    if (part.state == "closed") QuietCard(title, part.message ?: "This is no longer available.")
    else QuietCard(title, "Open in Cards", Modifier.clip(RoundedCornerShape(Dimens.card)).clickable(onClickLabel = "open it", role = Role.Button) { open(part.surfaceId) }, leads = true)
}
