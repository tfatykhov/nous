package us.fatykhov.nous.companion

import android.content.Intent
import android.content.pm.ApplicationInfo
import android.content.pm.ResolveInfo
import android.content.pm.ServiceInfo
import android.media.AudioManager
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.Voice
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import java.util.Locale
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowTextToSpeech
import us.fatykhov.nous.companion.data.AppGraph

/** The voice that reads a reply: which one, what ends it, and that an ended one changes nothing. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
class ReadAloudTest {
    private val graph = AppGraph(ApplicationProvider.getApplicationContext(), FakeBox())
    private val sounds = graph.sounds
    private val main = shadowOf(Looper.getMainLooper())
    private fun voice(name: String, language: String, network: Boolean = false, vararg features: String) =
        Voice(name, Locale(language), Voice.QUALITY_NORMAL, Voice.LATENCY_NORMAL, network, features.toSet())
    private fun english() = ShadowTextToSpeech.addVoice(voice("mine", "eng"))   // as some engines name it
    private val engine get() = shadowOf(ShadowTextToSpeech.getLastTextToSpeechInstance())

    private fun begin(reply: Long = 1, vararg texts: String = arrayOf("Saturday", "The market is open.")) { sounds.read(reply, texts.toList()); main.idle() }
    /** Up to the moment when the first word is said. */
    private fun speaks() { engine.onInitListener.onInit(TextToSpeech.SUCCESS); while (engine.spokenTextList.isEmpty()) main.runOneTask() }

    @Test fun a_reply_is_read_in_order_by_an_english_voice_that_needs_no_network() {
        ShadowTextToSpeech.addVoice(voice("a", "en", network = true))
        ShadowTextToSpeech.addVoice(voice("b", "en", false, TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED))
        ShadowTextToSpeech.addVoice(voice("c", "de"))
        english()
        begin()
        assertEquals(1L, sounds.reading)
        speaks()
        assertEquals("mine", engine.currentVoice.name)
        assertEquals(listOf("Saturday", "The market is open."), engine.spokenTextList)
        main.idle()
        assertNull("the button reads again", sounds.reading); assertNull(sounds.unread)
        assertTrue(engine.isShutdown)
    }

    @Test fun without_such_a_voice_it_says_so_and_nothing_is_heard() {
        ShadowTextToSpeech.addVoice(voice("a", "en", network = true))
        ShadowTextToSpeech.addVoice(voice("b", "en", false, TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED))
        begin()
        engine.onInitListener.onInit(TextToSpeech.SUCCESS); main.idle()
        assertEquals(1L to "This device has no English voice installed.", sounds.unread)
        assertNull(sounds.reading); assertNull(engine.currentVoice); assertEquals(emptyList<String>(), engine.spokenTextList)
        begin()   // and with no engine at all
        assertNull("another press asks again", sounds.unread)
        engine.onInitListener.onInit(TextToSpeech.ERROR); main.idle()
        assertEquals(1L to "This device has no English voice installed.", sounds.unread)
    }

    @Test fun the_other_engines_are_asked_when_the_first_does_not_start_or_has_no_voice() {
        val there = ResolveInfo().apply { serviceInfo = ServiceInfo().apply { packageName = "example.tts"; name = "Voice"; applicationInfo = ApplicationInfo() } }
        @Suppress("DEPRECATION") shadowOf(graph.appContext.packageManager).addResolveInfoForIntent(Intent(TextToSpeech.Engine.INTENT_ACTION_TTS_SERVICE), there)
        begin()
        engine.onInitListener.onInit(TextToSpeech.ERROR); main.idle()
        assertEquals("the installed one is asked by its name too", 1L, sounds.reading)
        engine.onInitListener.onInit(TextToSpeech.ERROR); main.idle()
        assertEquals(1L to "This reply could not be read aloud.", sounds.unread)
        // One without such a voice hands over to the next.
        begin()
        val first = engine
        first.onInitListener.onInit(TextToSpeech.SUCCESS); main.idle()
        assertTrue(first.isShutdown); assertEquals(1L, sounds.reading)
        english(); speaks()
        assertEquals("mine", engine.currentVoice.name); assertNull(first.currentVoice)
        main.idle(); assertNull(sounds.reading); assertNull(sounds.unread)
    }

    @Test fun an_error_of_the_voice_ends_it_with_one_sentence() {
        english(); begin(); speaks()
        @Suppress("DEPRECATION") engine.utteranceProgressListener.onError("0"); main.idle()
        assertNull(sounds.reading); assertEquals(1L to "This reply could not be read aloud.", sounds.unread)
    }

    @Test fun an_engine_that_falls_silent_does_not_leave_the_button_on_stop() {
        english(); begin(); speaks()
        ShadowTextToSpeech.getLastTextToSpeechInstance().setOnUtteranceProgressListener(null)   // so it reports nothing any more
        main.idleFor(java.time.Duration.ofSeconds(4)); assertEquals("not at once", 1L, sounds.reading)
        main.idleFor(java.time.Duration.ofSeconds(8))
        assertNull(sounds.reading); assertEquals(1L to "This reply could not be read aloud.", sounds.unread)
        assertTrue(engine.isShutdown)
        begin(2); main.idleFor(java.time.Duration.ofSeconds(16))
        assertNull("nor one that never starts", sounds.reading); assertEquals(2L, sounds.unread?.first)
    }

    @Test fun another_reply_ends_the_first_whose_late_word_changes_nothing() {
        english(); begin(1); speaks()
        val first = engine
        begin(2)
        assertEquals(2L, sounds.reading); assertTrue(first.isStopped && first.isShutdown)
        first.utteranceProgressListener.onDone("1")
        @Suppress("DEPRECATION") first.utteranceProgressListener.onError("0"); main.idle()
        assertEquals(2L, sounds.reading); assertNull(sounds.unread)
    }

    @Test fun it_ends_with_the_app_the_chat_a_call_and_another_sound_and_does_not_go_on() {
        english()
        val audio = shadowOf(graph.appContext.getSystemService(AudioManager::class.java))
        fun heard(change: Int) {
            val focus = audio.lastAudioFocusRequest.audioFocusRequest
            (focus.javaClass.getMethod("getOnAudioFocusChangeListener").invoke(focus) as AudioManager.OnAudioFocusChangeListener).onAudioFocusChange(change)
        }
        for (end in listOf<() -> Unit>(
            { graph.lifecycle.onStop(ProcessLifecycleOwner.get()) }, { graph.chat.forget() }, { sounds.pause() }, { sounds.clear() }, { heard(AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) },
        )) {
            begin(); speaks()
            assertEquals(1L, sounds.reading)
            end(); main.idle()
            assertNull(sounds.reading); assertNull(sounds.unread); assertTrue(engine.isStopped && engine.isShutdown)
        }
        begin(); speaks()
        heard(AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK)
        assertFalse("a short sound of another app does not end it", engine.isShutdown)
        assertEquals(1L, sounds.reading)
    }
}
