package us.fatykhov.nous.companion.core

import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.job
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.longOrNull
import kotlinx.serialization.json.put
import java.util.UUID

/** What became of a message that a page wrote: [data] for the page, or the [code] why there is none. [refused]: Nous took no message. */
class PageReply(val data: JsonObject?, val code: String = "failed", val refused: Boolean = false)

/** What the line under the title says while a page asks Nous, and after it got nothing. */
enum class PageNote(val words: String) { ANSWERING("Nous is answering"), NOT_SENT("Your message was not sent."), NO_ANSWER("Nous did not answer. Look in the chat.") }

/** What [PageTalk] needs so that a page may ask Nous something. */
class PageAsking(
    /** False while another question stands there, or a New chat is on its way. */
    val free: () -> Boolean,
    /** Asks the person whether this text may go, or takes the question away. */
    val show: (String?) -> Unit,
    val note: (PageNote?) -> Unit,
    /** Sends what the person has seen, and waits for the answer. [front]: the page is in sight. */
    val ask: suspend (text: String, front: StateFlow<Boolean>) -> PageReply,
)

/**
 * Takes what a page wrote and the person sent to Nous, and brings back the answer to this one message. The same rules as in
 * dashboard-app/src/companion/page.ts. What was sent goes out also when the page is closed right after it. [elapsed] is a clock that nobody sets.
 */
class PageAsk(
    private val http: Http,
    scope: CoroutineScope,
    private val hasDeviceToken: () -> Boolean,
    private val elapsed: () -> Long,
    /** A refusal can say something about the chat as a whole. */
    private val heard: suspend (Http.Response) -> Unit,
) {
    private val own = CoroutineScope(scope.coroutineContext + SupervisorJob(scope.coroutineContext.job))

    suspend fun ask(surface: String, version: Int, text: String, front: StateFlow<Boolean>): PageReply {
        val from = elapsed()
        val sent = own.async { send(surface, version, text, from) }.await()
        return sent.second ?: answer(sent.first, from, front)
    }

    /** The pairing has ended, or this device may not chat. */
    fun clear() = own.coroutineContext.cancelChildren()

    /** The id of the reply, or how it ended. The server counts every try as the same message. */
    private suspend fun send(surface: String, version: Int, text: String, from: Long): Pair<Long, PageReply?> {
        val body = buildJsonObject {
            put("page", buildJsonObject { put("surface", surface); put("version", version); put("text", text) })
            put("client_id", UUID.randomUUID().toString())
        }.toString()
        var pause = 1_000L
        while (true) {
            val got = tried { http.postJson("/conversation/messages", body) }
            if (got != null) {
                val id = (json(got)?.get("id") as? JsonPrimitive)?.longOrNull
                if (got.status == 202 && id != null) return id to null
                heard(got)
                return 0L to PageReply(null, when (got.status) { 429 -> "busy"; 403, 404 -> "unavailable"; 400, 422 -> "refused"; else -> "failed" }, refused = got.status in 400..499)
            }
            delay(pause)
            pause = minOf(pause * 2, 15_000)
            if (elapsed() - from >= SEND_FOR_MS) return 0L to PageReply(null)   // looked at after the pause: the device may have slept
        }
    }

    private suspend fun answer(id: Long, from: Long, front: StateFlow<Boolean>): PageReply {
        while (true) {
            front.first { it }
            if (elapsed() - from >= WAIT_FOR_MS) return PageReply(null)
            val got = tried { http.get("/conversation/messages/$id/page-answer") }
            val o = got?.let(::json)
            if (got == null || got.status in PROXYS && (o?.get("error") as? JsonObject)?.get("code") == null) { delay(2_000); continue }
            if (got.status != 200) { heard(got); return PageReply(null) }
            when (o?.get("status")?.stringOrNull) {
                "running" -> delay(300)
                "done" -> return PageReply(o["text"]?.stringOrNull?.let { text ->
                    buildJsonObject { put("text", text); put("more", (o["more"] as? JsonPrimitive)?.booleanOrNull == true) }
                })
                else -> return PageReply(null)
            }
        }
    }

    /** Null when nobody knows whether Nous has heard it, as in the chat: no answer, one of a proxy, or a device that could not be checked this time. */
    private suspend fun tried(request: suspend () -> Http.Response): Http.Response? {
        val got = try { request() } catch (_: Exception) { currentCoroutineContext().ensureActive(); return null }
        return got.takeIf { it.status < 500 && !(Refusal.of(it.status, it.body) == Refusal.NOT_PAIRED && hasDeviceToken()) }
    }

    private fun json(got: Http.Response) = try { Json.parseToJsonElement(got.body) as? JsonObject } catch (_: Exception) { null }

    /** Without a code these can come from something in between, as when Nous starts anew. */
    private companion object { val PROXYS = setOf(400, 403, 404); const val SEND_FOR_MS = 60_000L; const val WAIT_FOR_MS = 600_000L }
}
