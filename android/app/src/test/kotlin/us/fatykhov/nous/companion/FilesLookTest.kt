package us.fatykhov.nous.companion

import android.app.Application
import android.content.ContentProvider
import android.content.ContentValues
import android.content.Intent
import android.database.Cursor
import android.graphics.Bitmap
import android.net.Uri
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.test.assertHasClickAction
import androidx.compose.ui.test.assertHeightIsEqualTo
import androidx.compose.ui.test.assertWidthIsEqualTo
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.height
import androidx.compose.ui.unit.width
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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
import us.fatykhov.nous.companion.data.Downloads
import us.fatykhov.nous.companion.data.Saving
import us.fatykhov.nous.companion.data.Trouble
import us.fatykhov.nous.companion.data.VideoPlayer
import us.fatykhov.nous.companion.data.Viewing
import us.fatykhov.nous.companion.ui.AskWhere
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.ReplyFile
import us.fatykhov.nous.companion.ui.SaveMessage
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.Viewer
import us.fatykhov.nous.companion.ui.Zoom
import us.fatykhov.nous.companion.ui.clock
import us.fatykhov.nous.companion.ui.saveable
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** Android's files, in memory: one document at a place the person has chosen. */
class FakeFiles : ContentProvider() {
    override fun onCreate() = true
    override fun insert(uri: Uri, values: ContentValues?): Uri? = null
    override fun update(uri: Uri, values: ContentValues?, s: String?, a: Array<String>?) = 0
    override fun delete(uri: Uri, s: String?, a: Array<String>?) = 0
    override fun query(uri: Uri, p: Array<String>?, s: String?, a: Array<String>?, o: String?): Cursor? =
        if (asked?.also { it.first.countDown(); it.second.await(5, TimeUnit.SECONDS) } != null || there) android.database.MatrixCursor(arrayOf("_display_name")).apply { addRow(arrayOf(name)) } else null
    override fun getType(uri: Uri): String? = null
    override fun call(method: String, arg: String?, extras: android.os.Bundle?): android.os.Bundle? { if (method == "android:deleteDocument") { there = false; deleted++ }; return null }
    companion object { var name = "report.pdf"; var there = true; var deleted = 0
        /** Its first tells of a question for the name, its second lets the answer go. */
        @Volatile var asked: Pair<CountDownLatch, CountDownLatch>? = null }
}

/** What Nous attached: in the reply, on the whole screen, and on its way to Downloads. The copies are there already, so nothing is fetched. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-mdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class FilesLookTest {
    @get:Rule val rule = createAndroidComposeRule<androidx.activity.ComponentActivity>()
    private val place = Uri.parse("content://files.example/document/1")
    private lateinit var graph: AppGraph
    private val saved = java.io.ByteArrayOutputStream()
    private var full = false
    private var locked = false
    private var slow: java.io.OutputStream? = null
    private var measured: (Int) -> Unit = {}
    private var shown by mutableStateOf<ChatFile?>(null)

    @Before fun start() {
        FakeFiles.name = "report.pdf"; FakeFiles.there = true; FakeFiles.deleted = 0; FakeFiles.asked = null
        Robolectric.setupContentProvider(FakeFiles::class.java, "files.example")
        shadowOf(ApplicationProvider.getApplicationContext<Application>().contentResolver).run {
            registerOutputStreamSupplier(place) { if (locked) throw SecurityException("only to read") else if (full) object : java.io.OutputStream() { override fun write(b: Int) = throw java.io.IOException("full") } else slow ?: saved }
            registerInputStreamSupplier(place) { saved.toByteArray().inputStream() }
        }
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        rule.setContent { NousThemed(Themes.day) { Box(Modifier.width(358.dp).onSizeChanged { measured(it.height) }) { shown?.let { ReplyFile(it, graph) } }; AskWhere(graph); if (graph.viewing == null) SaveMessage(graph); graph.viewing?.let { Viewer(graph, it) } } }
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

    private fun said(text: String) = rule.onAllNodesWithText(text).fetchSemanticsNodes().isNotEmpty()
    /** The page of Android that was opened. */
    private fun page(): Intent { rule.waitForIdle(); return shadowOf(rule.activity).nextStartedActivityForResult.intent }
    /** What the person does there: they choose the [place], or leave it with null. */
    private fun answer(asked: Intent, place: Uri?) = rule.runOnUiThread {
        shadowOf(rule.activity).receiveResult(asked, if (place == null) android.app.Activity.RESULT_CANCELED else android.app.Activity.RESULT_OK, place?.let { Intent().setData(it) })
    }
    private fun save(name: String = "report.pdf") { rule.onNodeWithContentDescription("Save $name").performClick(); answer(page(), place) }
    /** A server that lets the file wait for [go]. */
    private fun server(go: CountDownLatch, code: Int = 200) = mockwebserver3.MockWebServer().apply {
        dispatcher = object : mockwebserver3.Dispatcher() {
            override fun dispatch(request: mockwebserver3.RecordedRequest): mockwebserver3.MockResponse { go.await(5, TimeUnit.SECONDS); return mockwebserver3.MockResponse.Builder().code(code).body("%PDF-words").build() }
        }
        start(java.net.InetAddress.getByName("127.0.0.1"), 0)
        graph.settings.baseUrl = "http://localhost:$port"
    }
    private fun pdf() = file(ChatFile.Kind.FILE, "report.pdf", "application/pdf", bytes = "%PDF-words".toByteArray())
    private fun notYetHere(file: ChatFile) = file.also { File(graph.appContext.cacheDir, "chat-files/${it.id}").delete() }

    /** Every size the row is drawn at while the file comes over a slow line and is written: a chat that follows its end would jump with it. */
    @Test fun the_row_keeps_its_height_while_a_file_is_saved() {
        val go = CountDownLatch(1); val heights = mutableListOf<Int>()
        server(go).use {
            val file = notYetHere(pdf())
            measured = { heights += it }
            show(file); save()
            wait { said("Saving report.pdf") }
            go.countDown()
            wait { said("Saved: report.pdf") }
            assertEquals("$heights", 1, heights.distinct().size)
        }
    }

    private val apps get() = shadowOf(ApplicationProvider.getApplicationContext<Application>())
    /** What was handed to Android's list of apps. */
    private fun list(): Pair<Intent, Intent> { var page: Intent? = null; wait { page = generateSequence { apps.nextStartedActivity }.firstOrNull { it.action == Intent.ACTION_CHOOSER }; page != null }; return page!! to page!!.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)!! }
    /** An app that says it opens this [type]. */
    private fun app(type: String) = shadowOf(graph.appContext.packageManager).run {
        val name = android.content.ComponentName("com.example.reader", "com.example.reader.Main$type")
        addActivityIfNotPresent(name); addIntentFilterForActivity(name, android.content.IntentFilter(Intent.ACTION_VIEW).apply { addCategory(Intent.CATEGORY_DEFAULT); addDataScheme("content"); addDataType(type) })
    }
    private fun words(uri: Uri) = graph.appContext.contentResolver.openInputStream(uri)!!.readBytes().decodeToString()   // Robolectric cannot close it

    @Test fun open_with_shows_the_list_of_android_each_time_and_hands_over_one_copy_to_read() {
        show(pdf()); app("application/pdf")
        repeat(2) {
            rule.onNodeWithText("Open with").performClick()
            val (page, open) = list()
            assertEquals("also when only one app can", false, page.getBooleanExtra(Intent.EXTRA_AUTO_LAUNCH_SINGLE_CHOICE, true))
            assertEquals(listOf(Intent.ACTION_VIEW, "application/pdf"), listOf(open.action, open.type))
            assertTrue((page.flags or open.flags) and Intent.FLAG_GRANT_READ_URI_PERMISSION != 0); assertEquals(0, (page.flags or open.flags) and Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            assertEquals("%PDF-words", words(open.data!!)); assertEquals("application/pdf", graph.appContext.contentResolver.getType(open.data!!))
            graph.appContext.contentResolver.query(open.data!!, null, null, null, null)!!.use { it.moveToFirst(); assertEquals("report.pdf", it.getString(it.getColumnIndexOrThrow("_display_name"))) }
        }
        assertEquals("nothing is saved for it", 0, saved.size()); assertNull(graph.downloads.note)
    }

    @Test fun no_app_for_a_file_is_said_and_save_is_offered() {
        val parts = file(ChatFile.Kind.FILE, "parts.stl", "application/octet-stream")
        show(parts); rule.onNodeWithText("parts.stl").performClick()   // this app cannot show it either
        wait { said("No app on this device can open it.") }
        rule.onAllNodesWithText("Save")[1].performClick()
        assertEquals(Intent.ACTION_CREATE_DOCUMENT, page().action)
    }

    @Test fun a_text_goes_to_an_app_for_plain_text_when_there_is_none_for_its_kind() {
        show(file(ChatFile.Kind.FILE, "notes.md", "text/plain", bytes = "# Tea".toByteArray())); app("text/plain")
        rule.onNodeWithText("Open with").performClick()
        assertEquals("text/plain", list().second.type)
    }

    @Test fun share_hands_over_the_copy_and_leaves_nous_out() {
        rule.runOnUiThread { graph.downloads.share(pdf().saveable()) }
        val (page, send) = list()
        assertEquals(listOf(Intent.ACTION_SEND, "application/pdf"), listOf(send.action, send.type)); assertEquals(false, page.getBooleanExtra(Intent.EXTRA_AUTO_LAUNCH_SINGLE_CHOICE, true))
        assertEquals("%PDF-words", words(send.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)!!))
        assertEquals(MainActivity::class.java.name, (page.getParcelableArrayExtra(Intent.EXTRA_EXCLUDE_COMPONENTS)!!.single() as android.content.ComponentName).className)
    }

    @Test fun a_file_that_does_not_come_is_not_opened_and_tried_again() {
        server(CountDownLatch(0), code = 500).use {
            show(notYetHere(pdf())); rule.onNodeWithText("Open with").performClick()
            wait { said("Not opened: report.pdf") && said("The file could not be loaded.") }
            app("application/pdf"); pdf()
            rule.onNodeWithText("Try again").performClick()
            assertEquals(Intent.ACTION_VIEW, list().second.action)
        }
    }

    @Test @Config(fontScale = 2f) fun with_very_large_text_both_words_stand_below_the_name() {
        show(pdf())
        val name = rule.onNodeWithText("report.pdf").getUnclippedBoundsInRoot()
        for (word in listOf("Open with", "Save")) rule.onNodeWithText(word).getUnclippedBoundsInRoot().run { assertTrue(word, top >= name.bottom && right <= 358.dp) }
    }

    @Test fun every_kind_of_file_offers_both_without_being_opened() {
        for (one in listOf(file(ChatFile.Kind.IMAGE, "chart.png", "image/png", 800, 400, bytes = png(800, 400)), file(ChatFile.Kind.VIDEO, "clip.mp4", "video/mp4"), sound(), file(ChatFile.Kind.FILE, "plan.docx", "application/octet-stream"), file(ChatFile.Kind.FILE, "tool.apk", ""))) {
            show(one)
            rule.onNodeWithContentDescription("Open with another app: ${one.name}").assertHasClickAction(); rule.onNodeWithContentDescription("Save ${one.name}").assertHasClickAction()
            rule.runOnIdle { shown = null }; rule.waitForIdle()
        }
    }

    @Test fun the_page_of_android_asks_for_the_name_and_the_place_and_can_be_left() {
        show(pdf())
        rule.onNodeWithText("Save").performClick()
        val asked = page()
        assertEquals(listOf(Intent.ACTION_CREATE_DOCUMENT, "application/pdf", "report.pdf"), listOf(asked.action, asked.type, asked.getStringExtra(Intent.EXTRA_TITLE)))
        assertEquals("downloads", android.provider.DocumentsContract.getDocumentId(asked.getParcelableExtra("android.provider.extra.INITIAL_URI", Uri::class.java)))
        rule.onNodeWithText("Save").performClick(); rule.waitForIdle()
        assertNull("a second press opens no second page", shadowOf(rule.activity).nextStartedActivityForResult)
        answer(asked, null); rule.waitForIdle()
        assertNull(graph.downloads.note); assertEquals(0, saved.size())
        rule.onNodeWithText("Save").performClick()
        assertEquals("and again", Intent.ACTION_CREATE_DOCUMENT, page().action)
        answer(Intent(asked), Uri.parse("file:///data/data/x")); rule.waitForIdle()
        assertNull("only a document", graph.downloads.note)
    }

    @Test fun a_document_is_saved_whole() {
        show(pdf())
        FakeFiles.name = "My report.pdf"   // the person has changed it there
        rule.onNodeWithText("PDF, 10 bytes").assertExists()
        save()
        wait { said("Saved: My report.pdf") }
        assertEquals("%PDF-words", saved.toString())
        rule.onNodeWithContentDescription("Save report.pdf").assertHasClickAction()
    }

    @Test fun the_message_goes_after_a_while() {
        show(pdf()); save(); wait { said("Saved: report.pdf") }
        rule.mainClock.advanceTimeBy(5_000); rule.waitForIdle(); assertTrue(said("Saved: report.pdf"))
        rule.mainClock.advanceTimeBy(1_500); rule.waitForIdle(); assertFalse(said("Saved: report.pdf"))
    }

    @Test fun a_save_that_fails_leaves_nothing_behind_and_can_be_tried_again() {
        show(pdf())
        full = true; save()
        wait { said("Not saved: report.pdf") && said("It could not be written to that place.") }
        assertEquals(1, FakeFiles.deleted)
        full = false; FakeFiles.there = true
        rule.onNodeWithText("Try again").performClick(); answer(page(), place)
        wait { said("Saved: report.pdf") }
    }

    @Test fun a_file_that_does_not_come_replaces_none_that_was_there() {
        server(CountDownLatch(0), code = 500).use {
            show(notYetHere(pdf()))
            saved.write("mine".toByteArray()); save()
            wait { said("The file could not be loaded.") }
            assertEquals("mine", saved.toString()); assertEquals(0, FakeFiles.deleted)
            saved.reset(); rule.onNodeWithText("Try again").performClick(); answer(page(), place)
            wait { FakeFiles.deleted == 1 }
        }
    }

    @Test fun a_file_that_may_not_be_written_is_not_deleted() {
        locked = true; saved.write("mine".toByteArray())
        show(pdf()); save()
        wait { said("It could not be written to that place.") }
        assertEquals("mine", saved.toString()); assertEquals(0, FakeFiles.deleted)
    }

    @Test fun nothing_opens_when_the_pairing_ends_while_the_file_is_on_its_way() {
        val go = CountDownLatch(1); app("application/pdf")
        server(go).use {
            show(notYetHere(pdf())); rule.onNodeWithText("Open with").performClick()
            wait { said("Loading report.pdf") }
            rule.runOnUiThread { graph.downloads.clear() }; go.countDown()
            Thread.sleep(100); rule.waitForIdle()
            assertNull(graph.downloads.note); assertTrue(generateSequence { apps.nextStartedActivity }.none { it.action == Intent.ACTION_CHOOSER })
        }
    }

    @Test fun one_that_nous_no_longer_keeps_says_so_in_its_row_too() {
        server(CountDownLatch(0), code = 404).use {
            val heights = mutableListOf<Int>(); measured = { heights += it }
            show(notYetHere(pdf())); save()
            wait { said("Nous no longer keeps it.") && said("No longer kept") }
            rule.onNodeWithText("Save").assertDoesNotExist(); rule.onNodeWithText("Try again").assertDoesNotExist()
            assertEquals("$heights", 1, heights.distinct().size)
        }
    }

    @Test fun an_answer_for_an_app_that_was_ended_in_between_leaves_no_empty_file() {
        rule.runOnUiThread { graph.downloads.chosen(place) }
        wait { said("Not saved: report.pdf") }
        assertEquals(1, FakeFiles.deleted)
    }

    /** What the next start of the app finds and says, while the one before stands still in the middle of its work. */
    private fun nextStart(): Downloads { var next: Downloads? = null; rule.runOnUiThread { next = Downloads(graph.appContext, graph.copies, kotlinx.coroutines.MainScope()) }; val before = FakeFiles.deleted
        val pass = { repeat(15) { Thread.sleep(20); rule.waitForIdle() } }
        pass(); assertTrue("an alert can start the app too, with nobody there to read it", next!!.note == null && FakeFiles.deleted == before)
        rule.runOnUiThread { next!!.back() }; pass(); return next!!
    }

    @Test fun a_file_that_did_not_come_before_the_app_ended_leaves_no_empty_one() {
        val go = CountDownLatch(1)
        server(go).use {
            show(notYetHere(pdf())); save(); wait { said("Saving report.pdf") }
            nextStart().note.run { assertEquals("report.pdf", this?.name); assertEquals(Saving.INTERRUPTED, this?.what) }
            assertEquals(1, FakeFiles.deleted)
            assertNull("said once", nextStart().note)
            rule.runOnUiThread { graph.downloads.clear() }; go.countDown()
        }
    }

    @Test fun what_was_there_stays_when_the_app_ended_before_a_file_came() {
        val go = CountDownLatch(1); saved.write("mine".toByteArray())
        server(go).use {
            show(notYetHere(pdf())); save(); wait { said("Saving report.pdf") }
            assertNull(nextStart().note); assertEquals(0, FakeFiles.deleted); assertEquals("mine", saved.toString())
            rule.runOnUiThread { graph.downloads.clear() }; go.countDown()
        }
    }

    /** Writes [some] of the file and then stands still. */
    private fun standsStillAfter(some: Int): Pair<CountDownLatch, CountDownLatch> {
        val there = CountDownLatch(1) to CountDownLatch(1)
        slow = object : java.io.OutputStream() {
            override fun write(b: Int) = saved.write(b)
            override fun write(b: ByteArray, off: Int, len: Int) { saved.write(b, off, minOf(len, some)); there.first.countDown(); there.second.await(5, TimeUnit.SECONDS) }
        }
        return there
    }

    @Test fun half_a_file_goes_at_the_next_start_and_a_whole_one_stays() {
        for ((some, removed) in listOf(4 to 1, 10 to 0)) {
            saved.reset(); FakeFiles.deleted = 0; FakeFiles.there = true
            val (stands, go) = standsStillAfter(some)
            show(pdf()); save(); wait { stands.count == 0L }
            val note = nextStart().note
            assertEquals("$some of 10 bytes", removed, FakeFiles.deleted); assertEquals(removed == 1, note != null)
            go.countDown(); wait { said("Saved: report.pdf") }
        }
    }

    @Test fun a_save_that_runs_when_the_pairing_ends_leaves_nothing_behind() {
        val writing = CountDownLatch(1); val go = CountDownLatch(1)
        slow = object : java.io.OutputStream() { override fun write(b: Int) { writing.countDown(); go.await(5, TimeUnit.SECONDS) } }
        show(pdf()); save()
        wait { writing.count == 0L }
        rule.runOnIdle { graph.downloads.clear() }
        go.countDown()
        wait { FakeFiles.deleted == 1 }
        assertNull(graph.downloads.note)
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
        assertEquals(0, saved.size()); assertNull(graph.downloads.note)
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
