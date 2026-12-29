package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.add
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.long
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonArray
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.UUID

/**
 * One message of the owner's chat, as the server sent it (docs/reference/companion-chat.md).
 * Role, origin, status and activity stay text, so a value this app does not know survives.
 */
data class ChatMessage(
    val id: Long,
    val role: String,
    val origin: String,
    val status: String,
    /** On a reply, the id of the message it answers. */
    val replyTo: Long?,
    val clientId: String?,
    val session: String?,
    /** ISO 8601; a reply has the time of its question. */
    val at: String,
    /** What a running reply does: `waiting`, `thinking`, `writing`, `tool`. */
    val activity: String?,
    val parts: List<ChatPart>,
    /** What the reply has done, with its times; null when the server sent none. */
    val steps: Steps? = null,
    /** What the owner could say next, as plain text: a finished reply can offer up to two. */
    val next: List<String> = emptyList(),
    /** Nous has written enough of a running reply to begin reading it aloud. */
    val voiceReady: Boolean = false,
) {
    /** The page of Nous that wrote this message; the owner has read it and sent it. */
    val page: ChatPart.Page? get() = parts.firstNotNullOfOrNull { (it as? ChatPart.Text)?.page }
    /** A next step that was pressed, a message of a page, or "Use a card instead": the words are Nous's, and it may do less than a message that the owner writes. */
    val pressed: Boolean get() = role == "user" && (clientId?.startsWith(NEXT) == true || clientId?.startsWith("card:page:") == true || page != null)
    /** Only a running message can still change. */
    val running: Boolean get() = status == "running"

    /** What the reader reads in it, to use elsewhere: its texts, and a picture or video from the web as title and address. */
    fun copied(): String = parts.mapNotNull { part ->
        when (part) {
            is ChatPart.Text -> part.blocks.copied()
            is ChatPart.WebMedia -> "${part.title}\n${part.url}"
            else -> null
        }
    }.filter(String::isNotBlank).joinToString("\n\n")

    /** What is read aloud, in order; empty when only names of what is on the screen would be left. The same name twice in a row is said once. */
    fun spoken(): List<String> {
        val all = parts.flatMap { part ->
            when (part) {
                is ChatPart.Text -> part.blocks.spoken()
                is ChatPart.Chart -> listOf("Chart on screen.")
                is ChatPart.Surface, is ChatPart.Card -> listOf("Card on screen.")
                else -> emptyList()
            }
        }.filter(String::isNotBlank)
        if (all.all { it in ON_SCREEN }) return emptyList()
        return all.filterIndexed { i, it -> it !in ON_SCREEN || it != all.getOrNull(i - 1) }
    }

    private companion object { val ON_SCREEN = setOf("Table on screen.", "Chart on screen.", "Card on screen.", "Code on screen.") }
}

/** A part of a message. Its place in the message is its identity. */
sealed interface ChatPart {
    /** [blocks] is [text] read as Markdown. What the owner wrote is shown as typed, so from [text]. On their answer to a card, [answer] is the button. [page] wrote it for them. */
    data class Text(val text: String, val blocks: List<Block>, val answer: String? = null, val page: Page? = null) : ChatPart
    data class Page(val surface: String, val title: String)
    /** The update that the owner's question is about; [text] names it. */
    data class About(val text: String, val update: Long) : ChatPart
    /** A task of the owner has ended; [update] is its result. */
    data class Result(val text: String, val update: Long) : ChatPart
    /** A card or app; [message] is the sentence to show in its place once [state] is `closed`. */
    data class Surface(val surfaceId: String, val title: String, val kind: String, val state: String, val message: String?) : ChatPart
    data class Chart(val chart: ChatChart) : ChatPart
    data class File(val file: ChatFile) : ChatPart
    data class Card(val card: QuickCard) : ChatPart
    /** A picture, or a video, at an address in the web. Nothing asks for it before the owner has pressed its button. [preview] is the picture as Nous keeps it. */
    data class WebMedia(val video: Boolean, val title: String, val url: String, val preview: Preview? = null) : ChatPart
    data class Preview(val key: String, val width: Int, val height: Int) {
        companion object {
            private val KEY = JsRegex.compile("""^picture-[0-9a-f]{32}$""")
            fun of(o: JsonObject): Preview? {
                fun side(name: String) = (o[name] as? JsonPrimitive)?.intOrNull?.takeIf { it in 1..1568 }
                return Preview(o["key"]?.stringOrNull?.takeIf(KEY::matches) ?: return null, side("width") ?: return null, side("height") ?: return null)
            }
        }
    }
    /** A part that this app cannot show: of a type it does not know, or a chart, file or card that it cannot read. */
    data class Unknown(val type: String) : ChatPart
}

/** A press on a next step of the reply [message]. It stays [sending] until the list shows the message that it became. */
data class StepPress(val message: Long, val sending: Boolean, val note: String? = null, /** The reply takes no step any more. */ val over: Boolean = false)

/** A message or a New chat that was tapped here and that the list does not show yet. */
data class ChatEntry(
    /** Sent with every try, so the server counts them as one. */
    val clientId: String,
    /** As typed, empty when only files were sent; null for a New chat. */
    val text: String?,
    /** When it was tapped, in ms since 1970. */
    val at: Long,
    /** The server has it. */
    val accepted: Boolean = false,
    /** The id of the reply to an accepted message. */
    val replyId: Long? = null,
    /** The server's sentence, once it has refused the message for good: a tap takes the text back ([Chat.takeBack]). */
    val refusal: String? = null,
    /**
     * It was not sent within its minute, or it waited when the app started anew or when an answer ended the sending.
     * The talk may have moved on since, so only a tap on it sends it ([Chat.retry]).
     */
    val setAside: Boolean = false,
    /** What was attached, in the order in which it was picked. */
    val files: List<ChatFile> = emptyList(),
    /** The update it asks about. */
    val about: About? = null,
) {
    /** It is being sent, or is next in line: [Chat.busy] says how it goes on. */
    val waits: Boolean get() = !accepted && refusal == null && !setAside
}

/** A file beside the draft. [file] is null until Nous has it: how that goes on is the app's to know, under [key]. */
data class Attached(val key: String, val name: String, val file: ChatFile? = null)

/** An update that was chosen with "Ask about this". The [title] is empty once this device may not see it any more. */
data class About(val update: Long, val title: String) {
    val label get() = if (title.isEmpty()) "About an update" else "About: $title"
}

/** The one button beside the text field. */
enum class ChatButton {
    SEND,
    /** Send, with nothing to send or no connection. */
    SEND_OFF,
    STOP,
    /** Stop, after its tap and until the list shows the end of that reply. */
    STOP_OFF,
}

/** What the last answer said. All but the first three end the reading until the chat next comes on screen, or [Chat.retry]. */
enum class ChatState {
    /** Nothing was read yet. */
    LOADING,
    LIVE,
    /** No answer, or none that can be read; it is asked again. */
    NOT_CONNECTED,
    /** The chat is switched off. */
    OFF,
    /** This server has no chat. */
    NO_CHAT,
    /** A login page, or the way to one. */
    SIGN_IN,
    /** The phone has to be paired. */
    NOT_PAIRED,
    /** The chat is not available on this device; its pairing stays. */
    NOT_ALLOWED,
}

/**
 * The owner's chat: reads the server's messages while the chat is on screen, and holds them in memory. The draft
 * and what was tapped but is not in the list yet are kept in [file].
 *
 * Not thread-safe: the app confines it, and [scope], to the main dispatcher; only the answers are taken apart
 * on [parsing]. The reading loop keeps its place in the fields alone, so a wait is ended by cancelling the
 * loop and starting it again. Sending goes on off screen.
 */
class Chat(
    private val http: Http,
    private val file: File,
    private val scope: CoroutineScope,
    private val parsing: CoroutineDispatcher = Dispatchers.Default,
    private val nowMs: () -> Long = System::currentTimeMillis,
    private val hasDeviceToken: () -> Boolean,
    /** A clock that never jumps and goes on while the phone sleeps, for [Steps.at]. */
    private val steadyMs: () -> Long = nowMs,
    /** The messages have gone, because the pairing has ended or this device may not chat: so must what was fetched for them. */
    private val onCleared: () -> Unit = {},
    /** How many updates are unread, and a mark that changes with any of them. Only from a server that has updates. */
    private val onUpdates: (unread: Int, rev: String) -> Unit = { _, _ -> },
    /** The owner sends something: see [ReadReplies.pressed]. */
    private val onPressed: (clientId: String?) -> (reply: Long) -> Unit = { {} },
) {
    /** By rising id, and only what a read has brought. What a read leaves as it was stays the same object. From [start] on. */
    var messages: List<ChatMessage> = emptyList(); private set
    /** Where the current conversation begins: at its first message, or at a New chat that nothing has followed yet. Null while the server has not said it. */
    var start: Long? = null; private set
    /** The messages to show: with a [start] a New chat is an empty list, without one it is a line between two conversations. */
    val shown: List<ChatMessage> get() = if (start == null) messages else messages.filter { it.role != "new" }
    /** The replies from before [start] that still run. The first is being written, the others wait for it. */
    var previous: List<ChatMessage> = emptyList(); private set
    /** As far as the way to [start] was read while nothing after it is held yet. */
    private var passed: Long? = null
    var state = ChatState.LOADING; private set
    /** The server's sentence to an answer that ended the reading, to be shown as it is; null when it gave none. */
    var reason: String? = null; private set
    /** When the last read ended, with a page or without one. */
    var checkedAt = 0L; private set
    /** The last answer was that this phone, which is paired, could not be checked. So there is a connection. */
    var unchecked = false; private set

    /** The server has messages below the first one held. */
    var hasOlder = false; private set
    var loadingOlder = false; private set

    /** What is in the text field, as typed. */
    var draft: String
        get() = kept.draft
        set(v) { kept = kept.copy(draft = v) }
    /** What goes with the draft, in the order in which it was picked. */
    val attached: List<Attached> get() = kept.attached
    /** What the draft asks about. */
    var about: About?
        get() = kept.about
        set(v) { kept = kept.copy(about = v) }
    /** In the order of the taps, to be shown below [messages]. */
    val entries: List<ChatEntry> get() = kept.entries
    /** What waits is being sent. */
    var sending = false; private set
    /** The last answer since the last tap was that Nous is busy. */
    var busy = false; private set

    /** A New chat that was tapped did not reach the server and is not tried again. False again with the next tap on Send or New chat. */
    var newChatLost = false; private set

    /** The server's sentence when it refused to stop a reply, for as long as that is being written. */
    var notice: String? = null; private set

    /** Every change of it is one write, so a new entry and the emptied draft never part. */
    private var kept = try { Kept(Json.parseToJsonElement(file.readText()).jsonObject) } catch (_: Exception) { Kept() }
        set(v) { field = v; write(); changed() }

    /** Its screen is there, so it is read. */
    @Volatile var visible = false; private set
    /** The list was read to its end since the reading last began anew. */
    var fresh = false; private set
    private var loop: Job? = null
    private var older: Job? = null
    private var sender: Job? = null
    /** The wait before the next try of a send. */
    private var sendPause: Job? = null
    private var sendPauseMs = 0L
    /** The reply a Stop was tapped for, until the list shows its end. */
    private var stopping: Long? = null
    private var stopper: Job? = null
    /** Until this moment, for half a second, a tap on Stop was meant for the button as it was just before. */
    private var stopFrom = 0L
    /** The `rev` up to which [messages] has every change above [seenAfter]. */
    private var seen: String? = null
    /** A page was read since the app started, so this server has a chat. */
    private var pageRead = false
    private var seenAfter = 0L
    /** What the owner has put into open cards, by the card's id. In memory only. */
    private val forms = HashMap<String, CardForm>()
    /** Some card that is still open has been filled in and not sent. */
    val filling: Boolean get() = forms.isNotEmpty() && messages.any { m -> m.parts.any { it is ChatPart.Card && it.card.id in forms && it.card.open(nowMs()) } }
    /** The answer to a card is on its way. */
    val answering: Boolean get() = forms.values.any { it.sending != null }
    private var answerJob: Job? = null
    /** Cards can be answered now. Not while a New chat is on its way: the answer could land on the wrong side of it. */
    val takesAnswers: Boolean get() = state == ChatState.LIVE && !answering && !beginning
    /** A New chat was tapped and has not reached Nous. */
    val beginning: Boolean get() = entries.any { it.text == null && it.waits }
    /** The last press on a next step. */
    var step: StepPress? = null; private set
    private var stepJob: Job? = null
    /** When Nous last took the answer to a card or a next step from here. */
    var answeredAt = 0L; private set
    /** How cards have ended, by id: the state and the button. Kept apart, because an answer that was made earlier can come in later and call a card open. */
    private val ends = HashMap<String, Pair<String, String?>>()
    /** The messages to read again, each alone, before the next read for news. */
    private val rereads = LinkedHashSet<Long>()

    private val listeners = java.util.concurrent.CopyOnWriteArrayList<() -> Unit>()
    fun onChange(l: () -> Unit) { listeners += l }

    init { giveUp() }   // what an earlier run of the app left unsent is old by now
    /** An answer is being taken in: whoever listens hears of it when all of it is there. */
    private var taking = false
    private fun changed() { if (!taking) listeners.forEach { it() } }

    /** Reads only while [visible]: leaving ends the waiting read, and no other follows. */
    fun onScreen(visible: Boolean) {
        this.visible = visible
        fresh = false
        loop?.cancel()
        // It may have been paired since: until the answer says so again, nothing is known.
        if (visible && state == ChatState.NOT_PAIRED) say(ChatState.LOADING)
        if (visible) loop = scope.launch { read() }
        else if (stopper?.isActive == true) { endStop(); changed() }   // it has no answer yet, so it can be tapped again
    }

    /**
     * After a change of network: ends the waiting read, or the pause after a lost one, and reads at once, also
     * when an answer had ended the reading. What waits to be sent is tried at once, too.
     */
    fun restart() {
        endSendPause()
        readNow()
    }

    private fun readNow() { if (visible) onScreen(true) }

    /** "Try again": reads at once and without `seen`, so the answer does not wait for news. It sends nothing. */
    fun retry() {
        seen = null
        if (visible) onScreen(true)
    }

    /**
     * Reads the message [id] again, to learn whether its card is still open. It is the loop's own next read, so no
     * answer of another read can come in after it; a lost one is asked again. Off screen it waits for the way back.
     * Nothing for a message that is not held.
     */
    fun reread(id: Long) {
        if (messages.none { it.id == id }) return
        // The read that this starts takes every id that comes while it runs. A second call for the same message
        // starts it anew: the answer under way may be older than what the call knows. Once an answer has ended
        // the reading, the id waits for the next start.
        if ((!rereads.add(id) || rereads.size == 1) && loop?.isActive == true) readNow()
    }

    /** Loads the page below the first message held, one at a time. A lost one is not asked for again by itself. */
    fun loadOlder() {
        if (!hasOlder || loadingOlder) return
        loadingOlder = true
        changed()
        older = scope.launch {
            val page = fetch("?before=${messages.first().id}")
            loadingOlder = false
            // After a new conversation has begun, the loop is the one to say so.
            if (page != null && page.start == start) {
                hasOlder = page.more
                hold(page.messages, page.start)
                if (page.messages.any { it.running }) readNow()   // the waiting read does not reach down to it
            }
            changed()
        }
    }

    /** The text files beside the draft are more than one message may hold. */
    val textFilesTooLong: Boolean get() = attached.sumOf { it.file?.takeIf { f -> f.mediaType == "text/plain" }?.size ?: 0 } > MOST_TEXT_FILES

    /** There is something to send, and Nous has all of it. */
    private fun ready() = (draft.isNotBlank() || attached.isNotEmpty()) && attached.all { it.file != null } && !textFilesTooLong

    /** False when there is no room for another file. */
    fun attach(one: Attached): Boolean {
        if (attached.size >= MOST_FILES) return false
        kept = kept.copy(attached = attached + one)
        return true
    }

    /** Nous has the file. Nothing when it was removed in the meantime. */
    fun uploaded(key: String, file: ChatFile) { kept = kept.copy(attached = attached.map { if (it.key == key) it.copy(file = file) else it }) }

    fun detach(key: String) { kept = kept.copy(attached = attached.filter { it.key != key }) }

    val button: ChatButton get() = when {
        state != ChatState.LIVE -> ChatButton.SEND_OFF
        ready() -> ChatButton.SEND
        attached.isNotEmpty() -> ChatButton.SEND_OFF
        draft.isNotEmpty() -> ChatButton.SEND_OFF
        stopping != null && (beingWritten() != null || previous.none(::isStopping)) -> ChatButton.STOP_OFF
        beingWritten() != null -> ChatButton.STOP
        else -> ChatButton.SEND_OFF
    }

    /** Whether a reply waits behind another one of its session. That it reads `waiting` does not say so: every reply does at first. */
    fun waitsItsTurn(reply: ChatMessage): Boolean = reply.running && reply.activity == "waiting" &&
        messages.any { it.running && it.id < reply.id && it.session == reply.session }

    /** The newest reply that Stop can end. */
    fun beingWritten() = messages.lastOrNull { it.running && it.origin != "telegram" && !waitsItsTurn(it) }

    /** The reply that uses its browser or a computer at this moment. A computer is in use between its steps too: its picture comes after the step. */
    fun usingAScreen(): ChatMessage? = beingWritten()?.takeIf { reply ->
        val step = reply.steps?.items?.lastOrNull { it.kind != "think" }
        step?.sees != null && (step.kind != "browser" || step.running)
    }

    /** Stop was tapped for this reply, and its end is not here yet. */
    fun isStopping(reply: ChatMessage) = reply.id == stopping

    /** Stops the reply that is being written at the moment of the tap, or this one of the [previous]. A lost Stop goes to the same reply again. */
    fun stop(earlier: ChatMessage? = null) {
        if (stopping != null || nowMs() in stopFrom - SECOND_TAP_MS until stopFrom) return
        val id = (earlier ?: beingWritten())?.id ?: return
        stopping = id
        changed()
        stopper = scope.launch {
            var pause = FIRST_PAUSE_MS
            while (true) {
                val answer = ask { http.postJson("/conversation/messages/$id/stop", "{}") }
                if (answer != null) {
                    if (answer.status >= 400) { notice = answer.refusal; changed() }
                    break
                }
                delay(pause)
                pause = minOf(pause * 2, LAST_PAUSE_MS)
            }
        }
    }

    private fun endStop() {
        stopper?.cancel()
        stopping = null
        notice = null
    }

    /** Sends the draft with its files; `/new` is a New chat, and the files stay for the message after it. */
    fun send() {
        if (!ready()) return
        stopFrom = nowMs() + SECOND_TAP_MS
        if (draft.trim().equals("/new", ignoreCase = true)) tap(null, draft = "") else tap(draft, draft = "", attached, about, left = null)
    }

    fun newChat() = tap(null, draft)

    /** The text of a message whose reply broke off without a word, sent as a new message. A second tap makes no second one. */
    fun sendAgain(text: String, about: About? = null) {
        val same = entries.lastOrNull { it.refusal == null }?.takeIf { it.text == text && it.files.isEmpty() && it.about?.update == about?.update }
        when {
            same == null -> tap(text, draft, about = about)
            same.setAside -> retry(same.clientId)
            else -> { onPressed(same.clientId); sendWaiting() }
        }
    }

    /** A tap on a message that was set aside: it is sent for a minute from now. Nothing else sends such a message. */
    fun retry(clientId: String) {
        replace(clientId) { if (it.setAside) it.copy(setAside = false, at = nowMs()) else it }
        onPressed(clientId)
        retry()
        sendWaiting()
    }

    /** A tap on a refused message: moves its text and files into the field, unless something is there. */
    fun takeBack(clientId: String) {
        val entry = entries.firstOrNull { it.clientId == clientId } ?: return
        if (entry.refusal != null && draft.isBlank() && attached.isEmpty() && about == null) kept = Kept(entry.text.orEmpty(), entries - entry, entry.files.map { Attached(it.id, it.name, it) }, entry.about)
    }

    fun form(card: QuickCard): CardForm = forms[card.id] ?: CardForm(card.start)

    fun fill(card: QuickCard, field: String, value: JsonElement) {
        val form = form(card)
        if (form.sending != null) return
        forms[card.id] = form.copy(values = form.values + (field to value), missing = form.missing - field, note = null)
        changed()
    }

    /** Sends the form of a [card] of the message [message], once for each press. It is a message in the chat and approves nothing. The draft stays as it is. */
    fun answer(message: Long, card: QuickCard, button: QuickCard.Button) {
        if (!takesAnswers || !card.open(nowMs())) return
        val form = form(card).let { it.copy(missing = card.missing(it.values), note = null) }
        forms[card.id] = if (form.missing.isEmpty()) form.copy(sending = button.id) else form
        changed()
        if (form.missing.isNotEmpty()) return
        val body = buildJsonObject {
            put("card", buildJsonObject { put("message", message); put("id", card.id); put("button", button.id); put("values", JsonObject(form.values)) })
        }.toString()
        val taken = onPressed(null)
        answerJob = scope.launch {
            val answer = ask { http.postJson("/conversation/messages", body) }
            if (answer?.status == 202) { answeredAt = nowMs(); answer.id?.let(taken) }
            if (card.id in forms) when {   // else the messages have gone, or a read has already shown how it ended
                answer?.status == 202 -> end(card.id, "answered", button.label)
                answer?.code == "CARD_ANSWERED" -> { end(card.id, "answered", null); reread(message) }   // that read brings the button
                answer?.code == "CARD_CLOSED" -> end(card.id, "closed", null)
                else -> forms[card.id] = form.copy(note = answer?.refusal ?: "No answer from Nous. Try again.")
            }
            changed()
        }
    }

    /** The reply [id] offers its next steps: nothing is newer or on its way, and nothing in it waits for an answer. [answered] knows the cards that were answered here. */
    fun offers(id: Long, answered: (String) -> Boolean): Boolean {
        val m = messages.lastOrNull()?.takeIf { it.id == id && it.role == "assistant" && it.status == "done" && it.next.isNotEmpty() } ?: return false
        return underWay() == null && m.parts.none { it is ChatPart.Card || it is ChatPart.Surface && it.kind != "micro_app" && it.state != "closed" && !answered(it.surfaceId) }
    }

    /**
     * Says the next step [text] of the reply [message]. The server takes one press for each reply, so a repeat after a lost
     * answer is safe. When the reply is no longer the last word, the text goes below the draft and [toField] is called.
     */
    fun takeStep(message: Long, text: String, toField: () -> Unit) {
        val before = step?.takeIf { it.message == message }
        if (state != ChatState.LIVE || stepJob?.isActive == true || before != null && (before.sending || before.over)) return
        step = StepPress(message, sending = true)
        changed()
        val body = buildJsonObject { put("next", buildJsonObject { put("message", message); put("text", text) }) }.toString()
        val taken = onPressed(null)
        stepJob = scope.launch {
            val answer = ask { http.postJson("/conversation/messages", body) }
            if (answer?.status == 202) { answeredAt = nowMs(); answer.id?.let(taken) }
            else step = StepPress(message, sending = false, answer?.refusal ?: "No answer from Nous. Try again.", over = answer?.status == 409)
            if (answer?.code == "STEP_GONE") { draft = if (draft.isBlank()) text else "$draft\n$text"; toField() }
            changed()
        }
    }

    private fun end(id: String, state: String, button: String?) {
        learn(id, state, button)
        messages = messages.map(::ended)
    }

    private fun learn(id: String, state: String, button: String?) {
        val was = ends[id]
        ends[id] = if (was?.first == "answered" && state != "answered") was else state to (button ?: was?.second)
        forms -= id
    }

    private fun ended(m: ChatMessage): ChatMessage = if (ends.isEmpty() || m.parts.none { it is ChatPart.Card }) m else m.copy(parts = m.parts.map { part ->
        val end = (part as? ChatPart.Card)?.let { ends[it.card.id] }
        if (end == null) part else ChatPart.Card(part.card.copy(state = end.first, answer = end.second))
    })

    private fun underWay() = entries.lastOrNull { it.waits || it.accepted }

    /** A new entry, unless it is a New chat directly after one, or in a chat that a read has shown to be empty. */
    private fun tap(text: String?, draft: String, files: List<Attached> = emptyList(), about: About? = null, left: About? = this.about) {
        val last = underWay()
        val newAlready = if (last != null) last.text == null else messages.lastOrNull { it.role != "result" }?.let { it.role == "new" } ?: (seen != null)
        val entry = ChatEntry(UUID.randomUUID().toString(), text, nowMs(), files = files.mapNotNull { it.file }, about = about).takeUnless { text == null && newAlready }
        newChatLost = false
        kept = Kept(draft, entries + listOfNotNull(entry), attached - files.toSet(), left)
        onPressed(entry?.clientId.takeIf { text != null })
        sendWaiting()
    }

    /** Sends all that waits, in order and one at a time; a try that pauses is made at once. */
    private fun sendWaiting() {
        busy = false
        endSendPause()
        if (!sending) {
            sending = true
            sender = scope.launch { sendLoop() }
        }
        changed()
    }

    private fun endSendPause() { sendPauseMs = FIRST_PAUSE_MS; sendPause?.cancel() }

    private suspend fun sendLoop() {
        while (true) {
            val entry = entries.firstOrNull { it.waits } ?: break
            // Each is tried for a minute from its own tap; the minute is also over when the clock was set back.
            val until = entry.at + SEND_FOR_MS
            if (nowMs() !in entry.at until until) { giveUp(); break }
            if (post(entry)) { sendPauseMs = FIRST_PAUSE_MS; continue }
            changed()
            val wait = if (busy) BUSY_PAUSE_MS else sendPauseMs.also { sendPauseMs *= 2 }
            coroutineScope { sendPause = launch { delay(minOf(wait, until - nowMs())) } }
        }
        sending = false
        changed()
    }

    /** One try. False when it has to be made again. */
    private suspend fun post(entry: ChatEntry): Boolean {
        val path = if (entry.text == null) "/conversation/new" else "/conversation/messages"
        val body = buildJsonObject {
            entry.text?.let { put("text", it) }
            if (entry.files.isNotEmpty()) putJsonArray("files") { entry.files.forEach { add(it.id) } }
            entry.about?.let { put("update", it.update) }
            put("client_id", entry.clientId)
        }.toString()
        val answer = ask { http.postJson(path, body) }
        busy = answer?.status == 429
        val taken = answer?.body?.takeIf { answer.status == 202 }
        val reply = answer?.id?.takeIf { taken != null }
        when {
            taken != null && entry.text == null -> {
                replace(entry.clientId) { it.copy(accepted = true) }
                seen = null   // a New chat that changed nothing is no news: ask so that the answer comes at once
                readNow()   // the next complete answer has the marker, or there is none to come
            }
            // It was read as a new chat, so the list will never show it.
            (taken?.get("new") as? JsonPrimitive)?.booleanOrNull == true -> replace(entry.clientId) { null }
            reply != null -> replace(entry.clientId) { it.copy(accepted = true, replyId = reply) }
            answer == null || busy || answer.status < 400 -> return false
            // What was typed behind it was meant for the new chat: it does not go into the old one by itself.
            entry.text == null -> { newChatLost = true; replace(entry.clientId) { null }; giveUp() }
            else -> replace(entry.clientId) { it.copy(refusal = answer.refusal) }
        }
        return true
    }

    /**
     * Ends the tries for all that waits, so that nothing old goes out with a later tap on something else: a message
     * is set aside for its own tap; a New chat is dropped and reported, since it would begin a new chat in the
     * middle of what went on meanwhile.
     */
    private fun giveUp() {
        if (entries.none { it.waits }) return
        if (entries.any { it.waits && it.text == null }) newChatLost = true
        kept = kept.copy(entries = entries.mapNotNull { if (!it.waits) it else if (it.text == null) null else it.copy(setAside = true) })
    }

    private fun replace(clientId: String, by: (ChatEntry) -> ChatEntry?) {
        kept = kept.copy(entries = entries.mapNotNull { if (it.clientId == clientId) by(it) else it })
    }

    /** Drops the entries that the list shows or has passed; after a [complete] answer also each New chat the server has. */
    private fun settle(complete: Boolean) {
        // A message that the server read as a new chat comes back as a marker with its id: that is not the message.
        val shown = messages.mapNotNull { m -> m.clientId?.let { it to m.role } }.toSet()
        val top = messages.lastOrNull()?.id ?: 0
        val (done, left) = entries.partition {
            (it.clientId to if (it.text == null) "new" else "user") in shown || it.replyId != null && it.replyId <= top || complete && it.accepted && it.text == null
        }
        if (done.isEmpty()) return
        kept = kept.copy(entries = left)
        if (done.any { it.waits }) endSendPause()   // the server has it, so what comes after it can go
    }

    /** The phone is no longer paired: ends every request and deletes messages, entries and draft. */
    fun forget() {
        end()
        forgetMessages()
        kept = Kept()
        pageRead = false   // the next server may be another one
        newChatLost = false
        busy = false
        say(ChatState.NOT_PAIRED)
    }

    private fun forgetMessages() {
        clear()
        forms.clear()
        ends.clear()
        step = null
        onCleared()
    }

    private fun end() {
        loop?.cancel()
        sender?.cancel()
        answerJob?.cancel()
        forms.replaceAll { _, form -> form.copy(sending = null) }
        stepJob?.cancel()
        step = step?.copy(sending = false)
        sending = false
        endStop()
    }

    // shortcut: each typed character writes this small file on the caller's thread, hand it to a writer if typing ever stutters
    private fun write() {
        val next = File("$file.tmp")
        try {
            if (kept == Kept()) { next.delete(); file.delete(); return }
            next.writeText(kept.toJson())
            Files.move(next.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE)
        } catch (_: IOException) {
            // No room: it is still held in memory.
        }
    }

    private suspend fun read() {
        var pause = FIRST_PAUSE_MS
        while (true) {
            if (round()) { pause = FIRST_PAUSE_MS; continue }
            say(ChatState.NOT_CONNECTED)
            delay(pause)
            pause = minOf(pause * 2, LAST_PAUSE_MS)
        }
    }

    /** One answer with all its pages. False when a page is missing: the next round goes on from what is held. */
    private suspend fun round(): Boolean {
        if (messages.isEmpty() && seen == null) { newest(fetch("") ?: return false); return true }
        while (true) {
            val id = rereads.firstOrNull() ?: break
            // Its `rev` and `more` say nothing about the list as a whole.
            val page = fetch("?after=${id - 1}&limit=1") ?: return false
            rereads -= id
            // A message that is gone is answered with the one after it, or with none.
            hold(page.messages.take(1).filter { it.id == id && !page.reset && messages.any { held -> held.id == id } }, page.start)
            say(ChatState.LIVE)
        }
        val after = (previous + messages).filter { it.running }.minOfOrNull { it.id - 1 } ?: messages.lastOrNull()?.id ?: passed ?: 0
        // `seen` says nothing about what lies below the `after` it came with. After a read without an answer it
        // is left out once, so that this one is answered at once and not only when there is news.
        val since = seen?.takeIf { after >= seenAfter && state == ChatState.LIVE }?.let { "&seen=" + encodeURIComponent(it) } ?: ""
        val start = nowMs()
        var page = fetch("?after=$after$since") ?: return false
        val rev = page.rev
        // A waiting read that is answered at once and without news would be asked again and again without a break.
        if (since.isNotEmpty() && page.messages.isEmpty() && !page.reset) delay((start + ROUND_MS - nowMs()).coerceIn(0, ROUND_MS))
        while (!page.reset) {
            hold(page.messages, page.start, complete = !page.more)
            fresh = !page.more
            say(ChatState.LIVE)
            if (!page.more) { seen = rev; seenAfter = after; return true }
            page = fetch("?after=${page.messages.last().id}") ?: return false
        }
        newest(page)
        return true
    }

    /** Whoever calls it says [changed] afterwards. */
    private fun hold(new: List<ChatMessage>, start: Long? = null, complete: Boolean = false) {
        taking = true
        val held = messages.associateBy { it.id }
        val written = beingWritten()?.id; val before = previous.firstOrNull()?.id
        for (m in new) {
            for (part in m.parts) if (part is ChatPart.Card && part.card.state != "open") learn(part.card.id, part.card.state, part.card.answer)
            // The read that brings the owner's answer need not bring the card again.
            if (m.role == "user" && m.clientId?.startsWith(CARD) == true) learn(m.clientId.removePrefix(CARD), "answered", m.parts.firstNotNullOfOrNull { (it as? ChatPart.Text)?.answer })
        }
        messages = (messages + new.map { it.keepingClosed(held[it.id]) }).associateBy { it.id }.values.sortedBy { it.id }.map { ended(it).orHeld(held[it.id]) }
        settle(complete)   // also by what goes in the next line
        if (start != null) beginAt(start)
        // Stop now means another reply than a moment ago: a tap that was on its way was not meant for this one.
        if (written != null && beingWritten()?.id != written || before != null && previous.firstOrNull()?.id != before) stopFrom = nowMs() + SECOND_TAP_MS
        if ((previous + messages).none { it.id == stopping && it.running }) endStop()
        taking = false
    }

    /** Lets go of what lies before the current conversation, but for the news of its running replies. */
    private fun beginAt(id: Long) {
        if (start != id) { older?.cancel(); loadingOlder = false }
        start = id
        val (gone, left) = messages.partition { it.id < id }
        previous = (previous + gone).associateBy { it.id }.values.filter { it.running && it.role == "assistant" && it.session != null }
        if (gone.isNotEmpty()) { messages = left; passed = gone.last().id }
        if (gone.isNotEmpty() || left.firstOrNull()?.id == id) hasOlder = false
    }

    /** Drops the conversation: the next read is a first one, and an older page still on its way is thrown away. */
    private fun clear() {
        older?.cancel()
        loadingOlder = false
        hasOlder = false
        rereads.clear()
        messages = emptyList()
        previous = emptyList()
        start = null
        passed = null
        seen = null
    }

    /** Takes a first page, or the page of a reset, in place of all that is held. */
    private fun newest(page: Page) {
        clear()
        hasOlder = page.more
        hold(page.messages, page.start, complete = true)
        seen = page.rev
        seenAfter = (page.messages.firstOrNull()?.id ?: 1) - 1
        fresh = true
        say(ChatState.LIVE)
    }

    private fun say(state: ChatState, reason: String? = null) {
        this.state = state; this.reason = reason; checkedAt = nowMs()
        changed()
    }

    private suspend fun fetch(query: String): Page? {
        val answer = ask { http.get("/conversation/messages" + (if (query.isEmpty()) "?" else "$query&") + ALL_PARTS) } ?: return null
        val body = answer.body ?: return null
        val held = messages
        return withContext(parsing) { try { Page(body, held.associateBy { it.id }, answer.at) } catch (_: Exception) { null } }?.also { pageRead = true; if (it.unread != null && it.updatesRev != null) onUpdates(it.unread, it.updatesRev) }
    }

    /**
     * An answer that refused another request about the chat's messages. What Nous or the sign-in says there counts at once,
     * also off the screen and when what asked has ended meanwhile. Any other answer may come from something in between: it closes nothing, as that would drop what is typed in a card.
     */
    suspend fun heard(res: Http.Response) = withContext(NonCancellable) {
        val code = withContext(parsing) { Answer(res, 0).code }
        if (res.status == 401 || res.status in 300..399 || CLOSING[code] == res.status) ask { res }
    }

    /**
     * Sorts every answer, by its status first. Returns a good one and a refusal of this one request, or null when
     * the request may go out again. An answer that says why there is no chat sets [state] and ends the reading
     * and the sending, the one that asked included.
     */
    private suspend fun ask(request: suspend () -> Http.Response): Answer? {
        currentCoroutineContext().ensureActive()   // a listener may have ended what asks here
        val res = try { request() } catch (_: Exception) { currentCoroutineContext().ensureActive(); unchecked = false; return null }
        val notChecked = Refusal.of(res.status, res.body) == Refusal.NOT_PAIRED && hasDeviceToken()   // another answer can come while this one is read
        unchecked = notChecked
        val at = steadyMs()   // a read can wait for a long time, so not when it was asked
        if (res.status >= 500) return null
        val answer = withContext(parsing) { Answer(res, at) }
        val end = when (res.status) {
            in 200..299 -> if (answer.body != null) return answer else ChatState.SIGN_IN
            401, in 300..399 -> ChatState.SIGN_IN
            403 -> when {
                // With a token the phone is still paired: the proof was not checked this time.
                notChecked -> return null
                Refusal.of(res.status, res.body) != null -> ChatState.NOT_PAIRED
                hasDeviceToken() -> ChatState.NOT_ALLOWED
                else -> ChatState.SIGN_IN
            }
            // Where a page was read there is a chat: without it, the answer came from something in between.
            404, 405 -> if (answer.code == "ATTACHMENTS_OFF" || answer.code == "NO_CARD") return answer else if (answer.code == "CHAT_OFF") ChatState.OFF else if (pageRead) return null else ChatState.NO_CHAT
            else -> return answer
        }
        end()
        seen = null   // so the next read is answered at once, not when there is news
        if (end == ChatState.NOT_ALLOWED) {
            forgetMessages()
            // The words are the owner's, the name of an update is not.
            kept = kept.copy(entries = entries.filter { !it.accepted }.map { it.copy(about = it.about?.copy(title = "")) }, about = about?.copy(title = ""))
        }
        giveUp()
        say(end, answer.message)
        currentCoroutineContext().ensureActive()
        return null
    }
}

/** With these the server sends tables and charts as they are; without, it makes lists and tables of them. */
internal const val ALL_PARTS = "tables=1&charts=1&files=1&updates=1&views=1&cards=1&media=1&next=1&pages=1"
/** With these Nous itself says that there is no chat, or none for this device. */
private val CLOSING = mapOf("DEVICE_CHAT_NOT_ALLOWED" to 403, "OWNER_PROOF_REQUIRED" to 403, "DEVICE_TOKEN_REJECTED" to 403, "CHAT_OFF" to 404)
private const val FIRST_PAUSE_MS = 1_000L
private const val LAST_PAUSE_MS = 30_000L
private const val BUSY_PAUSE_MS = 5_000L
private const val SEND_FOR_MS = 60_000L
private const val ROUND_MS = 300L
private const val SECOND_TAP_MS = 500L
/** Begins the `client_id` of what the owner pressed and Nous wrote: a next step, or a message of a page. */
private const val NEXT = "next:"
/** Begins the `client_id` of the owner's answer to a card. */
private const val CARD = "card:"
const val MOST_FILES = 5
private const val MOST_TEXT_FILES = 2L * 1024 * 1024

private class Answer(res: Http.Response, val at: Long) {
    val status = res.status
    val body = try { Json.parseToJsonElement(res.body) as? JsonObject } catch (_: Exception) { null }
    /** The reply that is being made. */
    val id = (body?.get("id") as? JsonPrimitive)?.longOrNull
    private val error = body?.get("error") as? JsonObject
    val code = error?.get("code")?.stringOrNull
    /** The server's sentence. */
    val message = error?.get("message")?.stringOrNull
    /** What to show when it refuses a request. */
    val refusal get() = message ?: "HTTP $status"
}

/** The file that Nous now keeps, or null and the sentence why it does not. */
fun uploadAnswer(res: Http.Response): Pair<ChatFile?, String> {
    val answer = Answer(res, 0)
    val file = answer.body?.takeIf { res.status == 201 }?.let { ChatFile.of(it["type"]?.stringOrNull.orEmpty(), it) }
    return file to (answer.message ?: if (res.status == 413) "This file is too large." else "The upload did not finish.")
}

/** What the file holds. Of the attached files only those that Nous has: of another, the app that was ended has nothing left. An accepted New chat is held in memory only: a new start of the app finds its marker in the list. */
private data class Kept(val draft: String = "", val entries: List<ChatEntry> = emptyList(), val attached: List<Attached> = emptyList(), val about: About? = null) {
    constructor(o: JsonObject) : this(o.text("draft"), o.getValue("entries").jsonArray.map { it.jsonObject }.map { e ->
        val replyId = e["reply_id"]?.jsonPrimitive?.longOrNull
        ChatEntry(e.text("client_id"), e["text"]?.stringOrNull, e.getValue("at").jsonPrimitive.long, replyId != null, replyId,
            e["refusal"]?.stringOrNull, e["set_aside"]?.jsonPrimitive?.booleanOrNull == true, files(e["files"]), about(e["about"]))
    }, files(o["attached"]).map { Attached(it.id, it.name, it) }, about(o["about"]))

    fun toJson(): String = buildJsonObject {
        put("draft", draft)
        putJsonArray("entries") {
            for (e in entries) if (e.text != null || !e.accepted) addJsonObject {
                put("client_id", e.clientId); put("text", e.text); put("at", e.at); put("reply_id", e.replyId)
                put("refusal", e.refusal); put("set_aside", e.setAside)
                if (e.files.isNotEmpty()) putJsonArray("files") { e.files.forEach { add(it.toJson()) } }
                e.about?.let { put("about", it.toJson()) }
            }
        }
        val there = attached.mapNotNull { it.file }
        if (there.isNotEmpty()) putJsonArray("attached") { there.forEach { add(it.toJson()) } }
        about?.let { put("about", it.toJson()) }
    }.toString()
}

private fun About.toJson() = buildJsonObject { put("update", update); put("title", title) }
private fun about(of: JsonElement?): About? = (of as? JsonObject)?.let { o -> (o["update"] as? JsonPrimitive)?.longOrNull?.let { About(it, o["title"]?.stringOrNull.orEmpty()) } }

private fun files(of: JsonElement?): List<ChatFile> = (of as? JsonArray).orEmpty().mapNotNull { it as? JsonObject }.mapNotNull { ChatFile.of(it["type"]?.stringOrNull.orEmpty(), it) }

/** Asks for the reply [id] alone. */
fun replyPath(id: Long) = "/conversation/messages?after=${id - 1}&limit=1&$ALL_PARTS"

/** The reply [id] out of the answer to [replyPath], or null when it is gone or a new chat has begun after it. Throws when it cannot be read. */
fun replyIn(body: String, id: Long): ChatMessage? {
    val page = Page(Json.parseToJsonElement(body).jsonObject, emptyMap(), 0)
    return page.messages.find { it.id == id && it.role == "assistant" && id >= (page.start ?: 0) }
}

/** One answer to a read. Throws when anything in it cannot be read: a page counts as a whole or not at all. */
internal class Page(o: JsonObject, held: Map<Long, ChatMessage>, at: Long) {
    val rev = o.text("rev")
    val start = (o["start"] as? JsonPrimitive)?.longOrNull
    val reset = o.getValue("reset").jsonPrimitive.boolean
    val more = o.getValue("more").jsonPrimitive.boolean
    val unread = (o["unread"] as? JsonPrimitive)?.intOrNull
    val updatesRev = o["updates_rev"]?.stringOrNull
    val messages = o.getValue("messages").jsonArray.map { message(it.jsonObject, held, at) }
    init { require(!more || messages.isNotEmpty()) { "more messages, but none to read on from" } }
}

private fun message(o: JsonObject, held: Map<Long, ChatMessage>, at: Long): ChatMessage {
    val id = o.getValue("id").jsonPrimitive.long
    val parts = o.getValue("parts").jsonArray
    val running = o.text("status") == "running"
    val old = held[id]
    return ChatMessage(
        id = id,
        role = o.text("role"),
        origin = o.text("origin"),
        status = o.text("status"),
        replyTo = o["reply_to"]?.jsonPrimitive?.longOrNull,
        clientId = o["client_id"]?.stringOrNull,
        session = o["session"]?.stringOrNull,
        at = o.text("at"),
        activity = (o["activity"] as? JsonObject)?.get("state")?.stringOrNull,
        parts = parts.mapIndexed { i, part -> linked(o.text("role"), part.jsonObject) ?: part(part.jsonObject, old?.parts?.getOrNull(i), growing = running && i == parts.lastIndex) },
        steps = Steps.of(o["steps"], at)?.orHeld(old?.steps),
        next = (o["next"] as? JsonArray).orEmpty().mapNotNull { it.stringOrNull }.filter(String::isNotBlank).take(2),
        voiceReady = (o["voice_ready"] as? JsonPrimitive)?.content == "true",
    ).orHeld(old)
}

/** A part that names an update, or null. */
private fun linked(role: String, o: JsonObject): ChatPart? {
    val update = (o["update"] as? JsonPrimitive)?.longOrNull ?: return null
    val text = o["text"]?.stringOrNull ?: return null
    return if (o["type"]?.stringOrNull == "about") ChatPart.About(text, update) else if (role == "result") ChatPart.Result(text, update) else null
}

internal fun part(o: JsonObject, old: ChatPart?, growing: Boolean): ChatPart = when (val type = o.text("type")) {
    "text" -> {
        val blocks = (old as? ChatPart.Text)?.blocks
        ChatPart.Text(o.text("text"), Markdown.parse(o.text("text"), tables = true, growing = growing, quotes = true).mapIndexed { i, block -> block.orHeld(blocks?.getOrNull(i)) }, o["answer"]?.stringOrNull,
            (o["page"] as? JsonObject)?.let { ChatPart.Page(it["surface"]?.stringOrNull ?: return@let null, it["title"]?.stringOrNull ?: return@let null) })
    }
    "card" -> QuickCard.of(o)?.let(ChatPart::Card) ?: ChatPart.Unknown(type)
    "web_media" -> o["kind"]?.stringOrNull?.takeIf { it == "picture" || it == "video" }
        ?.let { ChatPart.WebMedia(it == "video", o.text("title"), o.text("url"), (o["preview"] as? JsonObject)?.takeIf { _ -> it == "picture" }?.let(ChatPart.Preview::of)) } ?: ChatPart.Unknown(type)
    "surface" -> ChatPart.Surface(o.text("surface_id"), o.text("title"), o.text("kind"), o["state"]?.stringOrNull ?: "open", o["message"]?.stringOrNull)
    "chart" -> (o["chart"] as? JsonObject)?.let(ChatChart::of)?.let(ChatPart::Chart) ?: ChatPart.Unknown(type)
    "image", "video", "file" -> ChatFile.of(type, o)?.let(ChatPart::File) ?: ChatPart.Unknown(type)
    else -> ChatPart.Unknown(type)
}.orHeld(old)

/**
 * A card that was read as closed stays closed: an answer that was made earlier and comes in later still calls
 * it open.
 */
private fun ChatMessage.keepingClosed(old: ChatMessage?): ChatMessage {
    if (old == null) return this
    val closed = old.parts.map { (it as? ChatPart.Surface)?.takeIf { card -> card.state == "closed" } }
    if (closed.all { it == null }) return this
    val kept = copy(parts = parts.mapIndexed { i, part ->
        closed.getOrNull(i)?.takeIf { part is ChatPart.Surface && part.surfaceId == it.surfaceId && part.state != "closed" } ?: part
    })
    return if (kept == old) old else kept
}

/** The object already held when the new one is equal: a screen that compares by identity then draws only what changed. */
private fun <T : Any> T.orHeld(old: T?): T = old?.takeIf { it == this } ?: this

internal fun JsonObject.text(key: String): String = requireNotNull(getValue(key).stringOrNull) { key }
