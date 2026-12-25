package us.fatykhov.nous.companion.data

import android.content.Context
import android.content.Intent
import android.content.ActivityNotFoundException
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import android.system.ErrnoException
import android.system.OsConstants
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.io.IOException

/** Something to save: [type] is what Android is told about it, [openAs] only what may be handed to another app. */
class Saveable(val source: FileSource, val name: String, val type: String, val openAs: String?)

/** What became of a file that is saved, or of opening its copy. */
enum class Saving { RUNNING, SAVED, NOT_LOADED, GONE, NOT_HERE, NO_ROOM, NOT_WRITTEN, INTERRUPTED, NO_APP, MOVED }

/** For the message at the lower edge. [name] is the one the copy got on Android's page. [file] is null when the app was ended in between. */
class SaveNote(val file: Saveable?, val name: String, val what: Saving)

/** Saves copies where the person says, on [scope], so that it goes on when the row is scrolled away. What was saved stays when the pairing ends. */
class Downloads(private val context: Context, private val copies: FileCopies, private val scope: CoroutineScope) {
    private val saved = mutableStateMapOf<String, Pair<Uri, String>>()
    private val lost = mutableStateMapOf<String, Boolean>()
    private val running = HashMap<String, Job>()
    private val writing = HashMap<Uri, Job>()
    private var opening: Job? = null

    var note by mutableStateOf<SaveNote?>(null); private set
    /** Android's page is wanted for it, or open. */
    var asked by mutableStateOf<Saveable?>(null); private set
    private var open = false

    /** Whether its copy may be handed to another app. */
    fun opens(source: FileSource) = source.key in saved
    /** Nous no longer has it. */
    fun gone(source: FileSource) = source.key in lost

    fun ask(file: Saveable) {
        if (running[file.source.key]?.isActive == true) note = SaveNote(file, file.name, Saving.RUNNING) else if (asked == null) asked = file
    }

    /** Opens Android's page for [asked], once: a screen that is built anew finds it open. */
    fun askNow(page: (Saveable) -> Unit) {
        val file = asked ?: return
        if (open) return
        open = true
        try { page(file) } catch (_: ActivityNotFoundException) { back(); note = SaveNote(file, file.name, Saving.NOT_HERE) }
    }

    /** The app is in front again. Its answer comes before that, so by now there is none to wait for. */
    fun back() { if (open) { open = false; asked = null } }

    /** The answer of Android's page: an empty file at the [place] that was chosen, or null. */
    fun chosen(place: Uri?) {
        val file = asked
        open = false; asked = null
        if (place == null) return
        val before = writing[place]
        val job = scope.launch {
            if (file == null) { val name = withContext(Dispatchers.IO) { nameOf(place) }.orEmpty(); discard(place, begun = false); note = SaveNote(null, name, Saving.INTERRUPTED); return@launch }
            var name = file.name
            val slow = launch { delay(500); note = SaveNote(file, name, Saving.RUNNING) }
            var begun = false
            val end = try {
                before?.join()   // of two for one place the later one stays
                name = withContext(Dispatchers.IO) { nameOf(place) } ?: name
                copies.use(file.source) { copy ->
                    saved.filterValues { it.first == place }.keys.forEach(saved::remove)   // the copy that stood there
                    withContext(Dispatchers.IO) { write(copy, place) { begun = true } }
                }
                if (file.openAs != null) saved[file.source.key] = place to name
                Saving.SAVED
            } catch (e: Exception) {
                discard(place, begun)
                if (e is CancellationException) throw e   // the pairing has ended
                when {
                    (e as? FileTrouble)?.trouble == Trouble.GONE -> { lost[file.source.key] = true; Saving.GONE }
                    e is FileTrouble -> when (e.trouble) { Trouble.NO_ROOM -> Saving.NO_ROOM; Trouble.NOT_HERE -> Saving.NOT_HERE; else -> Saving.NOT_LOADED }
                    (e.cause as? ErrnoException)?.errno == OsConstants.ENOSPC -> Saving.NO_ROOM
                    else -> Saving.NOT_WRITTEN
                }
            } finally { slow.cancel() }
            note = SaveNote(file, name, end)
        }
        writing[place] = job
        if (file != null) running[file.source.key] = job
    }

    private suspend fun write(copy: File, place: Uri, begins: () -> Unit) {
        (context.contentResolver.openOutputStream(place, "wt") ?: throw IOException("no place")).use { out ->
            begins()
            copy.inputStream().use { from ->
                val bytes = ByteArray(64 * 1024)
                while (true) { val n = from.read(bytes); if (n < 0) break; currentCoroutineContext().ensureActive(); out.write(bytes, 0, n) }
            }
        }
    }

    /** Half a file is of no use, and neither is the empty one that Android's page has made. One that was there before stays until something was written. */
    private suspend fun discard(place: Uri, begun: Boolean) = withContext(NonCancellable + Dispatchers.IO) {
        try {
            if (begun || context.contentResolver.openInputStream(place)?.use { it.read() } == -1) DocumentsContract.deleteDocument(context.contentResolver, place)
        } catch (_: Exception) { }
    }

    /** The name of the copy, or null when it is not there any more. */
    private fun nameOf(place: Uri): String? = try {
        context.contentResolver.query(place, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
    } catch (_: Exception) { null }

    /** Hands the saved copy, and nothing else, to the app that shows this kind of file. */
    fun open(file: Saveable) {
        val (copy, name) = saved[file.source.key] ?: return
        note = null
        opening?.cancel()
        opening = scope.launch {
            if (withContext(Dispatchers.IO) { nameOf(copy) } == null) { saved.remove(file.source.key); note = SaveNote(file, name, Saving.MOVED); return@launch }
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(copy, file.openAs).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: ActivityNotFoundException) { note = SaveNote(file, name, Saving.NO_APP)
            } catch (_: SecurityException) { note = SaveNote(file, name, Saving.NO_APP) }
        }
    }

    /** [one] was on the screen long enough. */
    fun told(one: SaveNote) { if (note === one) note = null }

    fun clear() {
        (running.values + writing.values).forEach { it.cancel() }; opening?.cancel()
        running.clear(); writing.clear(); saved.clear(); lost.clear()
        note = null; asked = null
    }
}
