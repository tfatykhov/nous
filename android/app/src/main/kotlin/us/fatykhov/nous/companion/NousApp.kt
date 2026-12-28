package us.fatykhov.nous.companion

import android.app.Application
import android.content.Context
import android.os.Build
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.data.People
import java.io.File

/** The version as the build names it. */
fun Context.appVersion(): String? = runCatching { packageManager.getPackageInfo(packageName, 0).versionName }.getOrNull()

class NousApp : Application() {
    lateinit var people: People
        private set
    /** The person on the screen. */
    val graph: AppGraph get() = people.shown

    override fun onCreate() {
        super.onCreate()
        // First, so that it also sees a crash of what follows.
        recordCrashes({ lastCrash(if (::people.isInitialized) people.shown.home else Home(this)) }, "${appVersion()} Android ${Build.VERSION.SDK_INT} ${Build.MODEL}")
        // What the player of a video site still kept after its visit. Android has its files open until the app ends.
        for (left in listOf(File(dataDir, "app_webview"), File(cacheDir, "WebView"))) left.deleteRecursively()
        people = People(this)
        // Firebase is initialised here, before any service can run (spec §6.2) —
        // only when valid cached options exist; otherwise push stays off.
        people.install()
    }
}
