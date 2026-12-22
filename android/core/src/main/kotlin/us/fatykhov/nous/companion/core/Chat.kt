package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.addJsonObject
import kotlinx.serialization.json.boolean
import kotlinx.serialization.json.buildJsonObject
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
) {
    /** Only a running message can still change. */
    val running: Boolean get() = status == "running"
}

/** A part of a message. Its place in the message is its identity. */
sealed interface ChatPart {
    /** [blocks] is [text] read as Markdown. What the owner wrote is shown as typed, so from [text]. */
    data class Text(val text: String, val blocks: List<Block>) : ChatPart
    /** A card or app; [message] is the sentence to show in its place once [state] is `closed`. */
    data class Surface(val surfaceId: String, val title: String, val kind: String, val state: String, val message: String?) : ChatPart
    /** A part of a type this app does not know. */
    data class Unknown(val type: String) : ChatPart
}

/** A message or a New chat that was tapped here and that the list does not show yet. */
data class ChatEntry(
    val clientId: String,
    /** As typed; null for a New chat. */
    val text: String?,
    /** When it was tapped, in ms since 1970. */
    val at: Long,
    /** The id of the reply, once the message is accepted. */
    val replyId: Long? = null,
    /** The server's sentence, once it has refused the message for good. */
    val refusal: String? = null,
)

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
 * loop and starting it again.
 */
class Chat(
    private val http: Http,
    private val file: File,
    private val scope: CoroutineScope,
    private val parsing: CoroutineDispatcher = Dispatchers.Default,
    private val nowMs: () -> Long = System::currentTimeMillis,
    private val hasDeviceToken: () -> Boolean,
) {
    /** By rising id, and only what a read has brought. What a read leaves as it was stays the same object. */
    var messages: List<ChatMessage> = emptyList(); private set
    var state = ChatState.LOADING; private set
    /** The server's sentence to an answer that ended the reading, to be shown as it is; null when it gave none. */
    var reason: String? = null; private set
    /** When the last read ended, with a page or without one. */
    var checkedAt = 0L; private set

    /** The server has messages below the first one held. */
    var hasOlder = false; private set
    var loadingOlder = false; private set

    /** What is in the text field, as typed. */
    var draft: String
        get() = kept.draft
        set(v) { kept = kept.copy(draft = v) }
    /** In the order of the taps, to be shown below [messages]. */
    val entries: List<ChatEntry> get() = kept.entries

    /** Every change of it is one write, so a new entry and the emptied draft never part. */
    private var kept = try { Kept(Json.parseToJsonElement(file.readText()).jsonObject) } catch (_: Exception) { Kept() }
        set(v) { field = v; write(); changed() }

    private var visible = false
    private var loop: Job? = null
    private var older: Job? = null
    /** The `rev` up to which [messages] has every change above [seenAfter]. */
    private var seen: String? = null
    private var seenAfter = 0L

    private val listeners = java.util.concurrent.CopyOnWriteArrayList<() -> Unit>()
    fun onChange(l: () -> Unit) { listeners += l }
    private fun changed() { listeners.forEach { it() } }

    /** Reads only while [visible]: leaving ends the waiting read, and no other follows. */
    fun onScreen(visible: Boolean) {
        this.visible = visible
        loop?.cancel()
        if (visible) loop = scope.launch { read() }
    }

    /** After a change of network: ends the waiting read, or the pause after a lost one, and reads at once. */
    fun restart() { if (loop?.isActive == true) onScreen(true) }

    /** "Try again": reads at once, and without `seen`, so the answer does not wait for news. */
    fun retry() {
        seen = null
        if (visible) onScreen(true)
    }

    /** Loads the page below the first message held, one at a time. A lost one is not asked for again by itself. */
    fun loadOlder() {
        if (!hasOlder || loadingOlder) return
        loadingOlder = true
        changed()
        older = scope.launch {
            val page = fetch("?before=${messages.first().id}")
            loadingOlder = false
            if (page != null) {
                hasOlder = page.more
                hold(page.messages)
                if (page.messages.any { it.running }) restart()   // the waiting read does not reach down to it
            }
            changed()
        }
    }

    /** Makes an entry of the draft. */
    fun send() {
        if (draft.isBlank()) return
        kept = Kept("", entries + ChatEntry(UUID.randomUUID().toString(), draft, nowMs()))
    }

    /** The phone is no longer paired: ends every request and deletes messages, entries and draft. */
    fun forget() {
        loop?.cancel()
        clear()
        kept = Kept()
        say(ChatState.NOT_PAIRED)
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
            currentCoroutineContext().ensureActive()   // an answer that ends the reading has set its own state
            say(ChatState.NOT_CONNECTED)
            delay(pause)
            pause = minOf(pause * 2, LAST_PAUSE_MS)
        }
    }

    /** One answer with all its pages. False when a page is missing: the next round goes on from what is held. */
    private suspend fun round(): Boolean {
        if (messages.isEmpty() && seen == null) { newest(fetch("") ?: return false); return true }
        val after = messages.firstOrNull { it.running }?.let { it.id - 1 } ?: messages.lastOrNull()?.id ?: 0
        // `seen` says nothing about what lies below the `after` it came with.
        val since = seen?.takeIf { after >= seenAfter }?.let { "&seen=" + encodeURIComponent(it) } ?: ""
        var page = fetch("?after=$after$since") ?: return false
        val rev = page.rev
        while (!page.reset) {
            hold(page.messages)
            say(ChatState.LIVE)
            if (!page.more) { seen = rev; seenAfter = after; return true }
            page = fetch("?after=${page.messages.last().id}") ?: return false
        }
        newest(page)
        return true
    }

    private fun hold(new: List<ChatMessage>) {
        messages = (messages + new).associateBy { it.id }.values.sortedBy { it.id }
    }

    /** Drops the conversation: the next read is a first one, and an older page still on its way is thrown away. */
    private fun clear() {
        older?.cancel()
        loadingOlder = false
        hasOlder = false
        messages = emptyList()
        seen = null
    }

    /** Takes a first page, or the page of a reset, in place of all that is held. */
    private fun newest(page: Page) {
        clear()
        hasOlder = page.more
        messages = page.messages
        seen = page.rev
        seenAfter = (messages.firstOrNull()?.id ?: 1) - 1
        say(ChatState.LIVE)
    }

    private fun say(state: ChatState, reason: String? = null) {
        this.state = state; this.reason = reason; checkedAt = nowMs()
        changed()
    }

    private suspend fun fetch(query: String): Page? {
        val body = ask { http.get("/conversation/messages$query") } ?: return null
        val held = messages
        return withContext(parsing) { try { Page(body, held.associateBy { it.id }) } catch (_: Exception) { null } }
    }

    /**
     * Sorts every answer, by its status first. Returns the JSON of a good one, else null: the request may go out
     * again, unless the answer said why there is no chat, which sets [state] and ends the loop.
     */
    private suspend fun ask(request: suspend () -> Http.Response): JsonObject? {
        val res = try { request() } catch (_: Exception) { currentCoroutineContext().ensureActive(); return null }
        if (res.status >= 500) return null
        val body = withContext(parsing) { try { Json.parseToJsonElement(res.body) as? JsonObject } catch (_: Exception) { null } }
        if (res.ok && body != null) return body
        val error = body?.get("error") as? JsonObject
        val end = when (res.status) {
            401, in 200..399 -> ChatState.SIGN_IN
            403 -> when {
                Refusal.of(res.status, res.body) != null -> ChatState.NOT_PAIRED
                hasDeviceToken() -> ChatState.NOT_ALLOWED
                else -> ChatState.SIGN_IN
            }
            404 -> if (error?.get("code")?.stringOrNull == "CHAT_OFF") ChatState.OFF else ChatState.NO_CHAT
            405 -> ChatState.NO_CHAT
            else -> return null
        }
        loop?.cancel()
        seen = null   // so the next read is answered at once, not when there is news
        if (end == ChatState.NOT_ALLOWED) {
            clear()
            kept = kept.copy(entries = entries.filter { it.replyId == null })
        }
        say(end, error?.get("message")?.stringOrNull)
        return null
    }
}

private const val FIRST_PAUSE_MS = 1_000L
private const val LAST_PAUSE_MS = 30_000L

/** What the file holds. */
private data class Kept(val draft: String = "", val entries: List<ChatEntry> = emptyList()) {
    constructor(o: JsonObject) : this(o.text("draft"), o.getValue("entries").jsonArray.map { it.jsonObject }.map { e ->
        ChatEntry(e.text("client_id"), e["text"]?.stringOrNull, e.getValue("at").jsonPrimitive.long, e["reply_id"]?.jsonPrimitive?.longOrNull, e["refusal"]?.stringOrNull)
    })

    fun toJson(): String = buildJsonObject {
        put("draft", draft)
        putJsonArray("entries") {
            for (e in entries) addJsonObject {
                put("client_id", e.clientId); put("text", e.text); put("at", e.at); put("reply_id", e.replyId); put("refusal", e.refusal)
            }
        }
    }.toString()
}

/** One answer to a read. Throws when anything in it cannot be read: a page counts as a whole or not at all. */
private class Page(o: JsonObject, held: Map<Long, ChatMessage>) {
    val rev = o.text("rev")
    val reset = o.getValue("reset").jsonPrimitive.boolean
    val more = o.getValue("more").jsonPrimitive.boolean
    val messages = o.getValue("messages").jsonArray.map { message(it.jsonObject, held) }
    init { require(!more || messages.isNotEmpty()) { "more messages, but none to read on from" } }
}

private fun message(o: JsonObject, held: Map<Long, ChatMessage>): ChatMessage {
    val id = o.getValue("id").jsonPrimitive.long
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
        parts = o.getValue("parts").jsonArray.mapIndexed { i, part -> part(part.jsonObject, old?.parts?.getOrNull(i)) },
    ).orHeld(old)
}

private fun part(o: JsonObject, old: ChatPart?): ChatPart = when (val type = o.text("type")) {
    "text" -> {
        val blocks = (old as? ChatPart.Text)?.blocks
        ChatPart.Text(o.text("text"), Markdown.parse(o.text("text")).mapIndexed { i, block -> block.orHeld(blocks?.getOrNull(i)) })
    }
    "surface" -> ChatPart.Surface(o.text("surface_id"), o.text("title"), o.text("kind"), o["state"]?.stringOrNull ?: "open", o["message"]?.stringOrNull)
    else -> ChatPart.Unknown(type)
}.orHeld(old)

/** The object already held when the new one is equal: a screen that compares by identity then draws only what changed. */
private fun <T : Any> T.orHeld(old: T?): T = old?.takeIf { it == this } ?: this

private fun JsonObject.text(key: String): String = requireNotNull(getValue(key).stringOrNull) { key }
