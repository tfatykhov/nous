package us.fatykhov.nous.companion.data

import android.content.ActivityNotFoundException
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import androidx.annotation.RequiresApi
import androidx.compose.runtime.mutableStateMapOf
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException

/** Something to save: [type] is what Android is told about it, [openAs] only what may be handed to another app. */
class Saveable(val source: FileSource, val name: String, val type: String, val openAs: String?)

/** A file on its way to Downloads, or there. */
sealed interface Save {
    data object Running : Save
    /** [copy] is null where it cannot be opened from here. */
    data class Done(val copy: Uri?, val noApp: Boolean = false) : Save
    data class Failed(val trouble: Trouble?) : Save
}

/** Saves copies to Downloads, on [scope], so that it goes on when the row is scrolled away. What was saved stays when the pairing ends. */
class Downloads(private val context: Context, private val copies: FileCopies, private val scope: CoroutineScope) {
    private val saves = mutableStateMapOf<String, Save>()
    private val running = HashMap<String, Job>()

    operator fun get(source: FileSource): Save? = saves[source.key]

    /** From Android 10 on, without a permission. */
    @RequiresApi(Build.VERSION_CODES.Q)
    fun save(file: Saveable) = run(file) { copy ->
        val resolver = context.contentResolver
        val values = ContentValues().apply {
            put(MediaStore.MediaColumns.DISPLAY_NAME, file.name); put(MediaStore.MediaColumns.MIME_TYPE, file.type); put(MediaStore.MediaColumns.IS_PENDING, 1)
        }
        val saved = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw IOException("no entry")
        try {
            write(copy, saved)
            currentCoroutineContext().ensureActive()   // nothing appears after the pairing has ended
            resolver.update(saved, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
        } catch (e: Exception) { resolver.delete(saved, null, null); throw e }
        saved.takeIf { file.openAs != null }
    }

    /** Android 8 and 9: into the place that was chosen on the system's own page. */
    fun saveTo(file: Saveable, place: Uri) = run(file) { copy -> write(copy, place); null }

    private suspend fun write(copy: File, place: Uri) {
        (context.contentResolver.openOutputStream(place) ?: throw IOException("no place")).use { out ->
            copy.inputStream().use { from ->
                val bytes = ByteArray(64 * 1024)
                while (true) { val n = from.read(bytes); if (n < 0) break; currentCoroutineContext().ensureActive(); out.write(bytes, 0, n) }
            }
        }
    }

    private fun run(file: Saveable, block: suspend (File) -> Uri?) {
        val key = file.source.key
        if (saves[key] == Save.Running) return
        saves[key] = Save.Running
        running[key] = scope.launch {
            saves[key] = try {
                Save.Done(copies.use(file.source) { copy -> withContext(Dispatchers.IO) { block(copy) } })
            } catch (e: FileTrouble) { Save.Failed(e.trouble)
            } catch (_: IOException) { Save.Failed(null)
            } catch (_: SecurityException) { Save.Failed(null)
            } catch (_: IllegalStateException) { Save.Failed(null)
            } catch (_: IllegalArgumentException) { Save.Failed(null) }
        }
    }

    /** Hands the saved copy, and nothing else, to the app that shows this kind of file. */
    fun open(file: Saveable) {
        val copy = (saves[file.source.key] as? Save.Done)?.copy ?: return
        val there = try { context.contentResolver.openInputStream(copy)?.close() != null } catch (_: Exception) { false }
        if (!there) { saves.remove(file.source.key); return }   // deleted from Downloads by now: it can be saved again
        try {
            context.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(copy, file.openAs).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (_: ActivityNotFoundException) { saves[file.source.key] = Save.Done(copy, noApp = true) }
    }

    fun clear() {
        running.values.forEach { it.cancel() }
        running.clear(); saves.clear()
    }
}
