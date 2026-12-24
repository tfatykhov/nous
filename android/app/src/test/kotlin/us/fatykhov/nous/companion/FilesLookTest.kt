package us.fatykhov.nous.companion

import android.app.Application
import android.content.ContentProvider
import android.content.ContentValues
import android.content.Intent
import android.database.Cursor
import android.graphics.Bitmap
import android.net.Uri
import android.provider.MediaStore
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsEqualTo
import androidx.compose.ui.test.assertWidthIsEqualTo
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.Robolectric
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowMediaPlayer
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyFile
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.Viewer
import us.fatykhov.nous.companion.ui.Zoom
import us.fatykhov.nous.companion.ui.clock
import us.fatykhov.nous.companion.ui.saveable
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Android's own list of downloads, in memory. */
class FakeMedia : ContentProvider() {
    override fun onCreate() = true
    override fun insert(uri: Uri, values: ContentValues?): Uri { rows += values!!; return Uri.parse("content://media/external/downloads/${rows.size}") }
    override fun update(uri: Uri, values: ContentValues?, s: String?, a: Array<String>?): Int { rows.last().putAll(values); return 1 }
    override fun delete(uri: Uri, s: String?, a: Array<String>?): Int { deleted += uri; return 1 }
    override fun query(uri: Uri, p: Array<String>?, s: String?, a: Array<String>?, o: String?): Cursor? = null
    override fun getType(uri: Uri): String? = null
    companion object { val rows = mutableListOf<ContentValues>(); val deleted = mutableListOf<Uri>() }
}

/** What Nous attached: in the reply, on the whole screen, and on its way to Downloads. The copies are there already, so nothing is fetched. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class FilesLookTest {
    @get:Rule val rule = createComposeRule()
    private lateinit var graph: AppGraph
    private val saved = java.io.ByteArrayOutputStream()
    private var full = false
    private var slow: java.io.OutputStream? = null
    private var shown by mutableStateOf<ChatFile?>(null)

    @Before fun start() {
        FakeMedia.rows.clear(); FakeMedia.deleted.clear()
        Robolectric.setupContentProvider(FakeMedia::class.java, MediaStore.AUTHORITY)
        shadowOf(ApplicationProvider.getApplicationContext<Application>().contentResolver).run {
            val first = Uri.parse("content://media/external/downloads/1")
            registerOutputStreamSupplier(first) { if (full) object : java.io.OutputStream() { override fun write(b: Int) = throw java.io.IOException("full") } else slow ?: saved }
            registerInputStreamSupplier(first) { saved.toByteArray().inputStream() }
        }
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        rule.setContent { NousThemed(Themes.day) { Box(Modifier.width(358.dp)) { shown?.let { ReplyFile(it, graph) } }; graph.viewing?.let { Viewer(graph, it) } } }
        rule.waitForIdle(); Thread.sleep(100)   // the start without a pairing empties the folder
    }

    private fun file(kind: ChatFile.Kind, name: String, type: String, width: Int? = null, height: Int? = null, caption: String? = null, bytes: ByteArray = ByteArray(9)) =
        ChatFile(kind, "00000000-0000-4000-8000-00000000000${kind.ordinal}", name, type, bytes.size.toLong(), width, height, caption)
            .also { File(graph.appContext.cacheDir, "chat-files").run { mkdirs(); File(this, it.id).writeBytes(bytes) } }
    private fun png(w: Int, h: Int) = java.io.ByteArrayOutputStream().also { Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888).compress(Bitmap.CompressFormat.PNG, 100, it) }.toByteArray()
    private fun show(file: ChatFile) { rule.runOnIdle { shown = file }; rule.waitForIdle() }
    private fun wait(done: () -> Boolean) = rule.waitUntil(5_000) { rule.waitForIdle(); done() }

    @Test fun a_picture_keeps_its_room_opens_large_and_closes() {
        show(file(ChatFile.Kind.IMAGE, "chart.png", "image/png", 800, 400, "Energy", png(800, 400)))
        val picture = rule.onNodeWithContentDescription("Picture: Energy")
        picture.getUnclippedBoundsInRoot().run { assertEquals(358f, width.value, 1f); assertEquals(179f, height.value, 1f) }
        wait { graph.pictures.run { try { picture.performClick(); graph.viewing != null } catch (_: AssertionError) { false } } }
        rule.onNodeWithText("chart.png").assertExists(); rule.onNodeWithText("Save").assertExists()
        wait { rule.onAllNodesWithText("Loading").fetchSemanticsNodes().isEmpty() }
        rule.onNodeWithContentDescription("Energy").assertExists()
        rule.onNodeWithText("Close").performClick(); rule.waitForIdle()
        assertNull(graph.viewing)
    }

    @Test fun a_picture_that_cannot_be_read_says_so() {
        show(file(ChatFile.Kind.IMAGE, "chart.png", "image/png", 800, 400))
        wait { rule.onAllNodesWithText("This picture could not be loaded.").fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Try again").assertHasClickAction()
    }

    @Test fun a_document_is_saved_whole_and_then_opened_alone() {
        show(file(ChatFile.Kind.FILE, "report.pdf", "application/pdf", bytes = "%PDF-words".toByteArray()))
        rule.onNodeWithText("PDF, 10 bytes").assertExists()
        rule.onNodeWithText("Save").performClick()
        wait { rule.onAllNodesWithText("Saved to Downloads.").fetchSemanticsNodes().isNotEmpty() }
        assertEquals("%PDF-words", saved.toString())
        FakeMedia.rows.single().run { assertEquals("report.pdf", getAsString("_display_name")); assertEquals("application/pdf", getAsString("mime_type")); assertEquals(0, getAsInteger("is_pending")) }
        rule.onNodeWithText("Open").performClick()
        val intent = shadowOf(ApplicationProvider.getApplicationContext<Application>()).nextStartedActivity
        assertEquals(Intent.ACTION_VIEW, intent.action); assertEquals("application/pdf", intent.type); assertEquals("content://media/external/downloads/1", intent.data.toString())
        assertEquals(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK, intent.flags)
    }

    @Test fun a_program_is_saved_and_not_opened() {
        show(file(ChatFile.Kind.FILE, "tool.apk", "application/octet-stream"))
        rule.onNodeWithText("Save").performClick()
        wait { rule.onAllNodesWithText("Saved to Downloads.").fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Open").assertDoesNotExist()
    }

    @Test fun a_save_that_fails_leaves_nothing_behind() {
        show(file(ChatFile.Kind.FILE, "report.pdf", "application/pdf"))
        full = true
        rule.onNodeWithText("Save").performClick()
        wait { rule.onAllNodesWithText("It could not be saved.").fetchSemanticsNodes().isNotEmpty() }
        assertEquals(1, FakeMedia.deleted.size)
        rule.onNodeWithText("Try again").assertHasClickAction()
    }

    @Test fun a_save_that_runs_when_the_pairing_ends_does_not_appear_in_downloads() {
        val writing = CountDownLatch(1); val go = CountDownLatch(1)
        slow = object : java.io.OutputStream() { override fun write(b: Int) { writing.countDown(); go.await(5, TimeUnit.SECONDS) } }
        show(file(ChatFile.Kind.FILE, "report.pdf", "application/pdf"))
        rule.onNodeWithText("Save").performClick()
        wait { writing.count == 0L }
        rule.runOnIdle { graph.downloads.clear() }
        go.countDown()
        wait { FakeMedia.deleted.isNotEmpty() }
        assertEquals("still pending", 1, FakeMedia.rows.single().getAsInteger("is_pending"))
    }

    @Test fun a_video_plays_on_the_whole_screen_and_ends_with_it() {
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 0) }
        show(file(ChatFile.Kind.VIDEO, "clip.mp4", "video/mp4", caption = "The workshop"))
        rule.onNodeWithContentDescription("Play video: The workshop").performClick()
        wait { graph.viewing?.player?.state == VideoPlayer.State.READY }
        val player = graph.viewing!!.player!!
        assertTrue(player.playing)
        rule.mainClock.autoAdvance = false
        rule.onNodeWithText("Pause").performClick(); rule.mainClock.advanceTimeBy(500)
        assertEquals(false, player.playing)
        rule.mainClock.autoAdvance = true
        rule.onNodeWithText("Close").performClick(); rule.waitForIdle()
        assertNull(graph.viewing); assertEquals(false, player.playing)
    }

    @Test fun a_video_with_a_still_stands_like_a_picture_and_can_be_saved() {
        val video = file(ChatFile.Kind.VIDEO, "clip.mp4", "video/mp4", 1280, 720, "The workshop").copy(seconds = 84, preview = true)
        val still = File(graph.appContext.cacheDir, "chat-files/${video.id}-still").apply { writeBytes(png(1280, 720)) }
        show(video)
        val play = rule.onNodeWithContentDescription("Play video: The workshop, 1:24")
        play.assertWidthIsEqualTo(358.dp).assertHeightIsEqualTo((358 / 16f * 9).dp)
        rule.onNodeWithContentDescription("Save clip.mp4").assertExists()
        play.performClick()
        assertEquals(still.name, graph.viewing!!.still!!.key)
        rule.runOnIdle { graph.view(null) }
        // An older server, or a picture that is not there: the row with its own button.
        still.writeText("no picture"); graph.pictures.clear()
        rule.runOnIdle { shown = null }; show(video)
        wait { rule.onAllNodes(hasContentDescription("Play video: The workshop")).fetchSemanticsNodes().size == 1 }
    }

    private fun sound(name: String = "talk.mp3", n: Int = 7) = file(ChatFile.Kind.FILE, name, "audio/mpeg").copy(id = "00000000-0000-4000-8000-0000000000$n$n")
        .also { File(graph.appContext.cacheDir, "chat-files/${it.id}").writeBytes(ByteArray(9)) }
    private fun held(file: ChatFile) = graph.sounds.of(file.saveable().source)
    /** The length has to come before the press. The clock of the test does not run on by itself while a sound plays. */
    private fun play(file: ChatFile): VideoPlayer {
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 0) }
        rule.mainClock.autoAdvance = false
        rule.onNodeWithContentDescription("Play audio: ${file.description}").performClick()
        rule.waitUntil(5_000) { shadowOf(android.os.Looper.getMainLooper()).idle(); held(file).player.playing }
        rule.mainClock.advanceTimeBy(300)
        return held(file).player
    }

    @Test fun a_sound_plays_where_it_stands_and_nothing_is_saved() {
        val talk = sound()
        show(talk)
        rule.onNodeWithText("MP3, 9 bytes").assertExists()
        assertNull("nothing begins by itself", graph.sounds.now)
        rule.onNodeWithContentDescription("Position in talk.mp3").assertDoesNotExist()
        val player = play(talk)
        assertNull(graph.viewing)
        rule.onNodeWithText("of 1:05", substring = true).assertExists()
        rule.onNodeWithContentDescription("Position in talk.mp3").assertExists()
        rule.onNodeWithContentDescription("Save talk.mp3").assertExists()
        rule.onNodeWithContentDescription("Pause audio: talk.mp3").performClick(); rule.mainClock.advanceTimeBy(300)
        assertEquals(false, player.playing)
        rule.onNodeWithContentDescription("Play audio: talk.mp3").assertExists()
        assertEquals(0, FakeMedia.rows.size)
    }

    @Test fun another_sound_ends_the_one_before_which_keeps_its_place() {
        val one = sound("one.mp3", 1); val two = sound("two.mp3", 2)
        show(one)
        val first = play(one)
        rule.runOnIdle { first.pause(); first.seek(30_000); first.play() }
        rule.runOnIdle { shown = two }; rule.mainClock.advanceTimeBy(300)
        assertTrue("it plays on while its row is away", first.playing)
        val second = play(two)
        assertEquals(listOf(false, true), listOf(first.playing, second.playing))
        rule.runOnIdle { graph.sounds.play(held(one)) }
        rule.waitUntil(5_000) { shadowOf(android.os.Looper.getMainLooper()).idle(); first.playing }
        assertEquals(false, second.playing)
        assertTrue("at ${first.position}", first.position >= 30_000)
    }

    @Test fun a_sound_pauses_for_a_call_and_ends_when_the_app_is_left_or_the_chat_goes() {
        val talk = sound()
        show(talk)
        val player = play(talk)
        val focus = shadowOf(graph.appContext.getSystemService(android.media.AudioManager::class.java)).lastAudioFocusRequest.audioFocusRequest
        val heard = focus.javaClass.getMethod("getOnAudioFocusChangeListener").invoke(focus) as android.media.AudioManager.OnAudioFocusChangeListener
        rule.runOnIdle { heard.onAudioFocusChange(android.media.AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) }
        assertEquals(false, player.playing)
        rule.runOnIdle { heard.onAudioFocusChange(android.media.AudioManager.AUDIOFOCUS_GAIN) }
        assertEquals("only the person starts it again", false, player.playing)
        rule.mainClock.advanceTimeBy(300)
        play(talk)
        rule.runOnIdle { graph.lifecycle.onStop(androidx.lifecycle.ProcessLifecycleOwner.get()) }
        assertEquals(false, player.playing); assertNull(graph.sounds.now)
        rule.mainClock.advanceTimeBy(300)
        play(talk)
        rule.runOnIdle { graph.chat.forget() }
        assertEquals(false, player.playing); assertNull(graph.sounds.now)
    }

    @Test fun a_sound_that_is_paused_while_it_loads_does_not_begin_and_can_be_pressed_again() {
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 1_000) }
        val talk = held(sound())
        rule.runOnIdle { graph.sounds.play(talk); graph.sounds.pause(talk) }
        shadowOf(android.os.Looper.getMainLooper()).idleFor(java.time.Duration.ofSeconds(3))
        assertEquals(false, talk.player.playing); assertNull(graph.sounds.now)
        // One that was open and is given back counts as loading again, not as ready: a second press ends the loading.
        rule.runOnIdle { graph.sounds.play(talk) }
        rule.waitUntil(5_000) { shadowOf(android.os.Looper.getMainLooper()).idleFor(java.time.Duration.ofSeconds(1)); talk.player.playing }
        rule.runOnIdle { graph.sounds.stop() }
        assertEquals(VideoPlayer.State.WAITING, talk.player.state)
    }

    @Test fun a_sound_that_still_loads_does_not_begin_over_a_video() {
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 1_000) }
        val talk = held(sound())
        rule.runOnIdle { graph.sounds.play(talk); graph.view(Viewing(file(ChatFile.Kind.VIDEO, "clip.mp4", "video/mp4").saveable(), "clip", VideoPlayer(graph.appContext))) }
        assertNull(graph.sounds.now)
        rule.runOnIdle { graph.view(null) }
    }

    @Test fun a_place_chosen_while_a_sound_opens_again_is_where_it_begins() {
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 0) }
        val player = VideoPlayer(graph.appContext, music = true); val copy = File(graph.appContext.cacheDir, "a").apply { writeBytes(ByteArray(9)) }
        rule.runOnIdle { player.open(copy) }
        rule.waitUntil(5_000) { shadowOf(android.os.Looper.getMainLooper()).idle(); player.playing }
        ShadowMediaPlayer.setMediaInfoProvider { ShadowMediaPlayer.MediaInfo(65_000, 1_000) }
        rule.runOnIdle { player.begin = true; player.open(copy); player.seek(40_000) }
        assertEquals(VideoPlayer.State.WAITING, player.state)
        rule.waitUntil(5_000) { shadowOf(android.os.Looper.getMainLooper()).idleFor(java.time.Duration.ofMillis(500)); player.state != VideoPlayer.State.WAITING }
        assertEquals(VideoPlayer.State.READY, player.state)
        assertTrue("at ${player.position}", player.position >= 40_000)
        rule.runOnIdle { player.close() }
    }

    @Test fun a_sound_that_cannot_be_played_says_so_and_can_be_saved() {
        ShadowMediaPlayer.setMediaInfoProvider { null }   // the player refuses it
        val talk = sound("song.mp3").copy(mediaType = "application/octet-stream")
        show(talk)
        rule.onNodeWithContentDescription("Play audio: song.mp3").performClick()
        wait { rule.onAllNodesWithText("This audio cannot be played here.").fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithContentDescription("Save song.mp3").assertExists()
        rule.onNodeWithContentDescription("Play audio: song.mp3").assertDoesNotExist()
    }

    @Test fun a_sound_that_does_not_come_can_be_asked_for_again_and_one_that_is_gone_says_so() {
        val talk = sound()
        File(graph.appContext.cacheDir, "chat-files/${talk.id}").delete()
        show(talk)
        rule.onNodeWithContentDescription("Play audio: talk.mp3").performClick()
        wait { rule.onAllNodesWithText("This audio could not be loaded.").fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithContentDescription("Play audio: talk.mp3").assertExists()
        rule.runOnIdle { held(talk).trouble = Trouble.GONE }
        rule.onNodeWithText("No longer kept").assertExists()
        rule.onNodeWithContentDescription("Play audio: talk.mp3").assertDoesNotExist(); rule.onNodeWithContentDescription("Save talk.mp3").assertDoesNotExist()
    }

    @Test fun the_end_of_the_chat_closes_the_large_view_and_removes_the_copies() {
        show(file(ChatFile.Kind.IMAGE, "chart.png", "image/png", 800, 400, bytes = png(80, 40)))
        wait { rule.onNodeWithContentDescription("Picture: chart.png").performClick(); graph.viewing != null }
        rule.runOnIdle { graph.chat.forget() }
        assertNull(graph.viewing)
        wait { !File(graph.appContext.cacheDir, "chat-files").exists() }
    }

    @Test fun a_large_picture_stays_under_the_fingers_and_inside_its_edges() {
        val picture = Size(400f, 300f); val window = Size(400f, 800f)
        val near = Zoom().moved(Offset(300f, 400f), Offset.Zero, 2f, picture, window)
        assertEquals(Zoom(2f, -100f, 0f), near)
        near.moved(Offset(200f, 400f), Offset(-900f, -900f), 1f, picture, window).run { assertEquals(-200f, x, 0f); assertEquals(0f, y, 0f) }
        near.moved(Offset(0f, 0f), Offset.Zero, 0.1f, picture, window).run { assertEquals(1f, scale, 0f); assertEquals(0f, x, 0f) }
        assertEquals(8f, near.moved(Offset(0f, 0f), Offset.Zero, 99f, picture, window).scale)
        assertEquals(listOf("0:00", "0:09", "1:05"), listOf(400, 9_900, 65_000).map(::clock))
    }
}
