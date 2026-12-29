package us.fatykhov.nous.companion.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import okhttp3.Call
import okhttp3.Callback
import okhttp3.ConnectionPool
import okhttp3.Dispatcher
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okio.BufferedSink
import okio.source
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.encodeURIComponent
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume
import kotlin.coroutines.resumeWithException

/**
 * `:core.Http` over OkHttp (spec §7.3). Five clients: the stream (45 s read
 * = 3× the 15 s keepalive, no call timeout), `/a2ui/call` (200 s: refine
 * runs up to three 60 s compose rounds), a read of the chat that waits for
 * news, or for the answer to a page (30 s: the server answers after 22 s at the latest), an
 * upload (60 s) and everything else (15 s). The stream never sends `Last-Event-ID` (R2) and
 * returns on any failure.
 *
 * All five share one [DeviceTokenInterceptor] and follow no redirect: a 3xx
 * is the answer, so the device token never travels with a redirect. [base]
 * is only for tests (a trusted test certificate).
 */
class OkHttpTransport(
    private val settings: Settings,
    credential: DeviceCredential,
    debuggable: Boolean,
    base: OkHttpClient = OkHttpClient(),
) : Http {
    private val plain = base.newBuilder().connectTimeout(15, TimeUnit.SECONDS).readTimeout(15, TimeUnit.SECONDS)
        .followRedirects(false).followSslRedirects(false)
        .addNetworkInterceptor(DeviceTokenInterceptor(credential, debuggable))
        .build()
    /** For the files of the chat, with the device token like any other call. */
    val files: OkHttpClient get() = plain
    /** For what a card shows from any address, Nous's own included: this one never has the device token. */
    val elsewhere: OkHttpClient = base.newBuilder().connectTimeout(15, TimeUnit.SECONDS).readTimeout(15, TimeUnit.SECONDS)
        .followRedirects(false).followSslRedirects(false).build()
    private val call = plain.newBuilder().readTimeout(200, TimeUnit.SECONDS).build()
    private val news = plain.newBuilder().readTimeout(30, TimeUnit.SECONDS).build()
    private val stream = plain.newBuilder().readTimeout(45, TimeUnit.SECONDS).callTimeout(0, TimeUnit.SECONDS).build()
    /** Each piece of speech has a connection of its own: one that the server has closed meanwhile would lose it, as nothing is asked for twice.
     * And a queue of its own, so that several at once hold up nothing else. */
    private val speech = call.newBuilder().dispatcher(Dispatcher()).connectionPool(ConnectionPool(0, 1, TimeUnit.SECONDS)).build()
    /** The server looks into the whole file before it answers. */
    private val uploads = plain.newBuilder().readTimeout(60, TimeUnit.SECONDS).writeTimeout(60, TimeUnit.SECONDS).build()
    @Volatile private var activeStream: Call? = null

    private fun url(path: String) = settings.baseUrl + path

    override suspend fun get(path: String): Http.Response {
        val client = if (path.startsWith("/conversation/messages?") && "&seen=" in path || path.endsWith("/page-answer")) news else plain
        return client.newCall(Request.Builder().url(url(path)).get().build()).await()
    }

    override suspend fun postJson(path: String, body: String): Http.Response {
        val client = if (path == "/a2ui/call") call else plain
        val req = Request.Builder().url(url(path)).post(body.toRequestBody("application/json".toMediaType())).build()
        return client.newCall(req).await()
    }

    /** One file for the next message, as it is. [draft] names those that wait with it. [onPercent] comes from another thread. */
    suspend fun upload(file: File, name: String, type: String?, draft: List<String>, onPercent: (Int) -> Unit): Http.Response {
        val bytes = file.asRequestBody(type?.toMediaTypeOrNull() ?: "application/octet-stream".toMediaType())
        val counted = object : RequestBody() {
            override fun contentType() = bytes.contentType()
            override fun contentLength() = bytes.contentLength()
            override fun writeTo(sink: BufferedSink) {
                var sent = 0L
                file.source().use { from ->
                    while (true) {
                        val n = from.read(sink.buffer, 64 * 1024)
                        if (n < 0) break
                        sink.emitCompleteSegments()
                        sent += n
                        onPercent((100 * sent / contentLength().coerceAtLeast(1)).toInt())
                    }
                }
            }
        }
        val req = Request.Builder().url(url("/conversation/files")).header("X-Nous-Filename", encodeURIComponent(name))
            .apply { if (draft.isNotEmpty()) header("X-Nous-Draft-Files", draft.joinToString(",")) }.post(counted).build()
        return uploads.newCall(req).await()
    }

    /** One piece of a reply as sound. OkHttp throws when less comes than was announced. While Nous still writes the reply, the answer can take long. */
    suspend fun speech(reply: Long, piece: Int): Speech {
        val text = """{"reply_id":$reply,"piece":$piece}""".toRequestBody("application/json".toMediaType())
        val body = object : RequestBody() {
            override fun contentType() = text.contentType()
            override fun contentLength() = text.contentLength()
            override fun writeTo(sink: BufferedSink) = text.writeTo(sink)
            override fun isOneShot() = true   // each piece costs money, so OkHttp must not ask again by itself
        }
        return speech.newCall(Request.Builder().url(url("/conversation/voice")).post(body).build()).await { res ->
            val pieces = res.header("X-Voice-Pieces")?.toIntOrNull()
            when {
                res.code == 200 && pieces != null -> res.use { Speech(it.body.bytes(), pieces) }
                res.code == 202 || res.code == 204 -> res.use { Speech(null, if (it.code == 202) -1 else 0) }
                else -> Speech(null, 0, res.toCore())
            }
        }
    }

    override suspend fun putJson(path: String, body: String): Http.Response {
        val req = Request.Builder().url(url(path)).put(body.toRequestBody("application/json".toMediaType())).build()
        return plain.newCall(req).await()
    }

    override suspend fun delete(path: String): Http.Response =
        plain.newCall(Request.Builder().url(url(path)).delete().build()).await()

    /**
     * The blocking read stays on IO; `onOpen` and every chunk are delivered on
     * the CALLER's dispatcher (Main). `SyncEngine` applies chunks straight into
     * `SurfaceStore`, which is main-confined and read by Compose — applying
     * from the IO thread raced local edits and recomposition (codex P1).
     *
     * Chunks are whole lines, not byte windows: OkHttp hands back arbitrary
     * byte counts, and a fresh `String(bytes)` per window replaces the two
     * halves of a multi-byte character with U+FFFD. okio decodes a line only
     * once it is complete, so non-ASCII text arrives intact (codex P2).
     */
    override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) {
        val req = Request.Builder().url(url(path)).header("Accept", "text/event-stream").get().build()
        val c = stream.newCall(req)
        activeStream = c
        try {
            withContext(Dispatchers.IO) {
                c.execute().use { res ->
                    if (!res.isSuccessful) return@use
                    withContext(Dispatchers.Main.immediate) { onOpen() }
                    val src = res.body.source()
                    while (true) {
                        val line = src.readUtf8Line() ?: break
                        withContext(Dispatchers.Main.immediate) { onChunk(line + "\n") }
                    }
                }
            }
        } catch (_: IOException) {
            // EOF, timeout, or a network switch cancelled us: the engine reruns R1.
        } finally {
            if (activeStream === c) activeStream = null
        }
    }

    /** Cancel the live stream so the engine reconnects at once (network switch). */
    fun cancelStream() { activeStream?.cancel() }

    private fun Response.toCore(): Http.Response = use {
        Http.Response(code, body.string(), headers.names().associateWith { headers[it] ?: "" })
    }

    /**
     * The body is read HERE, on OkHttp's thread. The engine runs on Main, so a
     * continuation resumed with the raw `Response` would read the body on Main
     * and hit `NetworkOnMainThreadException` on any body larger than what the
     * socket already buffered (found on the emulator: `/health` passed, the
     * 44 KB micro-app snapshots did not).
     */
    private suspend fun Call.await(): Http.Response = await { it.toCore() }

    private suspend fun <T> Call.await(read: (Response) -> T): T = suspendCancellableCoroutine { cont ->
        enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) { if (cont.isActive) cont.resumeWithException(e) }
            override fun onResponse(call: Call, response: Response) {
                val core = try { read(response) } catch (e: IOException) { if (cont.isActive) cont.resumeWithException(e); return }
                cont.resume(core)
            }
        })
        cont.invokeOnCancellation { cancel() }
    }
}

/**
 * The [sound] of one piece, or the [refusal] in its place. With neither, there is no such piece: not yet while Nous writes the reply, or never.
 * [pieces]: how many the reply has; below zero while Nous still writes it.
 */
class Speech(val sound: ByteArray?, val pieces: Int, val refusal: Http.Response? = null) {
    val running get() = pieces < 0
}
