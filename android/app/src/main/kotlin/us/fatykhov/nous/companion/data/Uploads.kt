package us.fatykhov.nous.companion.data

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.ImageDecoder
import android.net.Uri
import android.os.Build
import android.provider.OpenableColumns
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.joinAll
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import us.fatykhov.nous.companion.core.Attached
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.uploadAnswer
import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.util.UUID

/** A picked file until Nous has it. */
class Upload internal constructor(internal val from: Uri, internal val type: String?) {
    var percent by mutableIntStateOf(0); internal set
    /** Why it did not get there. Null while it is on its way. */
    var trouble by mutableStateOf<String?>(null); internal set
    internal var copied = false
    /** The copy was made into one. */
    internal var jpeg = false
    internal var job: Job? = null
}

/**
 * Brings what was picked or shared to Nous, for the next message. A file is copied first: the other app's permission to read it
 * can end at any time, and its length is often not known. The copy is then the one of the sent file. Used on the main thread.
 */
class Uploads(
    home: Home,
    private val http: OkHttpTransport,
    private val copies: FileCopies,
    private val scope: CoroutineScope,
    private val chat: () -> Chat,
) {
    private val context = home.context
    private val folder = File(home.cache, "chat-uploads")
    private val running = mutableStateMapOf<String, Upload>()
    /** What an app that was ended left behind goes first. */
    private var cleaning: Job = scope.launch(Dispatchers.IO) { folder.deleteRecursively() }
    /** More was picked than one message takes. */
    var tooMany by mutableStateOf(false)

    private var adding: Job? = null
    /** One at a time: a photo of a camera takes some 60 MB while it is made into a JPEG. */
    private val making = Mutex()

    operator fun get(key: String): Upload? = running[key]

    /** False when nothing among [files] is another app's to give. */
    fun add(files: List<Uri>): Boolean {
        tooMany = false
        // Only what another app offers. A path, or an address of this app, would name files of its own.
        val theirs = files.filter { it.scheme == "content" && context.packageName !in it.authority.orEmpty() }
        val before = adding
        adding = scope.launch {
            before?.join()   // in the order picked
            for (uri in theirs) {
                // The other app may have to ask its own server.
                val (name, type) = withContext(Dispatchers.IO) { nameOf(uri) to ask { context.contentResolver.getType(uri) } }
                val key = UUID.randomUUID().toString()
                if (!chat().attach(Attached(key, name))) { tooMany = true; break }
                running[key] = Upload(uri, type?.takeIf(TYPE::matches))
                start(key)
            }
        }
        return theirs.isNotEmpty()
    }

    fun retry(key: String) { if (running[key]?.trouble != null) start(key) }

    fun remove(key: String) {
        tooMany = false
        chat().detach(key)
        val upload = running.remove(key) ?: return
        upload.job?.cancel()
        scope.launch(Dispatchers.IO) { upload.job?.join(); File(folder, key).delete() }
    }

    /** With the pairing. What Nous has already stays beside the draft. */
    fun clear() {
        adding?.cancel(); adding = null
        val ending = running.values.mapNotNull { it.job }
        val keys = running.keys.toList()
        for ((key, upload) in running.toMap()) { upload.job?.cancel(); chat().detach(key) }
        running.clear()
        tooMany = false
        cleaning = scope.launch(Dispatchers.IO) { folder.deleteRecursively() }
        // Another app can hold up the end of a copy for as long as it likes. The next upload does not wait for that.
        val left = keys.map { File(folder, it) }
        scope.launch(Dispatchers.IO) { ending.joinAll(); left.forEach { it.delete() } }
    }

    private var paused = false

    /** Another person is on the screen. */
    fun pause() { paused = true; running.values.forEach { it.job?.cancel() } }

    /** What was under way begins anew. */
    fun goOn() {
        if (!paused) return
        paused = false
        for ((key, upload) in running.toMap()) if (upload.trouble == null) start(key)
    }

    private fun start(key: String) {
        val upload = running[key] ?: return
        if (paused) return
        val before = cleaning; val last = upload.job
        upload.trouble = null
        upload.percent = 0
        upload.job = scope.launch {
            before.join()
            last?.join()   // one that was ended can still be writing
            val file = File(folder, key)
            if (!upload.copied || !file.exists()) {   // Android may empty the cache at any time
                val why = copy(upload, file)
                if (why != null) {
                    withContext(Dispatchers.IO) { file.delete() }   // up to 100 MB of no use
                    upload.trouble = why
                    return@launch
                }
                upload.jpeg = making.withLock { withContext(Dispatchers.IO) { toJpeg(file) } }
                upload.copied = true
            }
            val picked = chat().attached.find { it.key == key }?.name ?: return@launch
            val name = if (upload.jpeg) picked.substringBeforeLast('.') + ".jpg" else picked
            val res = try { http.upload(file, name, if (upload.jpeg) "image/jpeg" else upload.type, chat().attached.mapNotNull { it.file?.id }) { upload.percent = it } }
                catch (_: IOException) { currentCoroutineContext().ensureActive(); null } catch (_: IllegalArgumentException) { null }
            val (kept, why) = if (res == null) null to "The upload did not finish." else uploadAnswer(res)
            if (kept == null) {
                upload.trouble = why
                if (res != null && (res.status in 200..399 || res.status == 401 || res.status == 403)) chat().retry()   // no answer of the chat: a read finds out why
                return@launch
            }
            copies.adopt(file, kept.id)
            running.remove(key)
            chat().uploaded(key, kept)
        }
    }

    /** Null when it is there, or what to say. The other app is asked, so anything can go wrong. */
    private suspend fun copy(upload: Upload, to: File): String? = withContext(Dispatchers.IO) {
        if (upload.type?.startsWith("video/") == true) return@withContext "Nous reads pictures, PDFs and text files."   // the server's words, before a long copy
        val most = if (upload.type?.startsWith("image/") == true) MOST_PHOTO else MOST
        val source = ask { context.contentResolver.openInputStream(upload.from) } ?: return@withContext UNREADABLE
        try {
            folder.mkdirs()
            val out = try { to.outputStream() } catch (_: IOException) { return@withContext NO_ROOM }
            out.use {
                val bytes = ByteArray(64 * 1024); var sum = 0L
                while (true) {
                    val n = try { source.read(bytes) } catch (_: Exception) { return@withContext UNREADABLE }
                    if (n < 0) break
                    ensureActive()
                    sum += n
                    if (sum > most) return@withContext "This file is too large. The limit is ${most / 1024 / 1024} MB."
                    try { out.write(bytes, 0, n) } catch (_: IOException) { return@withContext NO_ROOM }
                }
            }
        } finally { ask { source.close() } }   // a sender's own error comes with the closing
        null
    }

    /**
     * A kind of picture that Nous does not read, as some cameras write it, or one above its limit becomes a JPEG, the right way up.
     * False leaves the file as it is: then the server says what is wrong with it.
     */
    private fun toJpeg(file: File): Boolean {
        if (Build.VERSION.SDK_INT < 28) return false
        val kind = BitmapFactory.Options().apply { inJustDecodeBounds = true }.also { BitmapFactory.decodeFile(file.path, it) }.outMimeType ?: return false
        if (kind in READ && file.length() <= MOST_PICTURE) return false
        val made = File(file.path + ".jpg")
        return try {
            val picture = ImageDecoder.decodeBitmap(ImageDecoder.createSource(file)) { decoder, info, _ ->
                decoder.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                val scale = Room(Int.MAX_VALUE, Int.MAX_VALUE).scale(info.size.width, info.size.height)
                if (scale < 1) decoder.setTargetSize((info.size.width * scale).toInt().coerceAtLeast(1), (info.size.height * scale).toInt().coerceAtLeast(1))
            }
            val done = made.outputStream().use { picture.compress(Bitmap.CompressFormat.JPEG, 90, it) }
            picture.recycle()
            if (done) Files.move(made.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING)
            done
        } catch (_: Exception) { false } catch (_: OutOfMemoryError) { false } finally { made.delete() }
    }

    /** What the other app calls it, only ever shown and sent as words: without a path or marks that cannot be seen. */
    private fun nameOf(uri: Uri): String = ask {
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
    }?.substringAfterLast('/')?.substringAfterLast('\\')?.filterNot { it.isISOControl() }?.take(200)?.ifBlank { null } ?: "File"

    private fun <T> ask(question: () -> T?): T? = try { question() } catch (_: Exception) { null }

    private companion object {
        /** The most that Nous takes of any kind. */
        const val MOST = 32L * 1024 * 1024
        /** A photo above [MOST_PICTURE] is made smaller first. */
        const val MOST_PHOTO = 100L * 1024 * 1024
        const val MOST_PICTURE = 20L * 1024 * 1024
        /** Anything else that another app calls a type would break the header it stands in. */
        val TYPE = Regex("[A-Za-z0-9.+*_-]+/[A-Za-z0-9.+*_-]+")
        val READ = setOf("image/jpeg", "image/png", "image/gif", "image/webp")
        const val UNREADABLE = "This file could not be read."
        const val NO_ROOM = "No room on this device."
    }
}
