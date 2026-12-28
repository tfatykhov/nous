package us.fatykhov.nous.companion.data

import android.content.Context
import androidx.compose.runtime.mutableStateMapOf
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import okhttp3.HttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okio.ByteString.Companion.encodeUtf8
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.Sight
import java.io.File
import java.io.IOException

/** Why there is no copy of a file, or nothing to show of it. */
enum class Trouble {
    /** Nous no longer has it. */
    GONE,
    NO_ROOM,
    /** The connection broke, or the server had no answer: worth another try. */
    LOST,
    /** The address does not give a file that this app shows. */
    NOT_HERE,
}

class FileTrouble(val trouble: Trouble) : Exception(trouble.name)

/** Begins the name of each copy of what Nous saw. */
private const val SEEN = "seen-"

/** Where a file comes from. [key] is the name of its copy. Only what Nous itself keeps is asked for with the device token. */
class FileSource private constructor(val key: String, internal val path: String?, internal val url: HttpUrl?, internal val size: Long?) {
    companion object {
        fun of(file: ChatFile) = FileSource(file.id, "/conversation/files/${file.id}", null, file.size)
        /** One picture out of a video, or null. */
        fun still(file: ChatFile) = if (file.preview) FileSource("${file.id}-still", "/conversation/files/${file.id}?preview=1", null, null) else null
        /** A picture of what Nous saw. */
        fun of(sight: Sight) = FileSource("$SEEN${sight.run}-${sight.n}", "/conversation/views/${sight.run}/${sight.n}", null, null)
        /** The small picture of something in the web, as Nous keeps it. [key] is a checked one, never an address. */
        fun preview(key: String) = FileSource(key, "/companion/previews/$key", null, null)
        fun of(card: CardMedia.File) = FileSource("card-" + card.url.toString().encodeUtf8().sha256().hex(), null, card.url, null)
    }
}

/**
 * One copy of every file that was looked at, played or saved, in the app's cache. The chat, the large view, the player and
 * Downloads read the same copy. Used on the main thread; the reading and writing is done elsewhere.
 */
class FileCopies(
    private val folder: File,
    private val baseUrl: () -> String,
    private val nous: OkHttpClient,
    private val elsewhere: OkHttpClient,
    private val scope: CoroutineScope,
    private val most: Long = 200_000_000,
    private val mostOfOne: Long = 50L * 1024 * 1024,
) {
    private class Copy { var users = 0; var fetching: Deferred<Trouble?>? = null }

    private val copies = HashMap<String, Copy>()
    private val places = Semaphore(4)
    /** The bytes that have come, for each file on its way. */
    val coming = mutableStateMapOf<String, Long>()
    /** What an app that was ended left half done goes first. */
    private var cleaning: Job = scope.launch(Dispatchers.IO) { folder.listFiles { f -> f.name.endsWith(PART) }?.forEach { it.delete() } }

    /**
     * Runs [block] with the copy, fetched first when there is none, and keeps it until the block ends. Several can ask for the same
     * file: it is fetched once, and no longer than somebody waits for it. Throws [FileTrouble].
     */
    suspend fun <T> use(source: FileSource, block: suspend (File) -> T): T = withContext(Dispatchers.Main.immediate) {
        val file = File(folder, source.key)
        val copy = copies.getOrPut(source.key) { Copy() }
        copy.users++
        try {
            // Android may empty the cache at any time.
            val fetching = copy.fetching?.takeIf { it.isActive || file.exists() } ?: fetch(source, file).also { copy.fetching = it }
            val trouble = try { fetching.await() } catch (_: CancellationException) { ensureActive(); Trouble.LOST }
            if (trouble != null) throw FileTrouble(trouble)
            block(file)
        } finally {
            if (--copy.users == 0) { copy.fetching?.cancel(); copies.remove(source.key, copy) }
        }
    }

    /** Takes [file], which was just uploaded as [id], as the copy of it: nothing has to come back. On the main thread, as a rename is quick. */
    fun adopt(file: File, id: String) { folder.mkdirs(); file.renameTo(File(folder, id)) }

    /** What Nous saw goes when its server no longer keeps it. Asked each time the app comes to the front: it can run for weeks. */
    fun expire() {
        val before = cleaning
        cleaning = scope.launch(Dispatchers.IO) {
            before.join()
            val old = System.currentTimeMillis() - SEEN_MS
            folder.listFiles { f -> f.name.startsWith(SEEN) && !f.name.endsWith(PART) && f.lastModified() < old }?.forEach { it.delete() }
        }
    }

    /** Ends every download and deletes all copies. */
    fun clear() {
        val ending = copies.values.mapNotNull { it.fetching } + cleaning
        copies.values.forEach { it.fetching?.cancel() }
        cleaning = scope.launch(Dispatchers.IO) { ending.joinAll(); folder.deleteRecursively() }
    }

    private fun fetch(source: FileSource, file: File): Deferred<Trouble?> {
        val before = cleaning
        return scope.async(Dispatchers.IO) {
            before.join()
            // A file of the chat never changes. One that a card names can be written anew under the same address.
            if (file.exists() && (source.url == null || System.currentTimeMillis() - file.lastModified() in 0..CARD_COPY_MS)) {
                if (source.url == null && !source.key.startsWith(SEEN)) file.setLastModified(System.currentTimeMillis())
                return@async null
            }
            coming[source.key] = 0
            try { places.withPermit { download(source, file) } } finally { coming.remove(source.key) }
        }
    }

    private suspend fun download(source: FileSource, file: File): Trouble? = coroutineScope {
        folder.mkdirs()
        makeRoom(source.size ?: 0)
        if (folder.usableSpace < (source.size ?: 0)) return@coroutineScope Trouble.NO_ROOM
        // The plain length is compared, so nothing is packed on the way.
        val request = try { Request.Builder().apply { if (source.url != null) url(source.url) else url(baseUrl() + source.path) }.header("Accept-Encoding", "identity").build() }
            catch (_: IllegalArgumentException) { return@coroutineScope Trouble.LOST }
        val call = (if (source.url == null) nous else elsewhere).newCall(request)
        // A read that waits for the network ends only with its call. Unconfined: neither its start nor its end waits for a free thread.
        val stop = launch(Dispatchers.Unconfined) { try { awaitCancellation() } finally { call.cancel() } }
        val part = File(folder, "${source.key}.${System.nanoTime()}$PART")
        try {
            call.execute().use got@{ answer ->
                if (answer.code != 200) return@got when {
                    answer.code >= 500 -> Trouble.LOST
                    source.url != null -> Trouble.NOT_HERE
                    else -> if (answer.code == 404 || answer.code == 410) Trouble.GONE else Trouble.LOST
                }
                val length = source.size ?: answer.body.contentLength().takeIf { it >= 0 }
                if (length != null && length > mostOfOne) return@got Trouble.NOT_HERE
                val out = try { part.outputStream() } catch (_: IOException) { return@got Trouble.NO_ROOM }
                out.use {
                    val from = answer.body.byteStream(); val bytes = ByteArray(64 * 1024)
                    var sum = 0L; var told = 0L
                    while (true) {
                        val n = from.read(bytes); if (n < 0) break
                        currentCoroutineContext().ensureActive()
                        sum += n
                        if (sum > mostOfOne) return@got Trouble.NOT_HERE
                        try { out.write(bytes, 0, n) } catch (_: IOException) { return@got Trouble.NO_ROOM }
                        if (sum - told > 250_000) { told = sum; coming[source.key] = sum }
                    }
                    if (length != null && sum != length) return@got Trouble.LOST
                }
                currentCoroutineContext().ensureActive()
                if (part.renameTo(file)) null else Trouble.LOST
            }
        } catch (_: IOException) {
            currentCoroutineContext().ensureActive()
            Trouble.LOST
        } finally {
            stop.cancel()
            part.delete()
        }
    }

    /** What was not looked at for the longest time goes first. A copy in use stays. */
    private suspend fun makeRoom(coming: Long) {
        val kept = folder.listFiles { f -> !f.name.endsWith(PART) }.orEmpty().sortedBy { it.lastModified() }
        var total = kept.sumOf { it.length() } + coming
        for (file in kept) {
            if (total <= most) return
            val size = file.length()
            // On the main thread, so that nobody begins to use it in between.
            if (withContext(Dispatchers.Main) { file.name !in copies && file.delete() }) total -= size
        }
    }

    companion object {
        fun folder(context: Context) = File(context.cacheDir, "chat-files")
        private const val PART = ".part"
        private const val CARD_COPY_MS = 3_600_000L
        private const val SEEN_MS = 7 * 86_400_000L
    }
}
