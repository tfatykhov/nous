package us.fatykhov.nous.companion.data

import android.content.Context
import android.content.SharedPreferences
import android.net.Uri
import java.io.File

/**
 * Where the things of one person are on this device: files, cache, key and notifications. The first person has no [id]: theirs stay
 * where they were while the app knew one person only, so an update moves nothing.
 */
class Home(context: Context, val id: String = "") {
    val context: Context = context.applicationContext
    /** Never in a backup or a device transfer. */
    val files: File = if (id.isEmpty()) this.context.noBackupFilesDir else File(all(this.context), id)
    val cache: File = if (id.isEmpty()) this.context.cacheDir else File(this.context.cacheDir, "$FOLDER/$id")
    /** The name of their key in the Android Keystore. */
    val key = if (id.isEmpty()) "nous_device_token_v1" else "nous_device_token_v1_$id"
    /** What is handed to other apps, and all that was looked at. */
    val copies get() = File(cache, "chat-files")

    fun preferences(name: String): SharedPreferences = context.getSharedPreferences(named(name), Context.MODE_PRIVATE)
    private fun named(name: String) = if (id.isEmpty()) name else "$name-$id"

    /** The tag of a notification of theirs: the same card can exist for two people. */
    fun tag(of: String) = if (id.isEmpty()) of else "$id/$of"
    /** What stands behind [tag], or null when it is another person's. */
    fun tagged(tag: String?): String? = when {
        tag == null -> null
        id.isNotEmpty() -> tag.takeIf { it.startsWith("$id/") }?.substringAfter('/')
        else -> tag.takeIf { !OTHERS.containsMatchIn(it) }
    }

    /**
     * What a notification of theirs opens. The browser is offered only "connect", see the manifest, but on an older Android another app
     * can send this too. It only changes what is on the screen, and the screen lock comes before it.
     */
    fun address(path: String): Uri = Uri.parse("nouscompanion://$path").buildUpon().apply { if (id.isNotEmpty()) appendQueryParameter(PERSON, id) }.build()

    /** All that is left once the pairing has ended. The files last: while they are there, the next start of the app does this again. */
    fun delete() {
        for (name in PREFERENCES) if (id.isEmpty()) preferences(name).edit().clear().apply() else context.deleteSharedPreferences(named(name))
        if (id.isEmpty()) return   // the rest is deleted one by one, as before
        KeystoreSecretBox(key).reset()
        cache.deleteRecursively()
        files.deleteRecursively()
    }

    companion object {
        const val PERSON = "p"
        private const val FOLDER = "people"
        const val TOMBSTONES = "tombstones"
        const val REPLIES = "reply_alerts"
        const val SAVES = "saves"
        private val PREFERENCES = listOf(TOMBSTONES, REPLIES, SAVES)
        private val ID = Regex("p[0-9]{1,18}")
        private val OTHERS = Regex("^p[0-9]{1,18}/")
        private fun all(context: Context) = File(context.noBackupFilesDir, FOLDER)

        /** [id] comes from an address or a file name. */
        fun of(context: Context, id: String?): Home? = if (id.isNullOrEmpty()) Home(context) else if (ID.matches(id)) Home(context, id) else null

        /** Everybody but the first, in the order in which they came. */
        fun others(context: Context): List<Home> = all(context).list().orEmpty().filter(ID::matches).sortedBy { it.drop(1).toLong() }.map { Home(context, it) }

        /** For one more person. An id is never used again, or an old notification would lead to somebody else. */
        fun new(context: Context): Home {
            var n = System.currentTimeMillis()
            while (File(all(context), "p$n").exists()) n++
            return Home(context, "p$n").also { it.files.mkdirs() }
        }
    }
}
