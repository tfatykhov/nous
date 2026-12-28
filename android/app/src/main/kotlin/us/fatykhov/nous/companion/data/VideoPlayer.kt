package us.fatykhov.nous.companion.data

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.view.Surface
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import us.fatykhov.nous.companion.core.Sight
import java.io.File

/** Pictures of what Nous saw, one at a time over the whole screen: [kept] ones, or those of a [reply] as they come. */
class Seeing(val reply: Long, val kept: List<Sight>? = null) {
    /** Null is the newest one, also when another comes. */
    var at by mutableStateOf(if (kept == null) null else 0)
}

/** The [reply] whose steps stand open, one at a time. [past]: it is read in an earlier conversation. [step]: the one to be brought into view, until it is. */
data class Details(val reply: Long, val past: Boolean = false, val step: Int? = null)

/** What covers the screen. [player] is null for a picture. [still] stands in its place until the video does. */
class Viewing(val file: Saveable, val description: String, val player: VideoPlayer? = null, val still: FileSource? = null)

/** A file that is read: words, a table, a web page or a PDF. */
class Reading(val file: Saveable)

/** A video in the player of YouTube or Vimeo, over the whole screen. */
class Watching(val page: CardMedia.Page, val title: String)

/**
 * Android's own player on a file that is there. Its calls fail in any state it does not expect, so each one is caught. On the main
 * thread. After [close] it can be opened again and stands where it was, paused. [music]: it plays a sound without a picture.
 */
class VideoPlayer(context: Context, private val music: Boolean = false) {
    enum class State { WAITING, READY, BROKEN }
    var state by mutableStateOf(State.WAITING); private set
    var playing by mutableStateOf(false); private set
    /** In milliseconds. */
    var position by mutableIntStateOf(0); private set
    var length by mutableIntStateOf(0); private set
    var width by mutableIntStateOf(0); private set
    var height by mutableIntStateOf(0); private set

    private var player: MediaPlayer? = null
    private var surface: Surface? = null
    /** It begins by itself once it is open, because the person has just pressed Play. */
    var begin = true
    private val sound = context.getSystemService(AudioManager::class.java)
    private val film = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA).setContentType(if (music) AudioAttributes.CONTENT_TYPE_MUSIC else AudioAttributes.CONTENT_TYPE_MOVIE).build()
    /** Music pauses while a video plays, and the video for a call. */
    private val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT).setAudioAttributes(film)
        .setOnAudioFocusChangeListener { if (it < 0 && it != AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK) pause() }.build()

    fun open(file: File) {
        close()
        state = State.WAITING   // also after a broken one, which has no player left to close
        val p = MediaPlayer()
        player = p
        p.setOnPreparedListener {
            length = p.duration.coerceAtLeast(0)
            state = State.READY
            attempt { p.seekTo(position.toLong(), MediaPlayer.SEEK_CLOSEST) }   // also shows the picture there
            if (begin) play()
        }
        p.setOnVideoSizeChangedListener { _, w, h -> width = w; height = h }
        p.setOnCompletionListener { pause(); position = length }
        p.setOnErrorListener { _, _, _ -> broken(); true }
        p.setOnInfoListener { _, what, _ -> if (what == MediaPlayer.MEDIA_INFO_VIDEO_NOT_PLAYING || music && what == MediaPlayer.MEDIA_INFO_AUDIO_NOT_PLAYING) broken(); false }
        try {
            p.setAudioAttributes(film)
            file.inputStream().use { p.setDataSource(it.fd) }
            surface?.let(p::setSurface)
            p.prepareAsync()
        } catch (_: Exception) { broken() }
    }

    fun play() {
        if (state != State.READY || playing) return
        if (sound.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) return
        if (position >= length) seek(0)
        attempt { player?.start(); playing = true }
    }

    fun pause() {
        begin = false
        if (playing) attempt { player?.pause() }
        tell()
        playing = false
        sound.abandonAudioFocusRequest(focus)
    }

    /** Before it is ready, a call would break it: then it goes there by itself once it is. */
    fun seek(to: Int) {
        position = to.coerceIn(0, length)
        if (state == State.READY) attempt { player?.seekTo(position.toLong(), MediaPlayer.SEEK_CLOSEST) }
    }

    /** Reads the position while it plays. */
    fun tell() { if (playing) attempt { player?.let { position = it.currentPosition.coerceIn(0, length) } } }

    fun show(on: Surface?) {
        surface = on
        attempt { player?.setSurface(on) }
    }

    fun close() {
        val p = player ?: return
        val again = begin && state == State.WAITING   // it had not begun yet
        pause()
        begin = again
        player = null
        state = State.WAITING
        p.setOnPreparedListener(null); p.setOnVideoSizeChangedListener(null); p.setOnCompletionListener(null); p.setOnErrorListener(null); p.setOnInfoListener(null)
        attempt(p::release)
    }

    private fun broken() { close(); state = State.BROKEN }

    private inline fun attempt(call: () -> Unit) { try { call() } catch (_: RuntimeException) {} }
}
