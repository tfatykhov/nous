package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

/** What reads aloud, as far as [ReadReplies] needs it. */
interface ReplyReader {
    /** The reply that is read, by itself or after a press. */
    val reading: Long?
    /** It was begun by [begin] and not by a press. */
    val byItself: Boolean
    /** Whether it can read a reply that Nous still writes; null while that is not known. */
    val readsRunning: Boolean?
    /** Reads the reply, or stays silent where something else is heard or the voice is not known. */
    fun begin(reply: Long, texts: List<String>, running: Boolean)
    fun hush()
}

/**
 * The switch "Read replies aloud": the reply to what was last sent from this device while it was [on] is read once, as soon as it can be.
 * In memory only, so nothing speaks by itself after the app starts anew. On the thread of the chat; [look] is called on each of its changes.
 */
class ReadReplies(private val chat: () -> Chat, private val scope: CoroutineScope, private val reader: ReplyReader, private val on: () -> Boolean, private val onWaits: (Boolean) -> Unit) {
    /** A message that was sent, or the reply to a press that names it; [leaves] is how often the chat had been left by then. */
    private class Armed(val leaves: Int, val clientId: String?, var reply: Long? = null)

    private var armed: Armed? = null
    private var presses = 0
    /** The chat is on the screen. Its list is read behind other screens too, but nothing is said there. */
    private var here = false
    /** It was opened, and what had become ready until then is not known yet. */
    private var returned = false
    private var leaves = 0
    private var limit: Job? = null

    private fun arm(next: Armed?) {
        armed = next
        limit?.cancel()
        onWaits(next != null)
        if (next != null) limit = scope.launch { delay(WAIT_MS); onWaits(false) }
    }

    /** Something is being sent: a message by its [clientId], or null for a New chat and for a press whose answer names the reply. What comes back takes that id. */
    fun pressed(clientId: String?): (Long) -> Unit {
        val mine = ++presses
        val then = leaves
        arm(null)
        if (!on()) return {}
        reader.hush()
        if (clientId != null) arm(Armed(then, clientId))
        // An answer that comes after its reply is ready comes too late: it may have been read by hand, or passed over.
        return { id -> if (mine == presses && chat().messages.none { it.id == id && ready(it) }) { arm(Armed(then, null, id)); look() } }
    }

    /** Switched off, or the chat is closed. What was begun by a press goes on. */
    fun off() {
        presses++
        arm(null)
        if (reader.byItself) reader.hush()
    }

    fun left() { here = false; leaves++ }

    /** The first answer from now on decides, so it must not be one that waits for news. */
    fun back() {
        here = true
        returned = true
        if (on()) chat().retry()
    }

    fun look() {
        val chat = chat()
        if (reader.byItself && chat.messages.any { it.id == reader.reading && stopped(it) }) reader.hush()
        if (!here || returned && !chat.fresh) return
        val back = returned
        returned = false
        val armed = armed ?: return
        val reply = reply(armed)
        if ((armed.reply ?: return) < (chat.start ?: 0)) return arm(null)   // another conversation has begun
        if (reply == null) return
        val unknown = reply.running && reply.voiceReady && reader.readsRunning == null
        when {
            !on() || back && armed.leaves != leaves && ready(reply) || unknown || stopped(reply) || !reply.running && reply.status != "done" -> arm(null)
            !reply.running || reply.voiceReady && reader.readsRunning == true -> { arm(null); reader.begin(reply.id, if (reply.running) emptyList() else reply.spoken(), reply.running) }
        }
    }

    private fun ready(reply: ChatMessage) = !reply.running || reply.voiceReady
    private fun stopped(reply: ChatMessage) = reply.status == "stopped" || chat().isStopping(reply)

    /** The reply to what is armed, once the list has it. What was not sent, or was no message, is not waited for. */
    private fun reply(armed: Armed): ChatMessage? {
        val messages = chat().messages
        if (armed.reply == null) {
            val entry = chat().entries.firstOrNull { it.clientId == armed.clientId }
            val question = messages.firstOrNull { it.role == "user" && it.clientId == armed.clientId }
            armed.reply = entry?.replyId ?: question?.let { q -> messages.firstOrNull { it.role == "assistant" && it.replyTo == q.id }?.id }
            if (entry == null && question == null || entry?.refusal != null || entry?.setAside == true) arm(null)
        }
        return messages.firstOrNull { it.id == armed.reply && it.role == "assistant" }
    }

    private companion object { const val WAIT_MS = 5 * 60_000L }
}
