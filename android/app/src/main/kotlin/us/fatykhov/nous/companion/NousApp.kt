package us.fatykhov.nous.companion

import android.app.Application
import android.content.Context
import android.os.Build
import us.fatykhov.nous.companion.data.AppGraph

/** The version as the build names it. */
fun Context.appVersion(): String? = runCatching { packageManager.getPackageInfo(packageName, 0).versionName }.getOrNull()

class NousApp : Application() {
    lateinit var graph: AppGraph
        private set

    override fun onCreate() {
        super.onCreate()
        // First, so that it also sees a crash of what follows.
        recordCrashes(lastCrash(this), "${appVersion()} Android ${Build.VERSION.SDK_INT} ${Build.MODEL}")
        graph = AppGraph(this)
        // Firebase is initialised here, before any service can run (spec §6.2) —
        // only when valid cached options exist; otherwise push stays off.
        graph.push.initialiseIfConfigured()
        graph.lifecycle.install()
    }
}
