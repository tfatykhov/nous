package us.fatykhov.nous.companion

import android.content.Intent
import android.net.Uri
import android.widget.Toast
import androidx.compose.runtime.snapshotFlow
import androidx.core.content.IntentCompat
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.open

internal fun isShare(intent: Intent?) = intent?.action == Intent.ACTION_SEND || intent?.action == Intent.ACTION_SEND_MULTIPLE

/** What another app shares goes into the message field. No message is sent before a press on Send. */
internal fun takeShared(graph: AppGraph, intent: Intent) {
    if (!isShare(intent) || intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0) return   // from the list of recent apps the old one comes again
    val files = if (intent.action == Intent.ACTION_SEND) listOfNotNull(IntentCompat.getParcelableExtra(intent, Intent.EXTRA_STREAM, Uri::class.java))
        else IntentCompat.getParcelableArrayListExtra(intent, Intent.EXTRA_STREAM, Uri::class.java).orEmpty()
    val words = intent.getCharSequenceExtra(Intent.EXTRA_TEXT)?.toString().orEmpty()
    graph.mainScope.launch {
        // An app that was just started does not know yet whether there is a chat.
        if (graph.tokenSent()) withTimeoutOrNull(5_000) { snapshotFlow { graph.chat.state }.first { it != ChatState.LOADING } }
        val no = when {
            !graph.tokenSent() -> "Nothing was attached. Pair this device with Nous first."
            !graph.chat.state.open -> "Nothing was attached. This device has no chat with Nous at the moment."
            else -> null
        }
        if (no != null) { Toast.makeText(graph.appContext, no, Toast.LENGTH_LONG).show(); return@launch }
        graph.uploads.add(files)
        if (words.isNotBlank()) graph.chat.run { draft = if (draft.isBlank()) words else "$draft\n$words" }
    }
}
