package us.fatykhov.nous.companion.data

import android.content.ContentProvider
import android.content.ContentValues
import android.database.Cursor
import android.database.MatrixCursor
import android.net.Uri
import android.os.ParcelFileDescriptor
import android.provider.OpenableColumns
import java.io.File
import java.io.FileNotFoundException

/**
 * Lets another app read the one copy that the person handed to it, and nothing else: Android asks for the right to each address,
 * and only [Downloads] gives it, for reading. The copies have no names of their own, so the address ends with the name of the file.
 */
class SharedFiles : ContentProvider() {
    override fun onCreate() = true
    override fun getType(uri: Uri): String? = uri.getQueryParameter(TYPE)

    private fun copy(uri: Uri): File {
        val key = uri.pathSegments.firstOrNull()?.takeIf(KEY::matches)
        return key?.let { Home.of(context!!, uri.getQueryParameter(Home.PERSON)) }?.let { File(it.copies, key) }?.takeIf { it.isFile } ?: throw FileNotFoundException("no such copy")
    }

    override fun openFile(uri: Uri, mode: String): ParcelFileDescriptor =
        if (mode == "r") ParcelFileDescriptor.open(copy(uri), ParcelFileDescriptor.MODE_READ_ONLY) else throw FileNotFoundException("only to read")

    override fun query(uri: Uri, projection: Array<String>?, selection: String?, args: Array<String>?, order: String?): Cursor {
        val told = linkedMapOf<String, Any?>(OpenableColumns.DISPLAY_NAME to uri.lastPathSegment, OpenableColumns.SIZE to try { copy(uri).length() } catch (_: FileNotFoundException) { null })
        val asked = projection?.filter { it in told } ?: told.keys.toList()
        return MatrixCursor(asked.toTypedArray(), 1).apply { addRow(asked.map(told::get)) }
    }

    override fun insert(uri: Uri, values: ContentValues?): Uri? = null
    override fun update(uri: Uri, values: ContentValues?, selection: String?, args: Array<String>?) = 0
    override fun delete(uri: Uri, selection: String?, args: Array<String>?) = 0

    companion object {
        private const val TYPE = "type"
        private val KEY = Regex("[A-Za-z0-9_-]+")
        fun uriOf(home: Home, copy: File, name: String, type: String): Uri =
            Uri.Builder().scheme("content").authority("${home.context.packageName}.files").appendPath(copy.name).appendPath(name.replace('/', '_').ifEmpty { "file" }).appendQueryParameter(TYPE, type)
                .apply { if (home.id.isNotEmpty()) appendQueryParameter(Home.PERSON, home.id) }.build()
    }
}
