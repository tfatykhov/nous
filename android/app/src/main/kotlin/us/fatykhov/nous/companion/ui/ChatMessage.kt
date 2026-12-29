package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.wrapContentWidth
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.selection.DisableSelection
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.key
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleStartEffect
import us.fatykhov.nous.companion.core.About
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatEntry
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Steps
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Details
import us.fatykhov.nous.companion.data.Sounds
import us.fatykhov.nous.companion.data.UrlOpener
import us.fatykhov.nous.companion.ui.catalog.*
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Locale

/** What one row of the list shows. Equal rows look the same, so only a row in which something changed is drawn again. */
@Immutable
internal data class ChatRow(
    val key: Any,
    val at: Long?,
    val message: ChatMessage? = null,
    /** In place of a message: tapped here, and not among the messages yet. */
    val entry: ChatEntry? = null,
    /** What Nous is doing, or how the reply ended; under a question or a New chat, what it waits for. */
    val status: String? = null,
    /** Nous is at it, and [status] says so: the time since the question goes on. */
    val working: Boolean = false,
    /** What the reply has done. While Nous is at it, this stands in place of [status]. */
    val steps: Steps? = null,
    /** The newest reply, and it has ended: the still sign stands at its end until the owner writes again. */
    val sign: Boolean = false,
    /** The reply to this question broke off without a word. */
    val again: Boolean = false,
    /** The cards of this message that live on in a newer one. */
    val moved: Set<String> = emptySet(),
    val dayAbove: String? = null,
    /** The day that begins with the next row. It hangs here, and above only on the very first row, so an older page changes no row that is there already. */
    val dayBelow: String? = null,
    /** From an earlier conversation: for reading only. */
    val past: Boolean = false,
    /** The message that a search led to, until the reader scrolls. */
    val found: Boolean = false,
)

/** The messages, then what was tapped here and is not among them yet. */
internal fun chatRows(chat: Chat): List<ChatRow> {
    val messages = chat.shown
    val replies = messages.associateBy { it.replyTo }
    val newest = buildMap { for (m in messages) for (p in m.parts) if (p is ChatPart.Surface) put(p.surfaceId, m.id) }
    val shown = messages.filterNot(chat::waitsItsTurn)
    val last = shown.lastOrNull { it.role != "new" && it.role != "result" }.takeIf { chat.entries.all { it.text == null } }
    val rows = shown.map { m ->
        val reply = replies[m.id]
        // Without a chat there is no news of a reply that still runs, so its times would go on for nothing.
        val steps = m.steps.takeIf { !m.running || chat.state.open }
        val status = when (m.role) {
            "user" -> "Waits its turn".takeIf { reply != null && chat.waitsItsTurn(reply) }
            "new" -> "Nous is still finishing its last answer.".takeIf { messages.takeWhile { it.id < m.id }.takeLastWhile { it.role != "new" }.any { it.running } }
            else -> if (m.running && steps != null) null else statusOf(m, chat.state.open)
        }
        ChatRow(
            m.id, ActivityRules.parseIsoMs(m.at), m, status = status,
            working = m.running && status != null && chat.state.open,
            steps = steps,
            sign = m === last && m.role != "user" && !m.running,
            again = m.role == "user" && reply != null && (reply.status == "failed" || reply.status == "interrupted") && reply.parts.isEmpty() && m.parts.none { it is ChatPart.File } &&   // only words can be sent again
                !m.pressed,   // sent again it would be the owner's own message, with all its rights
            moved = m.parts.mapNotNull { (it as? ChatPart.Surface)?.surfaceId }.filter { newest[it] != m.id }.toSet(),
        )
    } + chat.entries.map { ChatRow(it.clientId, it.at, entry = it) }
    return withDays(rows, chat.hasOlder)
}

/** The messages of an earlier conversation, as they were when they were read. [more] follow them. */
internal fun pastRows(messages: List<ChatMessage>, more: Boolean): List<ChatRow> = withDays(messages.map { m ->
    val working = m.running && m.steps == null
    ChatRow(m.id, ActivityRules.parseIsoMs(m.at), m, status = statusOf(m, open = true).takeIf { !m.running || working }, working = working, steps = m.steps, sign = !more && m === messages.last() && m.role != "user" && !m.running, past = true)
}, hasOlder = false)

private fun withDays(rows: List<ChatRow>, hasOlder: Boolean): List<ChatRow> {
    val zone = ZoneId.systemDefault()   // asked each time: a phone travels
    val days = rows.map { row -> row.at?.let { Instant.ofEpochMilli(it).atZone(zone).toLocalDate() } }
    val thisYear = LocalDate.now(zone).year
    fun LocalDate.words() = format(if (year == thisYear) DAY else DAY_AND_YEAR)
    return rows.mapIndexed { i, row ->
        val next = days.getOrNull(i + 1)
        row.copy(
            dayAbove = if (i == 0 && !hasOlder) days[i]?.words() else null,
            dayBelow = if (days[i] != null && next != days[i]) next?.words() else null,
        )
    }
}

/** "Today", "Yesterday" or the date. */
internal fun dayWords(day: LocalDate, today: LocalDate): String = when (day) {
    today -> "Today"
    today.minusDays(1) -> "Yesterday"
    else -> dateWords(day, today)
}

internal fun dateWords(day: LocalDate, today: LocalDate): String = day.format(if (day.year == today.year) DAY else DAY_AND_YEAR)

private val DAY = DateTimeFormatter.ofPattern("d MMMM", Locale.US)
private val DAY_AND_YEAR = DateTimeFormatter.ofPattern("d MMMM yyyy", Locale.US)

/** The chat is read, or will be as soon as there is a connection. Otherwise it is off, or the phone may not see it. */
internal val ChatState.open get() = this == ChatState.LIVE || this == ChatState.LOADING || this == ChatState.NOT_CONNECTED

/** The words below a reply's text so far. */
internal fun statusOf(reply: ChatMessage, open: Boolean): String? = when (reply.status) {
    "running" -> when {
        !open -> "Nous finishes this reply. You see it when chat is on again."
        reply.activity == "waiting" || reply.activity == "thinking" -> "Nous is thinking"
        reply.activity == "writing" -> "Nous is writing"
        else -> "Nous is working on it"
    }
    "stopped" -> "Stopped"
    "failed" -> "Nous could not finish this reply"
    "interrupted" -> "This reply was cut off"
    else -> null
}

/** Between two messages, and around a day. */
internal val messageGap: Dp @Composable get() = if (LocalHead.current == Head.BAR) Dimens.edge else 24.dp

@Composable
internal fun ChatRowView(row: ChatRow, graph: AppGraph, chat: () -> Chat, place: ChatPlace, toNewest: (String) -> Unit, openCard: (String) -> Unit) {
    Column(Modifier.widthIn(max = Dimens.line).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(messageGap)) {
        row.dayAbove?.let { Day(it) }
        if (row.entry != null) EntryRow(graph, chat, row.entry)
        if (row.message != null) Column(if (row.found) Modifier.marked(LocalNousTheme.current) else Modifier, Arrangement.spacedBy(messageGap)) {   // the column is there without the mark too: what stands in it does not begin anew when that goes
            when (row.message.role) {
                "user" -> Question(row, row.message, graph, chat)
                "new" -> NewChatLine(row.at) { row.status?.let { Quiet(it, align = TextAlign.Center) } }
                else -> Reply(row, row.message, graph, chat, place, toNewest, openCard)
            }
        }
        row.dayBelow?.let { Day(it) }
    }
}

/** A line around the message, outside its place, so that nothing moves when it goes. */
private fun Modifier.marked(t: NousTheme) = drawBehind {
    val out = 8.dp.toPx()
    drawRoundRect(t.accent, Offset(-out, -out), Size(size.width + 2 * out, size.height + 2 * out), CornerRadius(Dimens.tile.toPx()), Stroke(2.dp.toPx()))
}

@Composable
private fun Day(day: String) = Quiet(day, Modifier.fillMaxWidth().semantics { heading() }, TextAlign.Center)

@Composable
internal fun Quiet(text: String, modifier: Modifier = Modifier, align: TextAlign? = null) =
    Text(text, modifier, style = NousType.small, color = LocalNousTheme.current.muted, textAlign = align)

/** The owner's own words: at the right, exactly as typed. [below] is what is said about them. */
@Composable
internal fun YourWords(text: String, modifier: Modifier = Modifier, below: @Composable () -> Unit = {}) {
    val t = LocalNousTheme.current
    Box(Modifier.fillMaxWidth(), contentAlignment = Alignment.CenterEnd) {
        Column(
            Modifier.fillMaxWidth(0.84f).wrapContentWidth(Alignment.End).then(modifier).semantics(mergeDescendants = true) {},
            horizontalAlignment = Alignment.End, verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            if (text.isNotEmpty()) Text(
                text, style = NousType.body, color = t.text,
                modifier = Modifier.background(t.mine, RoundedCornerShape(Dimens.card)).padding(horizontal = 16.dp, vertical = 10.dp).semantics { contentDescription = "You: $text" },
            )
            below()
        }
    }
}

/** Where a new conversation begins. The old one stays above it. */
@Composable
internal fun NewChatLine(atMs: Long?, modifier: Modifier = Modifier, below: @Composable () -> Unit = {}) {
    Column(
        modifier.fillMaxWidth().semantics(mergeDescendants = true) {},
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(6.dp),
    ) {
        Quiet("New chat" + (atMs?.let { ", ${Words.clock(it)}" } ?: ""), align = TextAlign.Center)
        below()
    }
}

/** What the owner sent: the words, then the files, as on the web. [below] is what is said about it. */
@Composable
internal fun YourMessage(words: String, files: List<ChatPart.File>, graph: AppGraph, modifier: Modifier = Modifier, about: ChatPart.About? = null, below: (@Composable () -> Unit)? = null, page: ChatPart.Page? = null) {
    Column(Modifier.fillMaxWidth(), horizontalAlignment = Alignment.End) {
        if (about != null) AboutLine(about)
        if (page != null) PageLine(page, graph)
        if (files.isEmpty()) YourWords(words, modifier, below ?: {})
        else Column(verticalArrangement = Arrangement.spacedBy(12.dp), horizontalAlignment = Alignment.End) {
            if (words.isNotEmpty()) YourWords(words)
            files.forEachIndexed { i, one -> Box(Modifier.fillMaxWidth(0.84f)) { ReplyFile(one.file, graph, mine = true, below = files.rowAt(i - 1)) } }
        }
    }
    if (files.isNotEmpty() && below != null) YourWords("", modifier, below)
}

@Composable
private fun Question(row: ChatRow, message: ChatMessage, graph: AppGraph, chat: () -> Chat) {
    val words = message.parts.filterIsInstance<ChatPart.Text>().joinToString("\n\n") { it.text }
    val files = message.parts.filterIsInstance<ChatPart.File>()
    val about = message.parts.firstNotNullOfOrNull { it as? ChatPart.About }
    val odd = message.parts.any { it !is ChatPart.Text && it !is ChatPart.File && it !is ChatPart.About }
    val said = @Composable {
        if (odd) Quiet(NEWER_APP)
        row.status?.let { Quiet(it) }
        // Its words end where the bubble ends, the button's own room lies beside it.
        if (row.again) NousButton(
            { chat().sendAgain(words, about?.let { About(it.update, it.text.removePrefix("About: ")) }) }, Modifier.offset(x = 12.dp), enabled = rememberShown(chat) { chat().state == ChatState.LIVE },
            kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp),
        ) { Text("Send again") }
    }
    YourMessage(words, files, graph, about = about, page = message.page, below = said.takeIf { odd || row.status != null || row.again })
}

internal const val NEWER_APP = "This needs a newer app."

/** Nous's reply. A text and what is said about it are one stop for the screen reader, a card has stops of its own. */
@Composable
private fun Reply(row: ChatRow, message: ChatMessage, graph: AppGraph, chat: () -> Chat, place: ChatPlace, toNewest: (String) -> Unit, openCard: (String) -> Unit) {
    val parts = message.parts.withIndex().filterNot { (_, part) -> part is ChatPart.Text && part.text.isBlank() }
    val firstText = parts.firstOrNull { it.value is ChatPart.Text }
    val ended = row.status.takeUnless { row.working }
    val sign = remember { SignPlace() }
    val alone = sign.takeIf { row.sign && row.steps == null }   // with steps, the sign stands beside those
    val words = remember(message, graph) { if (message.running) null else message.copied().ifEmpty { null }?.let { ReplyWords(message.id, it, message.spoken(), graph.sounds) } }
    val copy = words.takeIf { row.steps == null }   // and so does "Copy"
    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        for (one in parts) key(one.index) {
            when (val part = one.value) {
                is ChatPart.Text -> ReplyText(part, graph, speaker = one == firstText, status = ended.takeIf { one == parts.last() }, alone, copy, growing = message.running && one == parts.last())
                is ChatPart.Surface -> if (row.past) PastCard(part, openCard) else CardPlace(graph, part, message.id, part.surfaceId in row.moved, place, toNewest, openCard)
                is ChatPart.Chart -> ReplyChart(part.chart)
                is ChatPart.File -> ReplyFile(part.file, graph, below = message.parts.rowAt(one.index - 1))
                is ChatPart.Card -> if (row.past && part.card.open(System.currentTimeMillis())) QuietCard(part.card.title, "Not answered") else ReplyCard(part.card, message.id, place, chat)
                is ChatPart.WebMedia -> ReplyWebMedia(part, "${message.id}/${one.index}", graph)
                is ChatPart.Result -> ResultLine(part)
                is ChatPart.About, is ChatPart.Unknown -> Quiet(NEWER_APP)
            }
        }
        if (ended != null && parts.lastOrNull()?.value !is ChatPart.Text) End(ended, alone, copy)
        // One place from the first word to the last step, so that the sign stays the same one.
        val open = rememberShown(graph, message.id) { graph.details?.reply == message.id }
        val details = { graph.details = if (open) null else Details(message.id, row.past) }
        if (row.working || message.running && row.steps != null) Working(
            row.status.orEmpty(), row.at, row.steps, writing = message.activity == "writing", sign,
            LocalLive.current?.takeIf { it.view.now.reply == message.id }, graph, open, details,
        ) else if (row.steps != null) StepsDone(row.steps, sign, words, open, details) { graph.details = Details(message.id, row.past, row.steps.firstFailed) }
        else if (ended == null && (alone != null || copy != null)) End(null, alone, copy)
        if (!row.past && message.next.isNotEmpty() && rememberShown(chat, message.id) { chat().offers(message.id) { it in graph.store.answeredInChat } }) NextSteps(message, chat, place)
        // The voice of the device waits for the whole reply, the one from Nous for its first sentence.
        if (message.running && (graph.sounds.reading == message.id || message.voiceReady && graph.sounds.chosen?.usable == true))
            ReadAloud(graph.sounds, message.id, Modifier.align(Alignment.End).offset(x = 12.dp)) { graph.sounds.read(message.id, emptyList(), running = true) }
        graph.sounds.unread?.takeIf { it.first == message.id }?.let { Quiet(it.second, Modifier.semantics { liveRegion = LiveRegionMode.Polite }) }
    }
}

/** What the owner could say next. A press is their next message. */
@Composable
private fun NextSteps(message: ChatMessage, chat: () -> Chat, place: ChatPlace) {
    val since = remember { SystemClock.uptimeMillis() }
    val press = rememberShown(chat, message.id) { chat().step?.takeIf { it.message == message.id } }
    val live = rememberShown(chat) { chat().state == ChatState.LIVE }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        if (press?.over != true) FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            for (words in message.next) NousButton({
                // They come up where the finger may already be on its way to something else.
                if (SystemClock.uptimeMillis() - since >= 500) chat().takeStep(message.id, words) { place.write = true }
            }, enabled = live && press?.sending != true) { Text(words) }
        }
        (if (press?.sending == true) "Sending" else press?.note)?.let { Quiet(it, Modifier.semantics { liveRegion = LiveRegionMode.Polite }) }
    }
}

/** What the question is about: opens it. */
@Composable
private fun AboutLine(about: ChatPart.About) {
    val open = LocalOpenUpdate.current
    LineAbove(about.text, "open the update") { open(about.update) }
}

/** The page that wrote the message: opens it while it is still there. */
@Composable
private fun PageLine(page: ChatPart.Page, graph: AppGraph) {
    val there = rememberShown(graph, page) { graph.store.surfaces[page.surface] != null }
    LineAbove("From the page “${page.title}”", "open the page", if (there) ({ graph.page = page.surface }) else null)
}

@Composable
private fun LineAbove(text: String, does: String, open: (() -> Unit)?) = Box(
    Modifier.fillMaxWidth(0.84f).wrapContentWidth(Alignment.End).clip(RoundedCornerShape(Dimens.tile)).then(if (open == null) Modifier else Modifier.clickable(onClickLabel = does, role = Role.Button, onClick = open))
        .heightIn(min = Dimens.touch).padding(horizontal = 8.dp),
    contentAlignment = Alignment.CenterEnd,
) { Text(text, style = NousType.small, color = LocalNousTheme.current.muted, maxLines = 2, overflow = TextOverflow.Ellipsis, textAlign = TextAlign.End) }

/** A task of the owner has ended: one line that opens its result. */
@Composable
private fun ResultLine(result: ChatPart.Result) {
    val t = LocalNousTheme.current; val open = LocalOpenUpdate.current
    Column {
        Hairline()
        Row(
            Modifier.fillMaxWidth().clickable(onClickLabel = "open the result", role = Role.Button) { open(result.update) }.heightIn(min = Dimens.touch).padding(vertical = 6.dp),
            Arrangement.spacedBy(12.dp), Alignment.CenterVertically,
        ) {
            Text(result.text, Modifier.weight(1f), style = NousType.rowValue, color = t.text)
            Text("Open", Modifier.padding(horizontal = 12.dp).clearAndSetSemantics { }, style = NousType.label, color = t.accent)
        }
        Hairline()
    }
}

/** How a reply ended, after the still [sign] when it has one, and the buttons for [copy]. Then it is as high as the line of the steps, so that the sign has one place. */
@Composable
private fun End(words: String?, sign: SignPlace?, copy: ReplyWords?) {
    if (sign == null && copy == null) words?.let { Quiet(it) }
    else FlowRow(Modifier.fillMaxWidth(), Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
        Row(Modifier.heightIn(min = Dimens.touch), Arrangement.spacedBy(8.dp), Alignment.CenterVertically) {
            if (sign != null) StillSign(sign)
            if (words != null) Quiet(words)
        }
        if (copy != null) ReplyButtons(copy, Modifier.offset(x = 12.dp))   // the last word ends where the line ends
    }
}

/** Which voice reads is asked each time the screen comes to the front, so that a press need not wait for it. */
@Composable
internal fun AskForVoice(graph: AppGraph) {
    val live = rememberShown(graph) { graph.chat.state == ChatState.LIVE }
    LifecycleStartEffect(graph, live) { if (live) graph.sounds.look(); onStopOrDispose { } }
}

/** An ended reply as it is [copied], and as it is read aloud when there is something to read. */
internal class ReplyWords(val reply: Long, val copied: String, val spoken: List<String>, val sounds: Sounds)

/** "Read aloud" goes below "Copy" where the line is too narrow for both. */
@Composable
internal fun ReplyButtons(words: ReplyWords, modifier: Modifier = Modifier, more: @Composable () -> Unit = {}) = FlowRow(modifier, horizontalArrangement = Arrangement.End) {
    Copy("Copy this reply", whole = true) { words.copied }
    if (words.spoken.isNotEmpty()) ReadAloud(words.sounds, words.reply) { words.sounds.read(words.reply, words.spoken) }
    more()
}

@Composable
private fun ReadAloud(sounds: Sounds, reply: Long, modifier: Modifier = Modifier, read: () -> Unit) {
    val reads = sounds.reading == reply
    NousButton({ if (reads) sounds.hush() else read() }, modifier, kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) {
        Text(if (reads) "Stop" else "Read aloud", Modifier.semantics { contentDescription = if (reads) "Stop reading" else "Read aloud" })
    }
}

@Composable
internal fun ReplyText(part: ChatPart.Text, graph: AppGraph, speaker: Boolean, status: String?, sign: SignPlace?, copy: ReplyWords?, growing: Boolean) {
    SelectionContainer {
        Box(Modifier.fillMaxWidth().semantics(mergeDescendants = true) {}) {
            if (speaker) Box(Modifier.size(1.dp).semantics { contentDescription = "Nous:" })
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                MarkdownBlocks(part.blocks, LocalNousTheme.current.text, NousType.body, reply = true, growing = growing) { UrlOpener.open(graph.appContext, it) }
                if (status != null) DisableSelection { End(status, sign, copy) }
            }
        }
    }
}

/**
 * A card in its reply. If it gets lower while the reader has scrolled up, because it is answered, closed, gone, lives on in a
 * newer reply or stands open beside the chat, its place stays as high as it was until the row has left the screen: nothing below jumps under the finger.
 * shortcut: an app that grows in the top row moves the text below it, measure it before drawing if that is ever a nuisance
 */
@Composable
private fun CardPlace(graph: AppGraph, part: ChatPart.Surface, messageId: Long, moved: Boolean, place: ChatPlace, toNewest: (String) -> Unit, open: (String) -> Unit) {
    val here = rememberShown(graph, part.surfaceId) { part.surfaceId in graph.store.surfaces }
    val answered = rememberShown(graph, part.surfaceId) { part.surfaceId in graph.store.answeredInChat }
    val closed = rememberShown(graph, part) { part.state == "closed" && part.surfaceId !in graph.sending }
    val height = remember { intArrayOf(0) }
    // By all that [ChatCard] chooses by. Not with every change of height: a section that the reader folds has to get lower.
    // Compose ends the app at a minimum of more than 262,142 pixels, and a card can be taller.
    val least = remember(moved, here, answered, closed) { if (place.following) 0 else minOf(height[0], 200_000) }
    val beside = LocalShownBeside.current == part.surfaceId
    val held = remember(beside) { if (!beside || place.following) 0 else minOf(height[0], 200_000) }   // no longer than that: then a section can be folded again
    val view = remember { BringIntoViewRequester() }; val cards = LocalCardList.current
    val wanted = !moved && place.goTo == part.surfaceId   // a long text can stand above it in the same reply
    LaunchedEffect(wanted) {
        if (wanted) try { cards.scrollTo(view); place.following = !place.list.canScrollForward } finally { place.goTo = null }
    }
    Box(Modifier.bringIntoViewRequester(view).heightIn(min = with(LocalDensity.current) { maxOf(least, held).toDp() }).onSizeChanged { height[0] = it.height }, propagateMinConstraints = true) {
        ChatCard(graph, part, messageId, moved, { toNewest(part.surfaceId) }, open)
    }
}
