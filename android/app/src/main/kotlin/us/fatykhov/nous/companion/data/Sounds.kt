package us.fatykhov.nous.companion.data

import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaDataSource
import android.media.MediaPlayer
import android.provider.Settings
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import java.io.IOException
import java.util.Locale
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitCancellation
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import us.fatykhov.nous.companion.core.Http
import us.fatykhov.nous.companion.core.NoSpeech
import us.fatykhov.nous.companion.core.ReadVoice
import us.fatykhov.nous.companion.core.ReplyReader
import us.fatykhov.nous.companion.core.SpokenPieces
import us.fatykhov.nous.companion.core.pieces

/** An audio file of the chat. It keeps its place while another one plays. */
class Sound internal constructor(internal val source: FileSource, val player: VideoPlayer) {
    /** Why there is nothing to play. */
    var trouble by mutableStateOf<Trouble?>(null); internal set
}

/** The audio files of the chat and the voice that reads a reply, one at a time. Kept here, so that a file plays on while the person scrolls or looks at another screen. On the main thread.
 * [heard] takes an answer that refused something, and [closed] is called when it closes the chat. [spoken] gives the texts of a finished reply. */
class Sounds(
    private val context: Context, private val copies: FileCopies, private val http: OkHttpTransport, private val scope: CoroutineScope,
    private val heard: suspend (Http.Response) -> Unit, private val spoken: (Long) -> List<String>?,
) : ReplyReader {
    private val all = HashMap<String, Sound>()
    /** The one that is loading or open. */
    var now by mutableStateOf<Sound?>(null); private set
    private var job: Job? = null
    /** The id of the reply that is read aloud. */
    override var reading by mutableStateOf<Long?>(null); private set
    override var byItself = false; private set
    /** The reply that could not be read, or not with the chosen voice, and why. */
    var unread by mutableStateOf<Pair<Long, String>?>(null); private set
    private var voice: Job? = null
    /** Once is enough for replies that are read by themselves. */
    private var noVoiceSaid = false
    /** Which voice is chosen on the web; null while that is not known, or where Nous has no such choice. */
    var chosen by mutableStateOf<ReadVoice?>(null); private set
    private var asking: Job? = null
    override val readsRunning get() = chosen?.usable
    /** Whether anything could read a reply, as far as that is known without starting a voice. */
    val canRead get() = chosen?.let { it.usable || installed().isNotEmpty() } == true
    private val sound = context.getSystemService(AudioManager::class.java)

    fun of(source: FileSource): Sound = all.getOrPut(source.key) { Sound(source, VideoPlayer(context, music = true)) }

    fun play(sound: Sound) {
        hush()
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
    fun pause(sound: Sound) { if (now === sound) if (sound.player.state == VideoPlayer.State.READY) sound.player.pause() else stop() }

    /** Something else is to be heard. */
    fun pause() { hush(); now?.let { pause(it) } }

    /** There is no chat any more, so nothing is asked of Nous either. The next one asks for the choice again. */
    fun closed() { hush(); asking?.cancel(); chosen = null }

    /** Asks which voice is chosen. Without an answer the last one stays. */
    fun look() {
        asking?.cancel()
        asking = scope.launch {
            val res = try { http.get("/conversation/voice") } catch (_: IOException) { return@launch }
            if (res.status == 200) chosen = ReadVoice.of(res.body) else {
                if (res.status == 404 || res.status == 405) chosen = null
                heard(res)
            }
        }
    }

    /** What plays already is not interrupted: a sound or a reading here, music of another app, a call. */
    override fun begin(reply: Long, texts: List<String>, running: Boolean) {
        val file = now?.player
        if (chosen == null || !running && texts.isEmpty() || reading != null || file != null && (file.playing || file.state == VideoPlayer.State.WAITING)) return
        if (sound.isMusicActive || sound.mode != AudioManager.MODE_NORMAL) return
        read(reply, texts, running, byItself = true)
    }

    /** Reads [texts], a whole reply, aloud with the chosen voice. What does not come from Nous is read by a voice of this device that works without a network.
     * [running]: Nous still writes the reply, so its texts are not known yet. */
    fun read(reply: Long, texts: List<String>, running: Boolean = false, byItself: Boolean = false) {
        pause()
        unread = null
        this.byItself = byItself
        reading = reply
        lateinit var mine: Job
        val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT).setAudioAttributes(SPEECH)
            .setOnAudioFocusChangeListener { if (it < 0 && it != AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK && voice === mine) hush() }.build()
        mine = scope.launch {
            try {
                val trouble = if (sound.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) NOT_READ.takeIf { !byItself } else {   // before anything is asked for: a call can come meanwhile
                    val left = if (chosen?.name == null) texts else fromNous(reply, texts, running)
                    if (left == null) NOT_READ else if (left.isEmpty()) null else speak(left.flatMap { it.pieces() })
                }
                if (trouble != null && !(byItself && trouble == NO_VOICE && noVoiceSaid)) unread = reply to trouble
                if (trouble == NO_VOICE) noVoiceSaid = true
                reading = null; this@Sounds.byItself = false
            } finally { sound.abandonAudioFocusRequest(focus) }
        }
        voice = mine
    }

    /** Plays what Nous sends, piece by piece. While one is heard, the next three are asked for: a long one can take longer to make than a short one before it lasts. Returns what is left for the voice of this device: nothing after the last piece, null when that cannot be known. */
    private suspend fun fromNous(reply: Long, texts: List<String>, begunEarly: Boolean): List<String>? = coroutineScope {
        var running = begunEarly
        var short = false   // a piece did not come, so what follows it is not needed
        fun piece(n: Int) = async {
            suspend fun ask() = withTimeoutOrNull(if (running || n > 0) 45_000 else 15_000) { try { http.speech(reply, n) } catch (_: IOException) { null } }
            var came = ask()
            while (came != null && came.sound == null && came.running) { delay(1_000); came = ask() }   // Nous has not written it yet
            if (came?.sound == null) short = true
            came
        }
        var at = 0
        var count = -1   // the first one told is right: a piece that was made before the reply ended does not know it
        var why: String? = null   // empty: nothing to say
        var written: Deferred<SpokenPieces?>? = null
        try {
            val ahead = ArrayDeque<Deferred<Speech?>>()
            if (chosen?.usable == true) ahead += piece(0)
            while (true) {
                val came = ahead.removeFirstOrNull()?.await() ?: break
                if (came.refusal != null) {   // it counts only now that it is its turn
                    heard(came.refusal)
                    ensureActive()
                    why = NoSpeech(came.refusal).let { if (it.device) "" else it.why }
                    break
                }
                if (count < 0) count = came.pieces
                running = count < 0
                val played = play(came.sound ?: return@coroutineScope emptyList()) {
                    while (ahead.size < 3 && !short && (running || at + 1 + ahead.size < count)) ahead += piece(at + 1 + ahead.size)
                    if (ahead.isNotEmpty() && !running && written == null) written = async { words(reply) }   // now, because a lost connection is the likeliest reason to need them
                }
                if (!played) break
                at++
                if (!running && at >= count) return@coroutineScope emptyList()
            }
            ahead.forEach { it.cancel() }   // they cost money and would not be heard
            val said = why ?: if (at == 0) "Deepgram is unavailable." else "Deepgram stopped."
            val all = withTimeoutOrNull(5_000) { written?.await() }?.words ?: if (begunEarly) finished(reply) { unread = reply to "$said The device voice reads on when the reply is finished.".trim() } else null
            val rest = all?.drop(at)?.takeIf { at > 0 || begunEarly || it.isNotEmpty() } ?: if (begunEarly) spoken(reply) else texts
            unread = if (said.isEmpty() || rest?.isEmpty() == true) null else reply to "$said Using the device voice."   // all was heard, only the look for one more failed
            rest
        } finally { coroutineContext.cancelChildren() }
    }

    /** All pieces, once Nous has written the reply; [waits] is called while it still writes. Null when it cannot be asked. */
    private suspend fun finished(reply: Long, waits: () -> Unit): List<String>? {
        var missed = 0
        while (missed < 5) {
            val now = words(reply)
            when {
                now == null -> if (spoken(reply) == null) missed++ else return null
                now.running -> { missed = 0; waits() }
                else -> return now.words
            }
            delay(2_000)
        }
        return null
    }

    /** What each piece says, or null. */
    private suspend fun words(reply: Long): SpokenPieces? {
        val res = try { http.get("/conversation/voice/$reply/pieces") } catch (_: IOException) { return null }
        if (res.status == 200) return SpokenPieces.of(res.body)
        heard(res)
        currentCoroutineContext().ensureActive()
        return null
    }

    /** Plays one piece from memory. [begun] is called when it is heard. False when the device cannot play it. */
    private suspend fun play(mp3: ByteArray, begun: () -> Unit): Boolean {
        val ended = CompletableDeferred<Boolean>()
        val player = MediaPlayer()
        try {
            player.setAudioAttributes(SPEECH)
            player.setOnPreparedListener { it.start(); begun() }
            player.setOnCompletionListener { ended.complete(true) }
            player.setOnErrorListener { _, _, _ -> ended.complete(false); true }
            player.setOnInfoListener { _, what, _ -> if (what == MediaPlayer.MEDIA_INFO_AUDIO_NOT_PLAYING) ended.complete(false); false }
            try { player.setDataSource(InMemory(mp3)); player.prepareAsync() } catch (_: Exception) { return false }
            return withTimeoutOrNull(120_000) { ended.await() } == true   // a piece is less than a minute long
        } finally { player.release() }
    }

    private class InMemory(private val bytes: ByteArray) : MediaDataSource() {
        override fun getSize() = bytes.size.toLong()
        override fun readAt(position: Long, buffer: ByteArray, offset: Int, size: Int): Int {
            if (position >= bytes.size) return -1
            val n = minOf(size, bytes.size - position.toInt())
            bytes.copyInto(buffer, offset, position.toInt(), position.toInt() + n)
            return n
        }
        override fun close() {}
    }

    /** Ends the reading. It never goes on by itself. */
    override fun hush() {
        voice?.cancel()
        voice = null
        reading = null
        byItself = false
        unread = null
    }

    private fun installed() = context.packageManager.queryIntentServices(Intent(TextToSpeech.Engine.INTENT_ACTION_TTS_SERVICE), 0).map { it.serviceInfo.packageName }

    /** Every reading has an engine of its own, so what an ended one still reports reaches nobody. Null when all was read. */
    private suspend fun speak(texts: List<String>): String? {
        val installed = installed()
        val chosen = Settings.Secure.getString(context.contentResolver, Settings.Secure.TTS_DEFAULT_SYNTH)
        val names = listOf(null) + installed.filter { it != chosen }   // null: the one chosen in Android's settings
        var started = false
        for (name in names) {
            val engine = start(name, 15_000L / names.size) ?: continue   // the button must not say "Stop" for long while nothing is heard
            started = true
            try { if (engine.takeVoice()) return engine.read(texts) } finally { engine.stop(); engine.shutdown() }
        }
        return if (started || installed.isEmpty()) NO_VOICE else NOT_READ
    }

    private suspend fun start(name: String?, most: Long): TextToSpeech? {
        val ready = CompletableDeferred<Int>()
        lateinit var engine: TextToSpeech
        // One that was given up while it still started connects all the same, and has to be given back then.
        engine = TextToSpeech(context, { if (!ready.complete(it)) engine.shutdown() }, name)
        var works = false
        try { works = withTimeoutOrNull(most) { ready.await() } == TextToSpeech.SUCCESS } finally { ready.cancel(); if (!works) engine.shutdown() }
        return engine.takeIf { works }
    }

    private suspend fun TextToSpeech.read(texts: List<String>): String? {
        val ended = CompletableDeferred<String?>()
        setAudioAttributes(SPEECH)
        setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(id: String?) {}
            override fun onDone(id: String?) { if (id == texts.lastIndex.toString()) ended.complete(null) }
            @Deprecated("Deprecated in Java") override fun onError(id: String?) { ended.complete(NOT_READ) }
        })
        for ((i, text) in texts.withIndex()) if (speak(text, TextToSpeech.QUEUE_ADD, null, i.toString()) != TextToSpeech.SUCCESS) return NOT_READ
        // An engine that dies says nothing. Between two texts it can be silent for a moment, so it is asked twice.
        var silent = false
        while (withTimeoutOrNull(5_000) { ended.join() } == null) if (isSpeaking) silent = false else if (silent) return NOT_READ else silent = true
        return ended.await()
    }

    /** The voice chosen in Android's settings if it fits, or else one that does. One that is not installed is never set, because that would load it. */
    private fun TextToSpeech.takeVoice(): Boolean {
        val all = try { listOfNotNull(defaultVoice) + voices.orEmpty().sortedWith(compareBy({ it.locale != Locale.getDefault() }, { it.name })) } catch (e: RuntimeException) { return false }   // some engines answer with none
        val voice = all.firstOrNull { it.locale.language in ENGLISH && !it.isNetworkConnectionRequired && TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED !in it.features.orEmpty() }
        return voice != null && setVoice(voice) == TextToSpeech.SUCCESS
    }

    /** Gives the player back. The place in the file stays. */
    fun stop() {
        hush()
        job?.cancel()
        now?.player?.close()
        now = null
    }

    fun clear() { stop(); all.clear(); asking?.cancel(); chosen = null }

    private companion object {
        val ENGLISH = setOf("en", "eng")   // some engines name it with three letters
        val SPEECH: AudioAttributes = AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA).setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build()
        const val NO_VOICE = "This device has no English voice installed."
        const val NOT_READ = "This reply could not be read aloud."
    }
}
