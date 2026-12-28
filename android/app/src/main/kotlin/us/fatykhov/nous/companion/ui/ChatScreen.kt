package us.fatykhov.nous.companion.ui

import android.os.SystemClock
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.runtime.withFrameNanos
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.keepScreenOn
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.input.nestedscroll.NestedScrollConnection
import androidx.compose.ui.input.nestedscroll.NestedScrollSource
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.layout.layoutBounds
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.LifecycleStartEffect
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.flow.filter
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.launch
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatEntry
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Inline
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.PairingActions
import us.fatykhov.nous.companion.push.ReplyAlerts
import java.time.ZoneId
import kotlin.math.roundToInt

/** Where the reader is in the conversation. Kept above the route, so the place survives a look at the cards. */
class ChatPlace(first: Int = 1_000) {
    /** Opens at the end: an index beyond the last row counts as the last. */
    val list = LazyListState(firstVisibleItemIndex = first)
    /** [Chat.start] when the chat was last on the screen. */
    var start: Long? = null
    /** The end stays in view while the list grows. Only the reader's own scrolling changes this, and sending. */
    var following by mutableStateOf(true)
    /** The card that "Shown again further down" leads to, once its reply is on the screen and until the card is too. */
    var goTo by mutableStateOf<String?>(null)
    /** The message field takes the keyboard, once. */
    var write by mutableStateOf(false)
    /** The row at the top and how much of it has gone by, in a list of this width. */
    internal var reading: Reading? = null
}

internal class Reading(val width: Int, val index: Int, val key: Any, val part: Float)

@Composable
fun ChatScreen(graph: AppGraph, place: ChatPlace, openCard: (String) -> Unit, openCards: () -> Unit, openSettings: () -> Unit, openEarlier: (String?) -> Unit = {}) =
    ChatScreen(graph, { graph.chat }, place, openCard, openCards, openSettings, openEarlier)

/**
 * The conversation, read while it is on screen. [chat] is asked anew for every value that is shown, or a change would not be seen.
 * [openEarlier] leads to the conversations before it: to their list, or to one of them.
 */
@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun ChatScreen(graph: AppGraph, chat: () -> Chat, place: ChatPlace, openCard: (String) -> Unit, openCards: () -> Unit, openSettings: () -> Unit, openEarlier: (String?) -> Unit = {}) {
    // While the phone is being removed its token may still work, and what was deleted must not come back.
    val removing = graph.pairing.state.running.let { it == PairingActions.Op.UNPAIR || it == PairingActions.Op.DISCONNECT }
    LifecycleResumeEffect(chat, removing) {
        if (!removing) { chat().onScreen(true); ReplyAlerts.forget(graph.home) }
        onPauseOrDispose { chat().onScreen(false) }
    }
    // The tapped alert can stand for an answer that another conversation has followed since, on any device.
    val lead by rememberUpdatedState(openEarlier)
    val state = rememberShown(chat) { chat().state }
    AskForVoice(graph)
    if (graph.awaited) Box(Modifier.keepScreenOn())   // with the screen off the chat is left, and the reply would stay silent
    LifecycleStartEffect(graph) { graph.replies.back(); onStopOrDispose { graph.replies.left(); graph.sounds.hush() } }   // at once, the app itself counts as left only a moment later
    LaunchedEffect(graph, state) {
        if (state == ChatState.LIVE) snapshotFlow { graph.past }.filterNotNull().filter { it.first == null }.collectLatest { (_, id) ->
            val session = graph.earlier.holding(id) ?: return@collectLatest
            if (session.isEmpty()) graph.past = null
            else { graph.answer = null; graph.past = session to id; lead(session) }
        }
    }
    val empty = rememberShown(chat) { chat().shown.isEmpty() && chat().entries.isEmpty() }
    // The chat takes no New chat where one has just begun, and a tap that does nothing would look broken.
    val fresh = rememberShown(chat) {
        chat().run { entries.lastOrNull { it.waits || it.accepted }?.let { it.text == null } ?: messages.lastOrNull { it.role != "result" }?.let { it.role == "new" } ?: true }
    }
    Box {
        Column(Modifier.fillMaxSize()) {
            // On a phone on its side the keyboard leaves room for the field or for the heading, not for both.
            val low = LocalHead.current != Head.BAR && WindowInsets.isImeVisible && LocalWindowInfo.current.containerDpSize.height < 480.dp
            if (!low) TopBar(
                "Chat",
                connectionOf(state),
                Refusal.NOT_PAIRED.takeIf { state == ChatState.NOT_PAIRED },
                action = if (state.open) { {
                    // Only a server that says where the conversation begins has a list of those before it.
                    if (rememberShown(chat) { chat().start != null }) BarButton("Earlier") { openEarlier(null) }
                    BarButton("New chat", enabled = state == ChatState.LIVE && !fresh) { graph.sounds.hush(); chat().newChat() }
                } } else null,
                person = personButton(graph),
            )
            if (state.open || !empty) Conversation(graph, chat, place, openCard, Modifier.weight(1f))
            if (state.open) Composer(graph, chat, place = place) { openEarlier(it) } else ChatClosed(chat, openCards, openSettings)
        }
        if (!LocalCovered.current) Aloud(chat)
    }
}

internal fun connectionOf(state: ChatState) = when (state) {
    ChatState.LOADING -> Connection.CONNECTING
    ChatState.NOT_CONNECTED, ChatState.NOT_PAIRED, ChatState.SIGN_IN -> Connection.ERROR
    else -> Connection.LIVE   // the server answers, also that there is no chat
}

/** Far below the top of any last row. Int.MAX_VALUE would overflow inside the list. */
private const val END = 1_000_000

@Composable
private fun Conversation(graph: AppGraph, chat: () -> Chat, place: ChatPlace, openCard: (String) -> Unit, modifier: Modifier) {
    val list = place.list
    val cards = rememberCardList(rememberShown(graph) { graph.store.connection }, list)
    val now = chat()
    val rows = remember(now.shown, now.entries, now.hasOlder, now.state, ZoneId.systemDefault()) { chatRows(now) }

    // Looked at after every layout: not only a message moves the end out of view, also a card, the keyboard or larger text.
    LaunchedEffect(place) {
        snapshotFlow { Triple(list.layoutInfo, list.isScrollInProgress, place.following) }.collect { (_, scrolling, following) ->
            if (following && !scrolling && list.canScrollForward) {
                cards.movedAt = SystemClock.uptimeMillis()
                list.requestScrollToItem(list.layoutInfo.totalItemsCount - 1, END)
            }
        }
    }
    // In another width a reply has another height, and the list keeps only how many pixels of it have gone by.
    LaunchedEffect(place) {
        var asked = false
        snapshotFlow { list.layoutInfo }.collect { info ->
            val was = place.reading; val width = info.viewportSize.width
            if (was != null && was.width != width) cards.movedAt = SystemClock.uptimeMillis()   // at the end too
            val turned = was != null && was.width != width && !place.following
            val top = info.visibleItemsInfo.find { if (turned) it.key == was.key else it.index == list.firstVisibleItemIndex }
            if (turned && top == null && !asked) { asked = true; list.requestScrollToItem(was.index); return@collect }   // it has left the screen: first it has to be measured
            asked = false
            if (turned && top != null) {
                list.requestScrollToItem(top.index, (was.part * top.size).roundToInt())
                place.reading = Reading(width, top.index, was.key, was.part)
            } else place.reading = top?.let { Reading(width, it.index, it.key, list.firstVisibleItemScrollOffset / it.size.coerceAtLeast(1).toFloat()) }
        }
    }
    // With every step the reader scrolls, so text that grows under a resting finger does not count as having left the end.
    val reader = remember(place) {
        object : NestedScrollConnection {
            override fun onPostScroll(consumed: Offset, available: Offset, source: NestedScrollSource): Offset {
                if (consumed.y != 0f || available.y != 0f) { place.following = !list.canScrollForward; graph.answer = null }
                return Offset.Zero
            }
        }
    }
    // A tap on Send, New chat or "Send again" shows as a newer entry. The answer to a card is a message too.
    LaunchedEffect(place) {
        fun last() = chat().run { maxOf(entries.lastOrNull()?.at ?: 0, answeredAt) }
        var newest = last()
        snapshotFlow { last() }.collect { if (it > newest) { newest = it; place.following = true } }
    }
    // Another conversation, begun here or in Telegram: nobody has scrolled up in it.
    LaunchedEffect(place) { snapshotFlow { chat().start }.collect { if (it != place.start) { place.start = it; place.following = true } } }
    // Near the top, and again with each scroll there: the chat does not ask for a lost page by itself.
    LaunchedEffect(place) {
        snapshotFlow { (list.firstVisibleItemIndex < 10) to list.isScrollInProgress }.collect { (near, _) -> if (near) chat().loadOlder() }
    }
    // The tapped alert of a reply leads to where that begins, once all of it is here: what is held may still be its first words.
    val at = graph.answer?.let { id -> rows.indexOfFirst { it.message?.id == id && !it.message.running } } ?: -1
    LaunchedEffect(place, graph.answer, at >= 0) {
        if (at < 0) return@LaunchedEffect
        place.start = chat().start   // or a conversation just read would go to its end
        place.following = false
        place.reading = null   // or a width that changes with the first messages would lead back to where the empty list stood
        list.scrollToItem(at)
        cards.movedAt = SystemClock.uptimeMillis()
        place.following = !list.canScrollForward
        graph.answer = null
    }
    val scope = rememberCoroutineScope()
    cards.opens = {
        place.following = false
        scope.launch {
            repeat(2) { withFrameNanos {} }   // the second comes after the list has measured the row
            place.following = !list.canScrollForward
        }
    }
    val toNewest: (String) -> Unit = { card ->
        scope.launch {
            place.following = false
            list.scrollToItem(chatRows(chat()).indexOfLast { row -> row.message?.parts.orEmpty().any { it is ChatPart.Surface && it.surfaceId == card } }.coerceAtLeast(0))
            cards.movedAt = SystemClock.uptimeMillis()
            place.following = !list.canScrollForward
            place.goTo = card
        }
    }

    Box(modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Horizontal))) {
        Spoken(cards.news)
        LazyColumn(
            Modifier.fillMaxSize().layoutBounds(cards.view).nestedScroll(reader), list, PaddingValues(start = Dimens.edge, top = Dimens.edge, end = Dimens.edge),
            verticalArrangement = Arrangement.spacedBy(messageGap), horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            items(rows, key = { it.key }) { CompositionLocalProvider(LocalCardList provides cards) { ChatRowView(it, graph, chat, place, toNewest, openCard) } }
            // Always there, so the end is a row of its own.
            item(key = "end") {
                val lost = rememberShown(chat) { chat().state == ChatState.NOT_CONNECTED }
                Box(Modifier.widthIn(max = Dimens.line).heightIn(min = 1.dp).padding(bottom = if (lost) Dimens.edge else 0.dp)) { ChatNotice(chat) }
            }
        }
        if (rememberShown(chat) { chat().loadingOlder }) Pill("Loading earlier", modifier = Modifier.align(Alignment.TopCenter).padding(top = 8.dp).shadow(3.dp, CircleShape))
    }
}

/** Tells the screen reader what has happened, each thing once. The messages themselves stay silent, or growing text would never stop talking. */
@Composable
internal fun Aloud(chat: () -> Chat) {
    var said by remember { mutableStateOf("") }
    LaunchedEffect(chat) {
        var before = Heard(chat())
        snapshotFlow { Heard(chat()) }.collect { now ->
            val news = now.since(before)
            before = now
            if (news.isNotEmpty()) { said = news; delay(2_000); said = "" }
        }
    }
    // An empty description would be a silent stop.
    Box(Modifier.size(1.dp).semantics { liveRegion = LiveRegionMode.Polite; if (said.isNotEmpty()) contentDescription = said })
}

private data class Heard(val messages: List<ChatMessage>, val working: List<Long>, val entries: List<ChatEntry>, val state: ChatState, val unchecked: Boolean) {
    constructor(chat: Chat) : this(chat.messages, chat.messages.filter { it.running && !chat.waitsItsTurn(it) }.map { it.id }, chat.entries, chat.state, chat.unchecked)

    private val steps = messages.lastOrNull { it.running && it.steps != null }?.let { it.id to it.steps!!.items }
    private val step = steps?.second?.last()?.takeIf { it.running }
    /** Which step it is. Its time goes on, and its reason can come later: neither makes it a new one. */
    private val which = step?.let { listOf(steps!!.first, steps.second.size, it.kind, steps.second.getOrNull(steps.second.size - 2)?.count) }

    fun since(before: Heard): String = buildList {
        if (state == ChatState.NOT_CONNECTED && before.state != state) add(if (unchecked) PairingWords.UNCHECKED_TITLE else "No connection to Nous")
        if (state == ChatState.LIVE && before.state == ChatState.NOT_CONNECTED) add("Connected again")
        val tapped = before.entries.map { it.clientId }
        if (entries.any { it.text == null && it.clientId !in tapped }) add("New chat started")
        val unsent = before.entries.filter { it.refusal != null || it.setAside }.map { it.clientId }
        entries.lastOrNull { (it.refusal != null || it.setAside) && it.clientId !in unsent }?.let { add("Not sent. ${it.refusal.orEmpty()}".trim()) }
        if (before.messages.isEmpty() && before.state != ChatState.LIVE) return@buildList   // the first answer brings what was there before
        val old = before.messages.associateBy { it.id }
        val newest = before.messages.lastOrNull()?.id ?: 0
        // A reply may be there all at once. What is new below the newest known one is an older page.
        messages.lastOrNull { it.role != "user" && it.role != "new" && !it.running && (old[it.id]?.running ?: (it.id > newest)) }
            ?.let { add((it.parts.firstOrNull() as? ChatPart.Result)?.text ?: statusOf(it, open = true) ?: answered(it)) }
        if (working.any { it !in before.working }) add("Nous is working on it")
        if (step != null && which != before.which) add(step.label)
    }.joinToString(". ")

    private fun answered(reply: ChatMessage): String {
        val words = reply.parts.flatMap { part -> when (part) { is ChatPart.Text -> part.blocks.map { it.plain() }; is ChatPart.Chart -> listOf(part.chart.sentence); is ChatPart.File -> listOf(part.file.spoken); is ChatPart.Card -> listOf(if (part.card.open(System.currentTimeMillis())) "Quick question: ${part.card.title}" else part.card.title); is ChatPart.WebMedia -> listOf(part.title); else -> emptyList() } }.joinToString("\n")
        return if (words.length < 300) "Nous has answered. $words" else "Nous has answered."
    }
}

/** The words alone, without their marks. */
internal fun Block.plain(): String = when (this) {
    is Block.Heading -> children.plain()
    is Block.Paragraph -> children.plain()
    is Block.ListBlock -> items.joinToString("\n") { it.plain() }
    is Block.CodeBlock -> value
    is Block.Quote -> "Quote: " + blocks.joinToString("\n") { it.plain() }
    is Block.Table -> (listOf(header) + cells).joinToString("\n") { row -> row.joinToString(", ") { it.plain() } }
}

private fun List<Inline>.plain(): String = joinToString("") {
    when (it) {
        is Inline.Text -> it.value
        is Inline.Code -> it.value
        is Inline.Strong -> it.children.plain()
        is Inline.Em -> it.children.plain()
        is Inline.Link -> it.children.plain()
    }
}
