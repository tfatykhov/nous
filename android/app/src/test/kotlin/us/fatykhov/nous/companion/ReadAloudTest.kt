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
import java.net.InetAddress
import java.util.Locale
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.CountDownLatch
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import mockwebserver3.SocketEffect
import okio.Buffer
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.shadows.ShadowAudioManager
import org.robolectric.shadows.ShadowMediaPlayer
import org.robolectric.shadows.ShadowTextToSpeech
import us.fatykhov.nous.companion.ui.open
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Paired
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
    private val ShadowAudioManager.AudioFocusRequest.heardBy get() = audioFocusRequest.let { it.javaClass.getMethod("getOnAudioFocusChangeListener").invoke(it) as AudioManager.OnAudioFocusChangeListener }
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
            audio.lastAudioFocusRequest.heardBy.onAudioFocusChange(change)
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

    // A voice from Nous.

    private val asked = CopyOnWriteArrayList<String>()
    /** What Nous answers to the request for a piece; null: with sound. */
    private var piece: (Int) -> MockResponse? = { null }
    private var choice = """{"provider":"deepgram","voice":"v","usable":true,"voices":[{"id":"v","name":"Vera"}]}"""
    private var written = answer(200, """{"pieces":["One.","Two.","Three."]}""")
    private var players = 0
    private var talk = "[]"
    private var late = 0L
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val body = request.body?.utf8().orEmpty()
                asked += "${request.method} ${request.url.encodedPath}$body"
                return when (request.url.encodedPath) {
                    "/conversation/voice" -> if (request.method == "GET") answer(200, choice).newBuilder().headersDelay(late, java.util.concurrent.TimeUnit.MILLISECONDS).build() else {
                        assertTrue(body, Regex("""\{"reply_id":[12],"piece":\d\}""").matches(body))
                        piece(body.substringAfterLast(":").dropLast(1).toInt()) ?: MockResponse.Builder().code(200).addHeader("X-Voice-Pieces", "3").body(Buffer().write(ByteArray(500))).onResponseEnd(SocketEffect.ShutdownConnection).build()   // and hangs up
                    }
                    "/conversation/voice/1/pieces" -> written
                    else -> answer(200, """{"rev":"1","reset":false,"more":false,"messages":$talk}""")
                }
            }
        }
    }
    @After fun close() { sounds.clear(); server.close() }
    private fun answer(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun refusal(code: Int, name: String) = answer(code, """{"error":{"code":"$name","message":"A sentence."}}""")
    private fun until(what: String, step: Long = 0, true_: () -> Boolean) {
        val end = System.currentTimeMillis() + 10_000
        while (!true_()) { assertTrue("$what: $asked, ${sounds.reading} ${sounds.unread} ${graph.chat.state}", System.currentTimeMillis() < end); main.idleFor(java.time.Duration.ofMillis(step)); Thread.sleep(5) }
    }
    private val posts get() = asked.filter { it.startsWith("POST") }.map { it.substringAfterLast(":").dropLast(1).toInt() }
    /** Each piece lasts a second. The voice of the device is there too. */
    private fun chosen() {
        english()
        ShadowMediaPlayer.setMediaInfoProvider { players++; ShadowMediaPlayer.MediaInfo(1_000, 0) }
        server.start(InetAddress.getByName("127.0.0.1"), 0)
        graph.settings.baseUrl = "http://localhost:${server.port}"
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), graph.settings.baseUrl))
        graph.chat.onScreen(true); until("the chat") { graph.chat.state == ChatState.LIVE }; graph.chat.onScreen(false); asked.clear()
        sounds.look(); until("the choice") { sounds.chosen != null }
    }
    private val byDevice get() = if (ShadowTextToSpeech.getLastTextToSpeechInstance() == null) emptyList() else engine.spokenTextList

    @Test fun a_chosen_voice_reads_the_pieces_in_order() {
        chosen()
        assertEquals("Vera", sounds.chosen?.name)
        begin()
        until("the first is asked for") { posts.isNotEmpty() }; assertEquals("the others only once it plays", listOf(0), posts)
        until("the first plays") { players == 1 && posts.size == 3 }
        assertEquals("the press did not ask again which voice", 1, asked.count { it == "GET /conversation/voice" })
        until("the second plays", 100) { players == 2 }
        assertEquals(1L, sounds.reading)
        until("all was read", 100) { sounds.reading == null }
        assertEquals(listOf(0, 1, 2), posts.sorted()); assertEquals(3, players); assertNull(sounds.unread)
        assertNull("the device said nothing", ShadowTextToSpeech.getLastTextToSpeechInstance())
    }

    /** Holds back the piece [nth] until it is let go. */
    private fun held(nth: Int, rest: (Int) -> MockResponse) = CountDownLatch(1).also { go -> piece = { if (it == nth) go.await(20, java.util.concurrent.TimeUnit.SECONDS); rest(it) } }

    @Test fun a_slow_piece_after_a_short_one_is_there_in_time() {
        chosen()
        ShadowMediaPlayer.setMediaInfoProvider { players++; ShadowMediaPlayer.MediaInfo(if (players == 2) 100 else 5_000, 0) }
        val slow = held(2) { some(9) }
        begin(); until("three more are asked for") { posts.size == 4 }
        Thread.sleep(200); main.idle()
        assertEquals("three and no more", listOf(0, 1, 2, 3), posts.sorted()); assertEquals("the slow one is made while the first is heard", 1, players)
        slow.countDown(); Thread.sleep(300)
        main.idleFor(java.time.Duration.ofMillis(5_000)); assertEquals(2, players)
        main.idleFor(java.time.Duration.ofMillis(100)); assertEquals("without a gap", 3, players)
        until("two more are asked for") { posts.size == 6 }; assertEquals(listOf(0, 1, 2, 3, 4, 5), posts.sorted())
        sounds.hush()
    }

    @Test fun pieces_are_heard_in_order_and_a_refusal_counts_only_at_its_turn() {
        chosen()
        written = answer(200, """{"pieces":["One.","Two.","Three.","Four."]}""")
        val second = held(1) { if (it == 2) refusal(429, "VOICE_LIMIT") else some(9) }
        begin(); until("three more are asked for") { posts.size == 4 }
        Thread.sleep(200); main.idleFor(java.time.Duration.ofSeconds(3))
        assertEquals("the fourth is there, and waits for the second", 1, players); assertNull(sounds.unread); assertEquals(1L, sounds.reading)
        second.countDown(); until("the second plays") { players == 2 }; assertNull(sounds.unread)
        until("the device goes on", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks(); assertEquals(listOf("Three.", "Four."), byDevice); assertEquals(2, players)
        assertEquals("nothing more is paid for", listOf(0, 1, 2, 3), posts.sorted())
    }

    @Test fun a_piece_made_before_the_reply_ended_does_not_make_it_go_on() {
        chosen()
        piece = { if (it == 1) some(3) else if (it < 3) some(-1) else answer(202, "") }
        beginEarly(); until("it was read", 100) { sounds.reading == null }
        assertEquals(3, players); assertNull(sounds.unread); assertEquals(listOf(0, 1, 2, 3), posts.distinct().sorted())
    }

    @Test fun what_does_not_come_is_read_by_the_device_from_there_with_one_sentence() {
        chosen()
        piece = { if (it == 1) refusal(429, "VOICE_LIMIT") else null }
        begin()
        until("the device goes on", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks()
        assertEquals(listOf("Two.", "Three."), byDevice)
        assertEquals(1L to "A sentence. Using the device voice.", sounds.unread)
        main.idle(); assertNull(sounds.reading)
    }

    @Test fun without_the_first_piece_or_the_list_the_device_reads_the_whole_reply() {
        chosen()
        // A piece that ends too early is none.
        val short = MockResponse.Builder().code(200).addHeader("X-Voice-Pieces", "3").body(Buffer().write(ByteArray(500_000))).onResponseBody(SocketEffect.ShutdownConnection).build()
        val busy = refusal(503, "PROOF_NOT_CHECKED").newBuilder().addHeader("Retry-After", "0").build()
        for ((nth, no) in listOf(0 to short, 0 to answer(502, "<html></html>"), 0 to busy, 2 to busy)) {
            asked.clear()
            piece = { if (it == nth) no else null }
            if (nth > 0) written = answer(503, "{}")
            val before = ShadowTextToSpeech.getLastTextToSpeechInstance()
            begin(); until("the device reads", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() !== before }
            speaks()
            assertEquals(listOf("Saturday", "The market is open."), byDevice); assertEquals(1L to (if (nth == 0) "Deepgram is unavailable." else "Deepgram stopped.") + " Using the device voice.", sounds.unread)
            assertEquals("no piece is paid for twice", (0..nth).toList(), posts.sorted())
            main.idle()
        }
    }

    @Test fun a_sound_that_the_player_refuses_counts_as_none() {
        chosen()
        ShadowMediaPlayer.setMediaInfoProvider { null }
        begin(); until("the device reads") { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks()
        assertEquals(listOf("Saturday", "The market is open."), byDevice)
    }

    @Test fun a_sound_that_breaks_off_ends_the_request_for_the_next_one() {
        chosen()
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(1_000, 0).apply { scheduleErrorAtOffset(500, 1, 0) } }
        piece = { if (it == 0) some(-1) else answer(202, "") }
        written = answer(200, """{"pieces":["One."],"running":true}""")
        beginEarly(); until("the next ones are asked for") { posts.size == 4 }
        until("it waits for the rest", 100) { asked.count { it.endsWith("/pieces") } >= 5 }
        assertEquals("not again", listOf(0, 1, 2, 3), posts.sorted())
    }

    @Test fun the_device_reads_without_a_word_where_its_voice_is_the_choice() {
        chosen()
        piece = { refusal(409, "DEVICE_VOICE") }
        begin(); until("the device reads") { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        assertNull(sounds.unread)
        sounds.hush(); asked.clear()
        for (other in listOf("""{"provider":"device","voice":"v","usable":false}""", """{"provider":"deepgram","voice":"v","usable":false}""")) {
            choice = other; val last = sounds.chosen
            sounds.look(); until("the choice") { sounds.chosen !== last }
            begin(); speaks()
            assertEquals(listOf("Saturday", "The market is open."), byDevice)
            assertEquals("only a voice that was chosen is missed", "deepgram" in other, sounds.unread != null)
            main.idle()
        }
        assertEquals("nothing was asked of Nous", emptyList<Int>(), posts)
    }

    @Test fun stop_and_a_call_end_a_chosen_voice_and_nothing_goes_on() {
        chosen()
        val audio = shadowOf(graph.appContext.getSystemService(AudioManager::class.java))
        val call = { audio.lastAudioFocusRequest.heardBy.onAudioFocusChange(AudioManager.AUDIOFOCUS_LOSS) }
        for (end in listOf({ sounds.hush() }, call)) {
            asked.clear(); players = 0
            begin(); until("it plays") { players == 1 && posts.size == 3 }
            end()
            main.idleFor(java.time.Duration.ofSeconds(30)); Thread.sleep(100); main.idle()
            assertNull(sounds.reading); assertNull(sounds.unread)
            assertEquals(listOf(0, 1, 2), posts.sorted()); assertEquals(1, players)
            assertNull("the device does not take over", ShadowTextToSpeech.getLastTextToSpeechInstance())
        }
    }

    // While Nous still writes.

    private fun some(pieces: Int) = MockResponse.Builder().code(200).addHeader("X-Voice-Pieces", "$pieces").body("x").build()
    private fun beginEarly() { sounds.read(1, emptyList(), running = true); main.idle() }

    @Test fun a_reply_that_is_still_written_is_read_as_it_comes_to_its_end() {
        chosen()
        val third = ArrayDeque(listOf(answer(202, ""), answer(202, ""), some(-1)))
        piece = { if (it < 2) some(-1) else if (it == 2) third.removeFirst() else if (it == 3) answer(204, "") else refusal(400, "BAD_VOICE_REQUEST") }
        beginEarly(); until("it was read", 100) { sounds.reading == null }
        assertEquals("what is not written yet is asked for again", listOf(0, 1, 2, 2, 2, 3), posts.filter { it < 4 }.sorted())
        assertEquals(3, players); assertNull(sounds.unread); assertNull(ShadowTextToSpeech.getLastTextToSpeechInstance())
    }

    @Test fun a_reply_that_ends_meanwhile_tells_its_last_piece() {
        chosen()
        piece = { if (it == 0) some(-1) else if (it == 1) some(3) else refusal(503, "VOICE_UNAVAILABLE") }
        beginEarly(); until("the device goes on", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks()
        assertEquals(listOf("Three."), byDevice); assertEquals(1L to "A sentence. Using the device voice.", sounds.unread)
    }

    @Test fun when_only_the_look_for_one_more_fails_it_is_finished_without_a_word() {
        chosen()
        piece = { if (it < 3) some(-1) else answer(502, "") }
        written = written.newBuilder().headersDelay(200, java.util.concurrent.TimeUnit.MILLISECONDS).build()
        beginEarly(); until("it is finished", 100) { assertNull("not for a moment", sounds.unread); sounds.reading == null }
        assertEquals(listOf(0, 1, 2, 3), posts.filter { it < 4 }.sorted()); assertEquals(3, players)
        assertNull(sounds.unread); assertNull("not read again", ShadowTextToSpeech.getLastTextToSpeechInstance())
    }

    @Test fun when_the_voice_stops_before_the_reply_has_ended_the_device_waits_for_the_rest() {
        chosen()
        piece = { if (it == 0) some(-1) else refusal(429, "VOICE_LIMIT") }
        written = answer(200, """{"pieces":["One.","Two."],"running":true}""")
        beginEarly(); until("it waits", 100) { asked.count { it.endsWith("/pieces") } >= 2 }
        assertEquals(1L to "A sentence. The device voice reads on when the reply is finished.", sounds.unread)
        assertEquals(1L, sounds.reading); assertNull(ShadowTextToSpeech.getLastTextToSpeechInstance())
        written = answer(200, """{"pieces":["One.","Two.","Three."]}""")
        until("the device goes on", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks()
        assertEquals(listOf("Two.", "Three."), byDevice)
        assertEquals("it does not wait any more", 1L to "A sentence. Using the device voice.", sounds.unread)
        // The choice changed meanwhile: nothing to say about it.
        main.idle(); piece = { if (it == 0) some(-1) else refusal(409, "DEVICE_VOICE") }
        val before = engine; beginEarly(); until("the device goes on", 100) { engine !== before }
        assertNull(sounds.unread); sounds.hush()
        piece = { if (it == 0) some(-1) else refusal(429, "VOICE_LIMIT") }
        // Nothing to be learnt any more: the button does not stay on "Stop".
        main.idle(); written = answer(503, "{}")
        beginEarly(); until("it gives up", 100) { sounds.reading == null }
        assertEquals(1L to "This reply could not be read aloud.", sounds.unread)
    }

    @Test fun without_nous_the_finished_reply_on_the_screen_is_read_also_in_an_earlier_conversation() {
        chosen()
        talk = """[{"id":1,"role":"assistant","origin":"companion","status":"done","at":"2030-01-02T10:00:00+00:00","parts":[{"type":"text","text":"The market is open."}]}]"""
        graph.earlier.open("s"); until("the conversation") { graph.earlier.reader.rows.size == 1 }
        assertEquals("it is not in the chat", emptyList<Any>(), graph.chat.messages)
        piece = { if (it == 0) some(-1) else answer(502, "") }; written = answer(503, "{}")
        beginEarly(); until("the device reads", 100) { ShadowTextToSpeech.getLastTextToSpeechInstance() != null }
        speaks()
        assertEquals(listOf("The market is open."), byDevice)
    }

    @Test fun what_comes_after_stop_or_a_call_is_not_heard() {
        chosen()
        val audio = shadowOf(graph.appContext.getSystemService(AudioManager::class.java))
        for (end in listOf({ sounds.hush() }, { audio.lastAudioFocusRequest.heardBy.onAudioFocusChange(AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) })) {
            piece = { MockResponse.Builder().code(200).addHeader("X-Voice-Pieces", "1").body("x").headersDelay(300, java.util.concurrent.TimeUnit.MILLISECONDS).build() }
            asked.clear(); begin(); until("it is asked for") { posts.size == 1 }
            end(); Thread.sleep(500); main.idleFor(java.time.Duration.ofSeconds(30))
            assertNull(sounds.reading); assertNull(sounds.unread); assertEquals(0, players)
        }
        // Another reply meanwhile: the late refusal of the first one changes nothing.
        piece = { refusal(429, "VOICE_LIMIT").newBuilder().headersDelay(300, java.util.concurrent.TimeUnit.MILLISECONDS).build() }
        asked.clear(); begin(1); until("the first is asked for") { posts.size == 1 }
        piece = { some(1) }; begin(2); until("the second was read", 10) { sounds.reading == null }
        Thread.sleep(400); main.idleFor(java.time.Duration.ofSeconds(5))
        assertEquals(1, players); assertNull(sounds.unread); assertNull(ShadowTextToSpeech.getLastTextToSpeechInstance())
        audio.setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_FAILED)
        asked.clear(); begin()
        assertEquals("during a call nothing is asked for", 1L to "This reply could not be read aloud.", sounds.unread)
        assertEquals(emptyList<Int>(), posts); assertNull(ShadowTextToSpeech.getLastTextToSpeechInstance())
    }

    @Test fun by_itself_it_begins_only_where_nothing_else_is_heard() {
        val audio = shadowOf(graph.appContext.getSystemService(AudioManager::class.java))
        fun itself(reply: Long = 1, vararg texts: String = arrayOf("One.")) { sounds.begin(reply, texts.toList(), running = false); main.idle() }
        itself(); assertNull("the choice is not known yet", sounds.reading)
        chosen(); asked.clear()
        audio.setIsMusicActive(true); itself(); assertNull("music", sounds.reading); audio.setIsMusicActive(false)
        graph.appContext.getSystemService(AudioManager::class.java).mode = AudioManager.MODE_IN_COMMUNICATION; itself(); assertNull("a call", sounds.reading)
        graph.appContext.getSystemService(AudioManager::class.java).mode = AudioManager.MODE_NORMAL
        itself(1, *emptyArray()); assertNull("nothing to say", sounds.reading)
        audio.setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_FAILED); itself()
        assertNull(sounds.reading); assertNull("not a word about it", sounds.unread); assertEquals(emptyList<Int>(), posts)
        audio.setNextFocusRequestResponse(AudioManager.AUDIOFOCUS_REQUEST_GRANTED)
        begin(2); itself(); assertEquals("not over another reply", 2L, sounds.reading); assertFalse(sounds.byItself); sounds.hush()
        itself(); assertEquals(1L, sounds.reading); assertTrue(sounds.byItself)
        until("it was read", 100) { sounds.reading == null }; assertFalse(sounds.byItself)
    }

    @Test fun by_itself_it_says_once_that_there_is_no_english_voice() {
        chosen(); ShadowTextToSpeech.reset(); choice = """{"provider":"device","voice":"v","usable":false}"""
        val last = sounds.chosen; sounds.look(); until("the choice") { sounds.chosen !== last }
        fun ends(read: () -> Unit) { val before = ShadowTextToSpeech.getLastTextToSpeechInstance(); read(); until("an engine") { ShadowTextToSpeech.getLastTextToSpeechInstance() !== before }; engine.onInitListener.onInit(TextToSpeech.SUCCESS); main.idle(); assertNull(sounds.reading) }
        ends { sounds.begin(1, listOf("One."), false) }; assertEquals(1L to "This device has no English voice installed.", sounds.unread)
        ends { sounds.begin(2, listOf("One."), false) }; assertNull(sounds.unread)
        ends { sounds.read(3, listOf("One.")) }; assertEquals("a press gets its answer", 3L, sounds.unread?.first)
    }

    @Test fun a_late_word_about_the_voice_changes_nothing_after_the_chat_has_closed() {
        chosen()
        late = 300; asked.clear(); sounds.look(); until("it is asked") { asked.size == 1 }
        sounds.closed(); Thread.sleep(600); main.idle()
        assertNull(sounds.chosen)
    }

    @Test fun when_the_chat_is_refused_the_chat_says_so_and_nothing_is_read() {
        val no = refusal(403, "DEVICE_CHAT_NOT_ALLOWED")
        chosen()
        for (refuse in listOf({ piece = { refusal(404, "CHAT_OFF") } }, { piece = { no } }, { piece = { null }; written = no }, { written = answer(200, "{}"); piece = { if (it == 1) no else null } })) {
            graph.chat.onScreen(true); until("the chat") { graph.chat.state == ChatState.LIVE }; graph.chat.onScreen(false)
            sounds.look(); until("the choice") { sounds.chosen != null }   // it went with the chat
            refuse()
            begin(); until("the chat is closed", 10) { sounds.reading == null }
            assertFalse(graph.chat.state.open); assertNull(sounds.unread)
            assertNull("another press asks nothing of Nous", sounds.chosen)
            assertNull(ShadowTextToSpeech.getLastTextToSpeechInstance())
        }
    }
}
