package us.fatykhov.nous.companion

import android.content.Context
import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.HttpUrl.Companion.toHttpUrl
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.DeviceCredential
import us.fatykhov.nous.companion.data.FileCopies
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.FileTrouble
import us.fatykhov.nous.companion.data.OkHttpTransport
import us.fatykhov.nous.companion.data.Settings
import us.fatykhov.nous.companion.data.Trouble
import java.io.File
import java.net.InetAddress
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** One copy for each file, against a real socket: who gets the device token, what counts as the file, and when a copy goes. */
@OptIn(ExperimentalCoroutinesApi::class)
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
class FileCopiesTest {
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val server = MockWebServer()
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val folder = File(ctx.cacheDir, "chat-files")
    private val base get() = "http://localhost:${server.port}"
    private lateinit var http: OkHttpTransport

    @Before fun paired() {
        folder.deleteRecursively()
        server.start(InetAddress.getByName("127.0.0.1"), 0)
        val credential = DeviceCredential(File(ctx.noBackupFilesDir, "device.properties"), FakeBox())
        credential.clear()
        assertTrue(credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), base))
        http = OkHttpTransport(Settings(ctx).apply { baseUrl = base }, credential, debuggable = true)
    }
    @After fun close() { scope.cancel(); server.close() }

    private fun copies(most: Long = 1_000, one: Long = 500) = FileCopies(folder, { base }, http.files, http.elsewhere, scope, most, one)
    private fun chat(n: Int, size: Int = 5) = FileSource.of(ChatFile(ChatFile.Kind.FILE, "00000000-0000-4000-8000-00000000000$n", "a", "", size.toLong(), null, null, null))
    private fun card(path: String = "/dashboard/v2/a.png") = FileSource.of(CardMedia.File("$base$path".toHttpUrl(), null))
    private fun answer(body: String = "hello", code: Int = 200, location: String? = null) =
        server.enqueue(MockResponse.Builder().code(code).body(body).apply { if (location != null) addHeader("Location", location) }.build())

    /** Lets the main thread go on until [done]. */
    private fun until(what: String, done: () -> Boolean) {
        val end = System.nanoTime() + 10_000_000_000
        while (!done()) { check(System.nanoTime() < end) { "never: $what" }; shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(2) }
    }
    private fun <T> Deferred<T>.result(): T { until("an end") { isCompleted }; return getCompleted() }
    /** The words of the file, or why there are none. */
    private fun FileCopies.ask(source: FileSource) = scope.async { try { use(source) { it.readText() } } catch (e: FileTrouble) { e.trouble.name } }
    private fun FileCopies.read(source: FileSource) = ask(source).result()
    private fun request() = server.takeRequest(5, TimeUnit.SECONDS)!!
    private fun names() = folder.list().orEmpty().toSet()

    @Test fun only_a_file_of_the_chat_is_asked_for_with_the_device_token() {
        val copies = copies()
        answer(); assertEquals("hello", copies.read(chat(1)))
        request().let { assertEquals("/conversation/files/00000000-0000-4000-8000-000000000001", it.url.encodedPath); assertEquals(SAMPLE_TOKEN, it.headers[DeviceToken.HEADER]) }
        answer(); assertEquals("hello", copies.read(FileSource.preview("vimeo-76979871")))
        request().let { assertEquals("/companion/previews/vimeo-76979871", it.target); assertEquals(SAMPLE_TOKEN, it.headers[DeviceToken.HEADER]) }
        answer(); assertEquals("hello", copies.read(card()))
        assertNull(request().headers[DeviceToken.HEADER])
        assertEquals("hello", copies.read(chat(1))); assertEquals("hello", copies.read(card()))
        assertEquals("each was fetched once", 3, server.requestCount)
    }

    @Test fun what_is_not_the_file_is_never_kept() {
        val copies = copies()
        for ((n, case) in listOf<Triple<() -> Unit, FileSource, Trouble>>(
            Triple({ answer(code = 404) }, chat(1), Trouble.GONE), Triple({ answer(code = 404) }, card(), Trouble.NOT_HERE),
            Triple({ answer(code = 302, location = "$base/elsewhere") }, card(), Trouble.NOT_HERE), Triple({ answer(code = 302, location = "$base/login") }, chat(1), Trouble.LOST),
            Triple({ answer(code = 503) }, chat(1), Trouble.LOST), Triple({ answer("a login page") }, chat(1), Trouble.LOST),
            Triple({ answer("x".repeat(501)) }, card(), Trouble.NOT_HERE), Triple({ answer("x".repeat(501)) }, chat(1, size = 501), Trouble.NOT_HERE),
        ).withIndex()) {
            val (say, source, trouble) = case
            say(); assertEquals("case $n", trouble.name, copies.read(source)); assertEquals("case $n", emptySet<String>(), names())
        }
        assertEquals("no redirect was followed", 8, server.requestCount)
        answer(); assertEquals("another try", "hello", copies.read(chat(1)))
    }

    @Test fun two_who_ask_wait_for_one_download_and_the_last_to_leave_ends_it() {
        val copies = copies()
        server.enqueue(MockResponse.Builder().body("hello").headersDelay(300, TimeUnit.MILLISECONDS).build())
        val a = copies.ask(chat(1)); val b = copies.ask(chat(1))
        assertEquals("hello", a.result()); assertEquals("hello", b.result()); assertEquals(1, server.requestCount)

        server.enqueue(MockResponse.Builder().body("hello").headersDelay(60, TimeUnit.SECONDS).build())
        val c = copies.ask(chat(2))
        until("a request") { server.requestCount == 2 }
        assertTrue(copies.coming.isNotEmpty())
        c.cancel()
        until("an end") { copies.coming.isEmpty() && names().none { it.endsWith(".part") } }
        answer(); assertEquals("hello", copies.read(chat(2)))
    }

    @Test fun a_copy_that_android_has_removed_is_fetched_again() {
        val copies = copies()
        answer(); copies.read(chat(1)); folder.deleteRecursively()
        answer("again"); assertEquals("again", copies.read(chat(1)))
    }

    @Test fun the_oldest_go_first_but_never_one_in_use() {
        val copies = copies(most = 12)
        for (n in 1..2) { answer(); copies.read(chat(n)); File(folder, chat(n).key).setLastModified(n * 1_000_000L) }
        val leave = CompletableDeferred<Unit>(); var used = false
        val user = scope.async { copies.use(chat(1)) { used = true; leave.await() } }
        until("a use") { used }
        File(folder, chat(1).key).setLastModified(1_000_000L)
        answer(); copies.read(chat(3))
        assertEquals(setOf(chat(1).key, chat(3).key), names())
        leave.complete(Unit); user.result()
    }

    @Test fun the_end_of_the_pairing_ends_downloads_and_removes_every_copy() {
        val copies = copies()
        answer(); copies.read(chat(1))
        server.enqueue(MockResponse.Builder().body("hello").headersDelay(60, TimeUnit.SECONDS).build())
        val waiting = copies.ask(chat(2))
        until("a request") { server.requestCount == 2 }
        copies.clear()
        assertEquals("LOST", waiting.result())
        until("an empty place") { !folder.exists() }
        answer("next"); assertEquals("next", copies.read(chat(3, size = 4)))
    }

    @Test fun a_download_ends_with_the_pairing_also_when_every_other_thread_is_taken() {
        val copies = copies(); val leave = CountDownLatch(1)
        answer(); copies.read(chat(1))
        try {
            repeat(63) { scope.launch(Dispatchers.IO) { leave.await() } }   // of the 64 that there are
            server.enqueue(MockResponse.Builder().body("hello").headersDelay(60, TimeUnit.SECONDS).build())
            val waiting = copies.ask(chat(2))
            until("a request") { server.requestCount == 2 }
            copies.clear()
            assertEquals("LOST", waiting.result())
        } finally { leave.countDown() }
    }

    @Test fun what_was_left_half_done_goes_at_the_start() {
        folder.mkdirs(); File(folder, "x.1.part").writeText("hel"); File(folder, chat(1).key).writeText("hello")
        val copies = copies()
        assertEquals("hello", copies.read(chat(1)))
        assertEquals(setOf(chat(1).key), names())
        assertFalse(server.requestCount > 0)
    }

    @Test fun what_nous_saw_goes_after_seven_days_also_while_the_app_runs() {
        val copies = copies(); folder.mkdirs()
        fun put(name: String, days: Long) = File(folder, name).run { writeText("x"); setLastModified(System.currentTimeMillis() - days * 86_400_000) }
        put("seen-ab-1", 8); put("seen-ab-2", 6); put(chat(1).key, 30)
        copies.expire()
        until("the old one has gone") { "seen-ab-1" !in names() }
        assertEquals(setOf("seen-ab-2", chat(1).key), names())
    }
}
