package us.fatykhov.nous.companion

import android.app.NotificationManager
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.net.Uri
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleRegistry
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.messaging.RemoteMessage
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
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
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.People
import us.fatykhov.nous.companion.data.Details
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.data.Settings
import us.fatykhov.nous.companion.push.NousMessagingService
import us.fatykhov.nous.companion.push.Notifications

/** The real app as a phone runs it: its messaging service gets the pushes, its activity the taps. */
@RunWith(RobolectricTestRunner::class)
@Config(application = NousApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class PushAndTapTest {
    @get:Rule val rule = createEmptyComposeRule()
    private val app = ApplicationProvider.getApplicationContext<NousApp>()
    private val nm = app.getSystemService(NotificationManager::class.java)
    private val process = ProcessLifecycleOwner.get().lifecycle as LifecycleRegistry

    private fun push(type: String, id: String, priority: Int = 0) = Robolectric.buildService(NousMessagingService::class.java).get()
        .onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("v" to "1", "type" to type, "surface_id" to id, "priority" to "$priority")).build())
    private fun shown() = nm.activeNotifications.map { it.tag }

    @Before fun configure() {
        process.removeObserver(app.people)   // or this app would connect when a test puts the process in front
        app.graph.settings.baseUrl = "https://nous.invalid"
    }

    @Test fun an_approval_is_announced_with_the_app_in_front() {
        process.currentState = Lifecycle.State.STARTED
        try {
            push("surface", "approval", priority = 2)
            push("surface", "update", priority = 1)
            assertEquals(listOf("approval"), shown())
        } finally {
            process.currentState = Lifecycle.State.CREATED
        }
    }

    @Test fun a_tap_opens_the_card_and_its_notification_stays_until_the_answer() {
        app.graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[{"id":"root","component":"Text","text":"May I?"}]}}""").jsonObject)
        app.graph.store.connection = Connection.LIVE
        push("surface", "s", priority = 2)
        val tap = shadowOf(nm.activeNotifications.single().notification.contentIntent).savedIntent
        Robolectric.buildActivity(MainActivity::class.java, tap).setup()
        rule.onNodeWithText("May I?").assertExists()
        assertEquals(listOf("s"), shown())
        push("dismiss", "s")   // what Nous sends once the card is answered
        assertEquals(emptyList<String>(), shown())
    }

    @Test fun a_tap_on_a_replys_alert_uncovers_the_chat_and_says_which_reply() {
        app.graph.details = Details(7)
        Robolectric.buildActivity(MainActivity::class.java, Intent(app, MainActivity::class.java).setData(Uri.parse("nouscompanion://c/42"))).setup()
        assertEquals(42L, app.graph.answer)
        assertNull(app.graph.details)
        // Without a pairing nothing is fetched and nothing is said.
        Robolectric.buildService(NousMessagingService::class.java).get().onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("type" to "reply", "id" to "42", "status" to "done")).build())
        assertEquals(emptyList<String>(), shown())
    }

    @Test fun an_open_page_does_not_cover_what_a_tap_brings() {
        val screen = Robolectric.buildActivity(MainActivity::class.java, Intent(app, MainActivity::class.java)).setup()
        app.graph.page = "owner:nous:page:garden"
        screen.newIntent(Intent(app, MainActivity::class.java).setData(Uri.parse("nouscompanion://s/another")))
        assertNull(app.graph.page)
    }

    /** Two people. The first is on the screen, the second has the screen lock on. */
    private fun two(): Pair<AppGraph, AppGraph> {
        app.applicationInfo.flags = app.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE.inv()   // as the app that is given out
        Settings(app, Home.of(app, "p1")!!.also { it.files.mkdirs() }).run { kept = true; baseUrl = "https://bea.invalid"; askLock = true }
        val people = People(app) { home, device -> AppGraph(app, FakeBox(), cleartextPermitted = { true }, home = home, device = device) }
        NousApp::class.java.getDeclaredField("people").apply { isAccessible = true }.set(app, people)
        return people.connected.let { (first, second) -> assertSame(first, app.graph); first to second }
    }

    @Test fun an_alert_reaches_only_the_person_it_names() {
        val (first, second) = two()
        fun push(installation: String?) = Robolectric.buildService(NousMessagingService::class.java).get()
            .onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("v" to "1", "type" to "surface", "surface_id" to "s", "title" to "Water the beds?", "priority" to "2") + listOfNotNull(installation?.let { "installation" to it })).build())
        push(null); push("somebody-else")
        assertEquals("whose it is cannot be known", emptyList<String>(), shown())
        push(second.settings.installationId)
        assertEquals(listOf("p1/s"), shown())
        assertEquals("behind the lock without content", "Nous needs you", nm.activeNotifications.single().notification.extras.getCharSequence("android.title").toString())
        push(first.settings.installationId)
        assertEquals(setOf("p1/s", "s"), shown().toSet())
    }

    @Test fun a_tap_changes_to_the_person_and_stays_behind_their_lock() {
        val (_, second) = two()
        second.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[{"id":"root","component":"Text","text":"May I?"}]}}""").jsonObject)
        second.store.connection = Connection.LIVE
        Notifications.post(second.home, "s", "Nous needs you", "", 2, null)
        val tap = shadowOf(nm.activeNotifications.single().notification.contentIntent).savedIntent
        assertEquals("p1", tap.data!!.getQueryParameter("p"))
        Robolectric.buildActivity(MainActivity::class.java, tap).setup()
        assertSame(second, app.people.shown); assertTrue(second.locked)
        rule.onNodeWithText("Unlock").assertExists(); rule.onNodeWithText("May I?").assertDoesNotExist()
        rule.runOnUiThread { second.unlock() }
        rule.onNodeWithText("May I?").assertExists()
    }

    @Test fun a_link_leads_to_a_question_and_a_wrong_or_old_one_to_nothing() {
        val (first, _) = two()
        fun link(address: String) = Intent(Intent.ACTION_VIEW, Uri.parse("nouscompanion://connect").buildUpon().appendQueryParameter("a", address).appendQueryParameter("c", "K7QM2XRD").appendQueryParameter("n", "Cem").build(), app, MainActivity::class.java)
        val screen = Robolectric.buildActivity(MainActivity::class.java, link("http://cem.example")).setup()
        assertNull("http", app.people.link)
        for (address in listOf("https://nous.example@cem.example", "https://nous.example:pass@cem.example", "https://@", "nonsense", "")) { screen.newIntent(link(address)); assertNull(address, app.people.link) }
        screen.newIntent(link("https://cem.example").addFlags(Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY))
        assertNull("from the list of recent apps", app.people.link)
        screen.newIntent(Intent(Intent.ACTION_VIEW, Uri.parse("nouscompanion:connect"), app, MainActivity::class.java))
        assertNull(app.people.adding); assertSame(first, app.people.shown)
        screen.newIntent(link("https://cem.example"))
        assertEquals("https://cem.example", app.people.link!!.address)
        rule.onNodeWithText("Connect as Cem?").assertExists(); rule.onNodeWithText("cem.example").assertExists()
    }

    @Test fun a_push_about_a_reply_brings_its_alert() {
        app.applicationInfo.flags = app.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE
        val graph = AppGraph(app, FakeBox(), cleartextPermitted = { true })
        graph.settings.baseUrl = "http://localhost:9"   // nobody answers there
        assertTrue(graph.credential.save(Paired(SAMPLE_TOKEN, "d-1", "Pixel", null), "http://localhost:9"))
        NousApp::class.java.getDeclaredField("people").apply { isAccessible = true }.set(app, People(app) { _, _ -> graph })
        Robolectric.buildService(NousMessagingService::class.java).get().onMessageReceived(RemoteMessage.Builder("x").setData(mapOf("type" to "reply", "id" to "160", "status" to "done")).build())
        assertEquals("Nous answered", nm.activeNotifications.single().notification.extras.getCharSequence("android.title").toString())
    }
}
