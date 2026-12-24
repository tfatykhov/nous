package us.fatykhov.nous.companion.data

import android.content.Context
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.launch

/** An audio file of the chat. It keeps its place while another one plays. */
class Sound internal constructor(internal val source: FileSource, val player: VideoPlayer) {
    /** Why there is nothing to play. */
    var trouble by mutableStateOf<Trouble?>(null); internal set
}

/** The audio files of the chat, one at a time. Kept here, so that one plays on while the person scrolls or looks at another screen. On the main thread. */
class Sounds(private val context: Context, private val copies: FileCopies, private val scope: CoroutineScope) {
    private val all = HashMap<String, Sound>()
    /** The one that is loading or open. */
    var now by mutableStateOf<Sound?>(null); private set
    private var job: Job? = null

    fun of(source: FileSource): Sound = all.getOrPut(source.key) { Sound(source, VideoPlayer(context, music = true)) }

    fun play(sound: Sound) {
        if (now === sound && sound.player.state == VideoPlayer.State.READY) return sound.player.play()
        stop()
        sound.trouble = null
        sound.player.begin = true
        now = sound
        val before = job
        job = scope.launch {
            before?.cancelAndJoin()   // its end closes its player, which can be the same one
            try {
                copies.use(sound.source) { copy -> try { sound.player.open(copy); awaitCancellation() } finally { sound.player.close() } }
            } catch (e: FileTrouble) { sound.trouble = e.trouble; now = null }
        }
    }

    /** One that is still loading does not begin later. */
    fun pause(sound: Sound? = now) { if (sound != null && now === sound) if (sound.player.state == VideoPlayer.State.READY) sound.player.pause() else stop() }

    /** Gives the player back. The place in the file stays. */
    fun stop() {
        job?.cancel()
        now?.player?.close()
        now = null
    }

    fun clear() { stop(); all.clear() }
}
