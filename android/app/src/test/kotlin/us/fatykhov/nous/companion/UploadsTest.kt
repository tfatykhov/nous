package us.fatykhov.nous.companion

import android.content.ContentProvider
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.database.Cursor
import android.database.MatrixCursor
import android.net.Uri
import android.os.Looper
import android.provider.OpenableColumns
import androidx.compose.foundation.layout.Column
import androidx.compose.runtime.snapshots.Snapshot
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.launch
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertArrayEquals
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
import org.robolectric.shadows.ShadowToast
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileSource
import java.io.File
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.TimeUnit
import us.fatykhov.nous.companion.ui.Composer
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Themes

/** Another app's files: the last part of the address is the name of one in [folder], and [names] says what it is called. */
class OtherApp : ContentProvider() {
    override fun onCreate() = true
    override fun query(uri: Uri, projection: Array<String>?, selection: String?, args: Array<String>?, order: String?): Cursor =
        MatrixCursor(arrayOf(OpenableColumns.DISPLAY_NAME)).apply { addRow(arrayOf(names[uri.lastPathSegment] ?: uri.lastPathSegment)) }
    override fun getType(uri: Uri) = if (uri.lastPathSegment!!.endsWith("odd")) "text/plain; name=\"\u00fc\"" else if (uri.lastPathSegment!!.endsWith("mp4")) "video/mp4" else if (uri.lastPathSegment!!.endsWith("pdf")) "application/pdf" else "image/*"
    override fun insert(uri: Uri, values: ContentValues?) = null
    override fun update(uri: Uri, values: ContentValues?, selection: String?, args: Array<String>?) = 0
    override fun delete(uri: Uri, selection: String?, args: Array<String>?) = 0
    companion object { lateinit var folder: File; val names = HashMap<String, String>(); var locked = false }
}

/** What the owner picks or shares, against a real socket. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class UploadsTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val asked = Collections.synchronizedList(mutableListOf<RecordedRequest>())
    @Volatile private var upload: (RecordedRequest) -> MockResponse = ::kept
    @Volatile private var chat: MockResponse = json(200, """{"rev":"r1","reset":false,"more":false,"messages":[]}""")
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse = when {
                request.target == "/conversation/files" -> { asked += request; upload(request) }
                "seen=" in request.target -> json(200, """{"rev":"r1","reset":false,"more":false,"messages":[]}""").newBuilder().headersDelay(20, TimeUnit.SECONDS).build()
                else -> chat
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private lateinit var graph: AppGraph
    private val uploads get() = graph.uploads
    private val attached get() = graph.chat.attached

    private fun json(code: Int, body: String) = MockResponse.Builder().code(code).body(body).build()
    private fun id(n: Int) = "00000000-0000-4000-8000-00000000000$n"
    private fun kept(request: RecordedRequest) = json(201, """{"id":"${id(asked.size)}","type":"image","name":"${request.headers["X-Nous-Filename"]}","media_type":"image/jpeg","size":${request.body!!.size},"width":4,"height":3}""")

    @Before fun paired() {
        ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        graph = AppGraph(ctx, FakeBox(), cleartextPermitted = { true })
        graph.settings.baseUrl = base
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
        OtherApp.folder = File(ctx.cacheDir, "other").apply { mkdirs() }
        OtherApp.names.clear(); OtherApp.locked = false
        Robolectric.setupContentProvider(OtherApp::class.java, "other.app")
    }
    @After fun close() { graph.chat.forget(); graph.chat.onScreen(false); server.close() }

    private fun other(name: String, bytes: ByteArray = name.toByteArray()): Uri { File(OtherApp.folder, name).writeBytes(bytes); return offered(name) }
    /** Its stream also fails when it is closed, as Android passes on an error of the sender. */
    private fun offered(name: String) = Uri.parse("content://other.app/$name").also {
        shadowOf(ctx.contentResolver).registerInputStreamSupplier(it) {
            if (OtherApp.locked) throw SecurityException("no longer yours")
            object : java.io.FilterInputStream(File(OtherApp.folder, name).inputStream()) { override fun close() { super.close(); throw java.io.IOException("the sender failed") } }
        }
    }
    private fun until(what: String, done: () -> Boolean) {
        val end = System.nanoTime() + 10_000_000_000
        while (!done()) { check(System.nanoTime() < end) { "never: $what" }; Snapshot.sendApplyNotifications(); shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(2) }
    }
    private fun untilAllAreThere(n: Int = 1) = until("all are there") { attached.size == n && attached.all { it.file != null } }
    private fun trouble() = attached.singleOrNull()?.let { uploads[it.key]?.trouble }

    @Test fun the_bytes_arrive_with_the_name_the_token_and_the_ids_of_the_draft() {
        val jpeg = byteArrayOf(-1, -40, -1, 0, 1, 2)
        uploads.add(listOf(other("a.jpg", jpeg))); untilAllAreThere()
        OtherApp.names["b.pdf"] = "../secret/\u202fÜber uns.pdf"
        uploads.add(listOf(other("b.pdf"))); untilAllAreThere(2)
        val (first, second) = asked
        assertArrayEquals(jpeg, first.body!!.toByteArray())
        assertEquals(listOf("a.jpg", SAMPLE_TOKEN, null), listOf(first.headers["X-Nous-Filename"], first.headers[DeviceToken.HEADER], first.headers["X-Nous-Draft-Files"]))
        assertEquals("a name is only words, without a path", "%E2%80%AF%C3%9Cber%20uns.pdf", second.headers["X-Nous-Filename"])
        assertEquals("application/pdf" to id(1), second.headers["Content-Type"] to second.headers["X-Nous-Draft-Files"])
        assertEquals(listOf(id(1), id(2)), attached.map { it.file!!.id })
        // It is not loaded back: the copy is there already, and none is left where it waited.
        var copy: ByteArray? = null
        val source = FileSource.of(attached.first().file!!)
        graph.mainScope.launch { copy = graph.copies.use(source) { it.readBytes() } }
        until("the copy is read") { copy != null }
        assertArrayEquals(jpeg, copy)
        assertEquals(2, asked.size)
        assertEquals(0, File(ctx.cacheDir, "chat-uploads").list().orEmpty().size)
    }

    @Test fun a_refused_file_says_why_and_can_be_tried_again_without_the_other_app() {
        upload = { json(415, """{"error":{"code":"UNSUPPORTED","message":"Nous reads pictures, PDFs and text files."}}""") }
        uploads.add(listOf(other("a.jpg")))
        until("it is refused") { trouble() != null }
        assertEquals("Nous reads pictures, PDFs and text files.", trouble())
        OtherApp.locked = true
        upload = ::kept
        uploads.retry(attached.single().key)
        untilAllAreThere()
        assertArrayEquals("a.jpg".toByteArray(), asked.last().body!!.toByteArray())
    }

    @Test fun a_file_that_cannot_be_read_says_so_and_is_not_sent() {
        OtherApp.locked = true
        uploads.add(listOf(other("a.jpg")))
        until("it has failed") { trouble() != null }
        assertEquals("This file could not be read.", trouble())
        OtherApp.locked = false
        File(OtherApp.folder, "long.pdf").let { java.io.RandomAccessFile(it, "rw").use { f -> f.setLength(32L * 1024 * 1024 + 1) } }
        uploads.remove(attached.single().key)
        uploads.add(listOf(offered("long.pdf")))
        until("it is too long") { trouble() != null }
        assertEquals("This file is too large. The limit is 32 MB.", trouble())
        assertEquals("nothing of it is kept", 0, File(ctx.cacheDir, "chat-uploads").list().orEmpty().size)
        assertEquals(0, asked.size)
    }

    @Test fun a_video_is_refused_before_it_is_read() {
        OtherApp.locked = true   // a read would say that it cannot be read
        uploads.add(listOf(other("clip.mp4")))
        until("it is refused") { trouble() != null }
        assertEquals("Nous reads pictures, PDFs and text files.", trouble())
        assertEquals(0, asked.size)
    }

    @Test fun only_what_another_app_offers_is_taken() {
        val own = File(ctx.noBackupFilesDir, "device.properties")
        uploads.add(listOf(Uri.fromFile(own), Uri.parse(own.path), Uri.parse("content://${ctx.packageName}.files/device.properties"), Uri.parse("content://0@${ctx.packageName}/x"), Uri.parse("https://other.app/a.jpg")))
        uploads.add(listOf(other("a.jpg"))); untilAllAreThere()
        assertEquals(listOf("a.jpg"), attached.map { it.name })
    }

    @Test fun a_type_that_no_header_can_hold_is_not_sent() {
        uploads.add(listOf(other("a.odd"))); untilAllAreThere()
        assertEquals("application/octet-stream", asked.single().headers["Content-Type"])
    }

    /** Android does not always check what is in the list. With nothing left of it, the app says so. */
    @Test fun a_share_of_something_else_than_addresses_is_let_be() {
        graph.chat.onScreen(true)
        takeShared(graph, Intent(Intent.ACTION_SEND_MULTIPLE).putParcelableArrayListExtra(Intent.EXTRA_STREAM, arrayListOf(android.os.Bundle(), other("a.jpg"))))
        untilAllAreThere()
        assertEquals(1, asked.size)
        assertEquals(null, ShadowToast.getTextOfLatestToast())
        takeShared(graph, Intent(Intent.ACTION_SEND_MULTIPLE).putParcelableArrayListExtra(Intent.EXTRA_STREAM, arrayListOf(Uri.parse("file:///sdcard/a.jpg"))))
        until("it is said") { ShadowToast.getTextOfLatestToast() == "Nothing was attached." }
        assertEquals(1, attached.size)
    }

    @Test fun five_files_and_what_is_removed_does_not_come_back() {
        upload = { kept(it).newBuilder().headersDelay(300, TimeUnit.MILLISECONDS).build() }
        uploads.add((1..6).map { other("$it.jpg") })
        until("the sixth is refused") { uploads.tooMany }
        assertEquals(5, attached.size)
        uploads.remove(attached.first().key)
        assertFalse(uploads.tooMany)
        untilAllAreThere(4)
        assertEquals(listOf("2.jpg", "3.jpg", "4.jpg", "5.jpg"), attached.map { it.name })
    }

    /** A bitmap stands for every kind that Nous does not read. */
    @Test fun a_picture_of_a_kind_that_nous_does_not_read_is_sent_as_a_jpeg() {
        val bmp = java.nio.ByteBuffer.allocate(54 + 16).order(java.nio.ByteOrder.LITTLE_ENDIAN).apply {
            put('B'.code.toByte()); put('M'.code.toByte()); putInt(70); putInt(0); putInt(54); putInt(40); putInt(2); putInt(2); putShort(1); putShort(24); putInt(0); putInt(16)
        }.array()
        uploads.add(listOf(other("photo.heic", bmp))); untilAllAreThere()
        val sent = asked.single()
        assertEquals("photo.jpg" to "image/jpeg", sent.headers["X-Nous-Filename"] to sent.headers["Content-Type"])
        assertEquals(listOf(-1, -40, -1), sent.body!!.toByteArray().take(3).map { it.toInt() })
    }

    @Test fun the_end_of_the_pairing_ends_uploads_and_takes_the_copies() {
        upload = { kept(it).newBuilder().headersDelay(5, TimeUnit.SECONDS).build() }
        uploads.add(listOf(other("a.jpg")))
        until("it is on its way") { asked.size == 1 }
        graph.credential.clear()
        until("the copy is gone") { !File(ctx.cacheDir, "chat-uploads").exists() }
        assertEquals(emptyList<Any>(), attached)
        assertNull(trouble())
    }

    @Test fun the_rows_above_the_field_say_what_happens() {
        graph.chat.onScreen(true)
        rule.setContent { NousThemed(Themes.day) { Column { Composer(graph, { graph.chat }) } } }
        rule.onNodeWithText("Attach").performClick()
        rule.onNodeWithText("Pictures").assertExists()
        rule.onNodeWithText("Files").assertExists()
        upload = { json(415, """{"error":{"code":"UNSUPPORTED","message":"Nous reads pictures, PDFs and text files."}}""") }
        rule.runOnIdle { uploads.add(listOf(other("a.jpg"))) }
        until("it is refused") { trouble() != null }
        rule.onNodeWithText("Nous reads pictures, PDFs and text files.").assertExists()
        upload = ::kept
        rule.onNodeWithContentDescription("Try again: a.jpg").performClick()
        untilAllAreThere()
        rule.onNodeWithText("Nous reads pictures, PDFs and text files.").assertDoesNotExist()
        rule.runOnIdle { uploads.add((1..5).map { other("$it.pdf") }) }
        until("the sixth is refused") { uploads.tooMany }
        rule.onNodeWithText("Attach up to five files per message.").assertExists()
        rule.onNodeWithText("Attach").assertIsNotEnabled()
        rule.onNodeWithContentDescription("Remove a.jpg").performClick()
        rule.onNodeWithText("a.jpg").assertDoesNotExist()
        rule.onNodeWithText("Attach").assertIsEnabled()
    }

    // ------------------------------------------------- "Share" in another app

    private fun share(vararg files: Uri, words: String? = null) = Intent(if (files.size > 1) Intent.ACTION_SEND_MULTIPLE else Intent.ACTION_SEND).apply {
        if (files.size > 1) putParcelableArrayListExtra(Intent.EXTRA_STREAM, ArrayList(files.toList())) else files.singleOrNull()?.let { putExtra(Intent.EXTRA_STREAM, it) }
        words?.let { putExtra(Intent.EXTRA_TEXT, it) }
    }

    @Test fun what_is_shared_waits_in_the_message_field() {
        graph.chat.onScreen(true)
        graph.chat.draft = "Look at this:"
        takeShared(graph, share(other("a.jpg"), other("b.jpg"), words = "https://a.b"))
        until("both are there") { attached.size == 2 && attached.all { it.file != null } }
        assertEquals("Look at this:\nhttps://a.b", graph.chat.draft)
        assertEquals("nothing is sent by itself", 0, graph.chat.entries.size)
        takeShared(graph, share(other("c.jpg")).addFlags(Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY))
        shadowOf(Looper.getMainLooper()).idle()
        assertEquals("the same one from the list of recent apps", 2, attached.size)
    }

    @Test fun without_a_chat_or_a_pairing_a_share_says_so() {
        chat = json(404, """{"error":{"code":"CHAT_OFF","message":"Off."}}""")
        graph.chat.onScreen(true)
        takeShared(graph, share(other("a.jpg"), words = "Hi"))
        until("it is said") { ShadowToast.getTextOfLatestToast() != null }
        assertEquals("Nothing was attached. This device has no chat with Nous at the moment.", ShadowToast.getTextOfLatestToast())
        graph.credential.clear()
        takeShared(graph, share(other("a.jpg"), words = "Hi"))
        until("it is said") { "Pair" in ShadowToast.getTextOfLatestToast() }
        assertEquals("" to 0, graph.chat.draft to attached.size)
        assertEquals(0, asked.size)
    }
}
