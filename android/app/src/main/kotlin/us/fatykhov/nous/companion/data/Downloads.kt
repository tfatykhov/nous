package us.fatykhov.nous.companion.data

import android.content.Intent
import android.content.ActivityNotFoundException
import android.content.ComponentName
import android.content.pm.PackageManager
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import android.system.ErrnoException
import android.system.OsConstants
import android.webkit.MimeTypeMap
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.CoroutineStart
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import us.fatykhov.nous.companion.MainActivity
import us.fatykhov.nous.companion.core.FileView
import java.io.File
import java.io.IOException

/** A file that can be opened, saved and handed on. [said] is what its server says it is, which can be nothing. */
class Saveable(val source: FileSource, val name: String, said: String, val view: FileView = FileView.of(name, said)) {
    /** For Android's page, which puts another ending behind a name that does not go with the type. */
    val type: String = said.takeUnless { FileView.vague(it) || it == "text/plain" } ?: FileView.typeOf(name)
        ?: MimeTypeMap.getSingleton().getMimeTypeFromExtension(name.substringAfterLast('.', "").lowercase()) ?: UNKNOWN
    /** For another app. */
    val openAs: String get() = if (type != UNKNOWN) type else if (view.isText) "text/plain" else if (view == FileView.PICTURE) "image/*" else type

    private companion object { const val UNKNOWN = "application/octet-stream" }
}

/** What became of a file that is saved, or handed to another app. */
enum class Saving { RUNNING, SAVED, NOT_LOADED, GONE, NOT_HERE, NO_ROOM, NOT_WRITTEN, INTERRUPTED, NO_APP }

/** For the message at the lower edge. [name] is the one the copy got on Android's page. [file] is null when the app was ended in between. [again]: it was not to be saved but handed on, and this tries that once more. */
class SaveNote(val file: Saveable?, val name: String, val what: Saving, val again: (() -> Unit)? = null)

/** Saves copies where the person says, on [scope], so that it goes on when the row is scrolled away. What was saved stays when the pairing ends. */
class Downloads(private val home: Home, private val copies: FileCopies, private val scope: CoroutineScope) {
    private val context = home.context
    private val lost = mutableStateMapOf<String, Boolean>()
    private val running = HashMap<String, Job>()
    private val writing = HashMap<Uri, Job>()
    private var opening: Job? = null

    var note by mutableStateOf<SaveNote?>(null); private set
    /** Android's page is wanted for it, or open. */
    var asked by mutableStateOf<Saveable?>(null); private set
    private var open = false
    private val unfinished = Unfinished(home)

    /** What the app was ended with goes: half a file, or the empty one that Android's page had made. Not before the app is on the screen: an alert can start it too, and nobody would see the message. */
    private val tidied = scope.launch(start = CoroutineStart.LAZY) {
        for ((place, length) in withContext(Dispatchers.IO) { unfinished.all() }) {
            val name = withContext(Dispatchers.IO) { nameOf(place) }.orEmpty()
            // Once writing had begun only what is shorter than the whole goes: the app can also have ended right after the last byte.
            val removed = if (length == null) discard(place, begun = false) else withContext(Dispatchers.IO) { shorter(place, length) } && discard(place, begun = true)
            withContext(Dispatchers.IO) { unfinished.end(place) }
            if (removed) note = SaveNote(null, name, Saving.INTERRUPTED)
        }
    }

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
    fun back() { if (open) { open = false; asked = null }; tidied.start() }

    /** The answer of Android's page: an empty file at the [place] that was chosen, or null. */
    fun chosen(place: Uri?) {
        val file = asked
        open = false; asked = null
        if (place == null) return
        val before = writing[place]
        val job = scope.launch {
            tidied.join()
            if (file == null) { val name = withContext(Dispatchers.IO) { nameOf(place) }.orEmpty(); discard(place, begun = false); note = SaveNote(null, name, Saving.INTERRUPTED); return@launch }
            var name = file.name
            val slow = launch { delay(500); note = SaveNote(file, name, Saving.RUNNING) }
            var begun = false
            val end = try {
                before?.join()   // of two for one place the later one stays
                withContext(Dispatchers.IO) { unfinished.begin(place) }
                name = withContext(Dispatchers.IO) { nameOf(place) } ?: name
                copies.use(file.source) { copy -> withContext(Dispatchers.IO) { write(copy, place) { begun = true; unfinished.writes(place, copy.length()) } } }
                Saving.SAVED
            } catch (e: Exception) {
                discard(place, begun)
                if (e is CancellationException) throw e   // the pairing has ended
                when {
                    e is FileTrouble -> notCome(file, e)
                    (e.cause as? ErrnoException)?.errno == OsConstants.ENOSPC -> Saving.NO_ROOM
                    else -> Saving.NOT_WRITTEN
                }
            } finally { slow.cancel(); withContext(NonCancellable + Dispatchers.IO) { unfinished.end(place) } }
            note = SaveNote(file, name, end)
        }
        writing[place] = job
        if (file != null) running[file.source.key] = job
    }

    private fun notCome(file: Saveable, e: FileTrouble) = when (e.trouble) {
        Trouble.GONE -> { lost[file.source.key] = true; Saving.GONE }
        Trouble.NO_ROOM -> Saving.NO_ROOM; Trouble.NOT_HERE -> Saving.NOT_HERE; Trouble.LOST -> Saving.NOT_LOADED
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
    private suspend fun discard(place: Uri, begun: Boolean): Boolean = withContext(NonCancellable + Dispatchers.IO) {
        try {
            if (begun || context.contentResolver.openInputStream(place)?.use { it.read() } == -1) { DocumentsContract.deleteDocument(context.contentResolver, place); true } else false
        } catch (_: Exception) { false }
    }

    /** What cannot be read is not called shorter. */
    private fun shorter(place: Uri, length: Long): Boolean = try {
        context.contentResolver.openInputStream(place)?.use { from ->
            val bytes = ByteArray(64 * 1024); var read = 0L
            while (read < length) { val n = from.read(bytes); if (n < 0) break; read += n }
            read < length
        } == true
    } catch (_: Exception) { false }

    /** The name of the copy, or null when it is not there any more. */
    private fun nameOf(place: Uri): String? = try {
        context.contentResolver.query(place, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { if (it.moveToFirst()) it.getString(0) else null }
    } catch (_: Exception) { null }

    /** Android's list of the apps that can open it, each time anew: none is ever taken silently. */
    fun openWith(file: Saveable): Unit = hand(file, { openWith(file) }) { copy ->
        listOfNotNull(file.openAs, "text/plain".takeIf { file.view.isText }).map { Intent(Intent.ACTION_VIEW).setDataAndType(copy(it), it).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION) }
            .firstOrNull { context.packageManager.queryIntentActivities(it, PackageManager.MATCH_DEFAULT_ONLY).isNotEmpty() }
            ?.let { Intent.createChooser(it, "Open with").putExtra(Intent.EXTRA_AUTO_LAUNCH_SINGLE_CHOICE, false) }
    }

    fun share(file: Saveable): Unit = hand(file, { share(file) }) { copy ->
        Intent.createChooser(Intent(Intent.ACTION_SEND).setType(file.openAs).putExtra(Intent.EXTRA_STREAM, copy(file.openAs)).addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION), null)
            .putExtra(Intent.EXTRA_EXCLUDE_COMPONENTS, arrayOf(ComponentName(context, MainActivity::class.java))).putExtra(Intent.EXTRA_AUTO_LAUNCH_SINGLE_CHOICE, false)   // not from Nous to Nous
    }

    /** Hands over the app's own copy, fetched first when there is none. [page] says how, or null when no app can take it. */
    private fun hand(file: Saveable, again: () -> Unit, page: (copy: (String) -> Uri) -> Intent?) {
        opening?.cancel()
        opening = scope.launch {
            val slow = launch { delay(500); note = SaveNote(file, file.name, Saving.RUNNING, again) }
            val end = try {
                copies.use(file.source) { copy ->
                    val asked = withContext(Dispatchers.IO) { page { SharedFiles.uriOf(home, copy, file.name, it) } }
                    if (asked == null) Saving.NO_APP else { context.startActivity(asked.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); null }
                }
            } catch (e: FileTrouble) { notCome(file, e) } catch (_: ActivityNotFoundException) { Saving.NO_APP } finally { slow.cancel() }
            if (end != null) note = SaveNote(file, file.name, end, again) else if (note?.again != null) note = null   // not that of a save that goes on
        }
    }

    /** [one] was on the screen long enough. */
    fun told(one: SaveNote) { if (note === one) note = null }

    /** Another person comes to the screen: no list of apps opens over theirs. What is being saved is saved. */
    fun leave() { opening?.cancel() }

    fun clear() {
        (running.values + writing.values).forEach { it.cancel() }; opening?.cancel()
        running.clear(); writing.clear(); lost.clear()
        note = null; asked = null
    }
}

/** The places that files are being saved to, kept over the end of the app. Asked on a background thread: it is written before the work goes on. */
private class Unfinished(home: Home) {
    private val context = home.context
    private val file by lazy { home.preferences(Home.SAVES) }
    private val both = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION

    /** Each with the length of the whole file once writing had begun, else null. */
    fun all(): Map<Uri, Long?> = file.all.entries.associate { Uri.parse(it.key) to (it.value as? Long)?.takeIf { n -> n >= 0 } }
    fun begin(place: Uri) {
        file.edit().putLong(place.toString(), -1).commit()
        // Else the right to the place ends with the app, and nothing could be removed.
        try { context.contentResolver.takePersistableUriPermission(place, both) } catch (_: SecurityException) { }
    }
    fun writes(place: Uri, length: Long) { file.edit().putLong(place.toString(), length).commit() }
    fun end(place: Uri) {
        file.edit().remove(place.toString()).commit()
        try { context.contentResolver.releasePersistableUriPermission(place, both) } catch (_: SecurityException) { }
    }
}
