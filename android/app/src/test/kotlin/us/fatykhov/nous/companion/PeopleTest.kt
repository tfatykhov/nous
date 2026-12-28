package us.fatykhov.nous.companion

import android.app.KeyguardManager
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.content.pm.ApplicationInfo
import android.os.Looper
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasContentDescription
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextReplacement
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleOwner
import androidx.lifecycle.LifecycleRegistry
import androidx.test.core.app.ApplicationProvider
import com.google.firebase.FirebaseApp
import kotlinx.coroutines.launch
import mockwebserver3.Dispatcher
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import mockwebserver3.RecordedRequest
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.DeviceToken
import us.fatykhov.nous.companion.core.Paired
import us.fatykhov.nous.companion.core.PairingLink
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Update
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Appearance
import us.fatykhov.nous.companion.data.DeviceCredential
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.data.People
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.push.NoAlerts
import us.fatykhov.nous.companion.push.Notifications
import us.fatykhov.nous.companion.push.Tombstones
import us.fatykhov.nous.companion.push.UpdateAlerts
import us.fatykhov.nous.companion.ui.CompanionRoot
import us.fatykhov.nous.companion.ui.Route
import java.io.File
import java.net.InetAddress
import java.util.Properties
import java.util.concurrent.CopyOnWriteArrayList

/** Several people on one device: nothing of one is shown, sent or kept under another, and who was there before is the first of them. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class PeopleTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()
    private val seen = CopyOnWriteArrayList<RecordedRequest>()
    /** What the redeem says of the person. */
    private var person: String? = "Bea"
    private val server = MockWebServer().apply {
        dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                seen += request
                val (code, body) = when (request.url.encodedPath) {
                    "/a2ui/devices/redeem" -> 200 to """{"device_id":"d-2","name":"Tablet","token":"$SECOND"${person?.let { ""","person":"$it"""" }.orEmpty()}}"""
                    "/a2ui/devices/unpair" -> 200 to """{"revoked":true}"""
                    "/a2ui/surfaces" -> 200 to """{"latest_seq":0,"surfaces":[]}"""
                    "/a2ui/push/config" -> 404 to "Not Found"
                    else -> 200 to "{}"
                }
                return MockResponse.Builder().code(code).body(body).build()
            }
        }
        start(InetAddress.getByName("127.0.0.1"), 0)
    }
    private val base = "http://localhost:${server.port}"
    private val made = mutableListOf<AppGraph>()
    private var route by mutableStateOf<Route>(Route.Chat)
    private val owner = object : LifecycleOwner { override val lifecycle = LifecycleRegistry.createUnsafe(this).apply { currentState = Lifecycle.State.RESUMED } }

    @Before fun debuggable() { ctx.applicationInfo.flags = ctx.applicationInfo.flags or ApplicationInfo.FLAG_DEBUGGABLE }
    @After fun close() { made.forEach { it.engine.stop() }; server.close() }

    private fun people() = People(ctx) { home, device -> AppGraph(ctx, FakeBox(), cleartextPermitted = { true }, home = home, device = device).also { made += it } }

    /** The files as version 0.1.254 wrote them. */
    private fun before() {
        val folder = ctx.noBackupFilesDir
        File(folder, "companion.properties").outputStream().use {
            Properties().apply { putAll(mapOf("baseUrl" to base, "deviceName" to "Tablet", "installationId" to "i-1", "appearance" to "DARK", "readReplies" to "true", "registration" to "DONE")) }.store(it, null)
        }
        assertTrue(DeviceCredential(File(folder, "device.properties"), FakeBox()).save(Paired(SAMPLE_TOKEN, "d-1", "Tablet", null), base))
        File(folder, "chat.json").writeText("""{"draft":"Water the beds","entries":[]}""")
        File(ctx.cacheDir, "chat-files").mkdirs(); File(ctx.cacheDir, "chat-files/f-1").writeText("a plan")
    }

    private fun idle(what: String, done: () -> Boolean) {
        val end = System.currentTimeMillis() + 5_000
        while (!done() && System.currentTimeMillis() < end) { shadowOf(Looper.getMainLooper()).idle(); Thread.sleep(10) }
        assertTrue(what, done())
    }

    /** One more person beside those who are there, paired by typing. */
    private fun second(people: People, name: String? = "Bea"): AppGraph {
        person = name
        people.add()
        val new = people.shown
        new.settings.baseUrl = base
        new.pairing.pair("K7QM2XRD")
        idle("the pairing is done") { people.adding == null && !new.pairing.state.busy }
        return new
    }

    @Test fun whoWasThereBeforeIsTheFirstPerson() {
        before()
        val folder = ctx.noBackupFilesDir.list()!!.toSet()
        val people = people()
        val first = people.connected.single()
        assertSame(first, people.shown)
        assertNotNull("no new pairing", first.credential.pairedFor(base))
        assertEquals("i-1", first.settings.installationId)
        assertEquals("Water the beds", first.chat.draft)
        assertTrue(first.settings.readReplies)
        assertEquals(Appearance.DARK, first.settings.appearance)
        assertFalse("nothing is asked", first.locked)
        idle("its copies stay") { first.home.copies.resolve("f-1").exists() }
        assertEquals("nothing moves", folder, ctx.noBackupFilesDir.list()!!.toSet())
        assertSame("an alert of a server that names nobody", first, people.addressed(null))
        assertSame(first, people.addressed("i-1"))
        assertNull(people.addressed("i-0"))
    }

    @Test fun twoPeopleAtOneAddressShareNothing() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        assertSame(new, people.shown)
        assertEquals(listOf(first, new), people.connected)
        assertEquals("Bea", people.nameOf(new)); assertEquals("Person 1", people.nameOf(first))
        assertNotEquals(first.settings.installationId, new.settings.installationId)
        assertEquals("", new.chat.draft)
        assertFalse("a choice of the first", new.settings.readReplies)
        assertEquals("the look is the device's", Appearance.DARK, new.settings.appearance)
        new.settings.appearance = Appearance.LIGHT
        assertEquals(Appearance.LIGHT, first.settings.appearance)
        new.chat.draft = "Mine"
        people.show(first)
        assertEquals("a draft stays with its person", "Water the beds", first.chat.draft)
        // Each is known to Nous by their own token only.
        seen.clear()
        Thread { kotlinx.coroutines.runBlocking { first.http.get("/a"); new.http.get("/b") } }.apply { start(); join() }
        assertEquals(listOf("/a" to SAMPLE_TOKEN, "/b" to SECOND), seen.map { it.url.encodedPath to it.headers[DeviceToken.HEADER] })
        assertNull("nobody is meant when two could be", people.addressed(null))
        assertSame(new, people.addressed(new.settings.installationId))
        // The app begins anew.
        people.show(new)
        val again = people()
        assertEquals("who was on the screen last", new.home.id, again.shown.home.id)
        assertEquals(listOf("Water the beds", "Mine"), again.connected.map { it.chat.draft })
    }

    @Test fun onlyThePersonOnTheScreenIsConnected() {
        before()
        val people = people(); val first = people.shown
        people.onStart(owner)
        idle("the first is connected") { first.lifecycle.inForeground }
        val new = second(people)
        assertFalse(first.lifecycle.inForeground); assertTrue(new.lifecycle.inForeground)
        assertFalse(first.seen); assertTrue(new.seen)
        seen.clear()
        people.show(first)
        assertTrue(first.lifecycle.inForeground); assertFalse(new.lifecycle.inForeground)
        idle("the first reads its cards") { seen.any { it.url.encodedPath == "/a2ui/surfaces" } }
        assertEquals(setOf<String?>(SAMPLE_TOKEN), seen.filter { it.url.encodedPath != "/health" }.map { it.headers[DeviceToken.HEADER] }.toSet())
        people.onStop(owner)
    }

    @Test fun whoIsRemovedTakesOnlyTheirOwn() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        for (one in listOf(first, new)) { Notifications.post(one.home, "s1", "t", "b", 2, null); Tombstones.add(one.home, "old"); File(one.home.cache, "chat-files").mkdirs(); File(one.home.cache, "chat-files/x").writeText("x") }
        val nm = ctx.getSystemService(NotificationManager::class.java)
        assertEquals("the same card of two people", 2, nm.activeNotifications.size)
        new.pairing.disconnect { }
        idle("their files are gone") { !new.home.files.exists() && !new.home.cache.exists() }
        assertEquals(listOf(first), people.connected); assertSame(first, people.shown)
        assertEquals(listOf("s1"), nm.activeNotifications.map { it.tag })
        assertFalse(Tombstones.contains(Home(ctx, new.home.id), "old")); assertTrue(Tombstones.contains(first.home, "old"))
        assertEquals("Water the beds", first.chat.draft); assertNotNull(first.credential.pairedFor(base)); assertTrue(first.home.copies.resolve("x").exists())
        // The first can go as well, and the other stays.
        val third = second(people, "Cem")
        first.pairing.disconnect { }
        idle("the first is gone") { people.connected == listOf(third) }
        assertNotNull(third.credential.pairedFor(base))
        assertEquals(listOf(third.home.id), people().connected.map { it.home.id })
    }

    /** The folders of the others lie inside that of the first. */
    @Test fun theFirstOneGoesAndNothingOfTheOthersIsTouched() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        new.settings.readReplies = true; new.settings.askLock = true
        new.home.preferences(Home.SAVES).edit().putString("a", "b").commit()
        File(new.home.files, "chat.json").writeText("""{"draft":"Fire the kiln","entries":[]}""")
        File(new.home.cache, "chat-files").mkdirs(); File(new.home.cache, "chat-files/x").writeText("a plan")
        Tombstones.add(first.home, "old")
        fun theirs() = listOf(new.home.files, new.home.cache).flatMap { it.walkTopDown().filter(File::isFile).toList() }.associate { it.path to it.readText() }
        people.show(first); shadowOf(Looper.getMainLooper()).idle()
        val was = theirs(); assertTrue("$was", was.size >= 4)
        SeenKeys.names.clear(); SeenKeys.names += listOf(first.home.key, new.home.key)
        java.security.Security.addProvider(SeenKeys.Shop())
        try {
            first.pairing.disconnect { }
            idle("the first is gone, to the end") { people.connected == listOf(new) && !Tombstones.contains(first.home, "old") }
        } finally { java.security.Security.removeProvider("AndroidKeyStore") }
        assertEquals("only the key of the first is deleted", setOf(new.home.key), SeenKeys.names)
        assertEquals(was, theirs()); assertEquals("b", new.home.preferences(Home.SAVES).getString("a", null))
        assertFalse(first.settings.configured); assertNull(first.credential.pairedFor(base))
        // And so it is when the app starts anew.
        people().connected.single().run {
            assertEquals(new.home.id, home.id); assertEquals(new.settings.installationId, settings.installationId); assertEquals("Bea", settings.personName)
            assertTrue(settings.readReplies && settings.askLock); assertNotNull(credential.pairedFor(base))
        }
    }

    @Test fun whoLeavesTheScreenKeepsNoPicturesInMemory() {
        before()
        val people = people(); val first = people.shown
        val source = FileSource.preview("p-1"); val room = Room(4, 4)
        File(first.home.cache, "chat-files/p-1").outputStream().use { android.graphics.Bitmap.createBitmap(4, 4, android.graphics.Bitmap.Config.ARGB_8888).compress(android.graphics.Bitmap.CompressFormat.PNG, 100, it) }
        first.mainScope.launch { first.pictures.read(first.copies, source, room) }
        idle("the picture is kept") { first.pictures.kept(source, room) != null }
        second(people)
        assertNull(first.pictures.kept(source, room))
    }

    @Test fun nobodyIsLeftOfOneWhoWasNotAdded() {
        before()
        val people = people(); val first = people.shown
        people.add()
        val half = people.shown
        half.settings.baseUrl = base
        assertEquals("no alert is for them", listOf(first), people.connected)
        people.cancelAdding()
        assertSame(first, people.shown)
        idle("the place is gone") { !half.home.files.exists() }
        // The app was ended in between.
        people.add(); val left = people.shown.home
        assertTrue(left.files.exists())
        val again = people()
        assertEquals(listOf(""), again.connected.map { it.home.id })
        idle("cleared at the next start") { !left.files.exists() }
    }

    @Test fun aLinkAsksBeforeAnythingIsSent() {
        before()
        val people = people(); val first = people.shown
        rule.setContent { CompanionRoot(people, route) { route = it } }
        rule.runOnIdle { people.asked(PairingLink(base, "K7QM2XRD", "Bea")) }
        rule.waitForIdle()
        rule.onNode(hasText("Connect as Bea?")).assertExists()
        rule.onNode(hasText(base)).assertExists()
        rule.onNode(hasText("Person 1 is connected to this address already", substring = true)).assertExists()
        assertTrue("before the press", seen.none { it.url.encodedPath in listOf("/health", "/a2ui/devices/redeem") })
        rule.onNode(hasText("Not now")).performScrollTo().performClick()
        rule.waitForIdle()
        assertSame(first, people.shown); assertEquals(listOf(first), people.connected); assertNull(people.link)
        rule.runOnIdle { people.asked(PairingLink(base, "K7QM2XRD", "Bea")) }
        rule.waitForIdle()
        rule.onNode(hasText("Connect") and hasClickAction()).performScrollTo().performClick()
        rule.waitUntil(5_000) { rule.waitForIdle(); people.link == null && people.connected.size == 2 }
        assertNotNull("the pairing of the first stays", first.credential.pairedFor(base))
        assertEquals(SAMPLE_TOKEN, first.credential.tokenFor("http", "localhost", server.port))
        // The way back stands at the top of the chat.
        rule.onNode(hasContentDescription("Bea. Change person")).performClick()
        rule.onNode(hasText("Person 1") and hasClickAction()).performClick()
        rule.waitForIdle()
        assertSame(first, people.shown)
    }

    @Test fun aLinkIsForgottenOnTheWayToAnotherPerson() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        new.pairing.unpair()
        idle("the pairing has ended") { new.credential.pairedFor(base) == null && !new.pairing.state.busy }
        people.asked(PairingLink(base, "K7QM2XRD", "Bea"))
        assertSame("whose pairing has ended gets the new one", new, people.shown)
        people.show(first)
        assertNull("it was not asked of the first", people.link)
    }

    @Test fun aPairingThatIsCalledOffLeavesNobody() {
        before()
        val people = people(); val first = people.shown
        people.add()
        val half = people.shown
        half.settings.baseUrl = base
        half.pairing.pair("K7QM2XRD")
        people.cancelAdding()
        idle("Nous keeps no device of them") { seen.any { it.url.encodedPath == "/a2ui/devices/unpair" } && !half.home.files.exists() }
        assertEquals(listOf(first), people.connected); assertSame(first, people.shown)
        assertFalse(half.settings.kept)
    }

    @Test fun whatIsSharedWaitsForThePersonItIsFor() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        first.settings.askLock = true; first.lock()
        rule.setContent { CompanionRoot(people, route) { route = it } }
        seen.clear()
        rule.runOnIdle { people.share(Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, "A note")) }
        rule.waitForIdle()
        rule.onNode(hasText("Who is this for?")).assertExists()
        rule.onNode(hasText("Person 1") and hasClickAction()).performClick()
        rule.waitForIdle()
        assertSame(first, people.shown); assertFalse(people.sharing)
        rule.onNode(hasText("Unlock") and hasClickAction()).assertExists()
        assertEquals("not before the lock is open", "Water the beds", first.chat.draft); assertEquals("", new.chat.draft)
        rule.runOnIdle { first.unlock(); shadowOf(Looper.getMainLooper()).idleFor(java.time.Duration.ofSeconds(6)) }   // it waits that long for the chat, on a clock that stands still
        rule.waitUntil(5_000) { rule.waitForIdle(); first.chat.draft == "Water the beds\nA note" }
        assertEquals("", new.chat.draft)
        rule.runOnIdle { people.share(Intent(Intent.ACTION_SEND).putExtra(Intent.EXTRA_TEXT, "Another")) }
        rule.waitForIdle()
        rule.onNode(hasText("Not now") and hasClickAction()).performClick()
        rule.waitForIdle()
        assertFalse(people.sharing); assertSame(first, people.shown)
    }

    @Test fun aShareAfterAWhileComesBehindTheScreenLock() {
        before()
        val people = people(); val first = people.shown
        first.settings.askLock = true
        people.onStart(owner); people.onStop(owner)
        org.robolectric.shadows.ShadowSystemClock.advanceBy(java.time.Duration.ofSeconds(61))
        people.share(Intent(Intent.ACTION_SEND).putExtra(Intent.EXTRA_TEXT, "A note"))   // before the app is told that it is in front again
        assertTrue(first.locked)
        shadowOf(Looper.getMainLooper()).idleFor(java.time.Duration.ofSeconds(6))
        assertEquals("Water the beds", first.chat.draft)
    }

    @Test fun aShareWhileSomebodyIsBeingAddedAsksForWhom() {
        before()
        val people = people(); val first = people.shown
        people.add()
        val half = people.shown
        people.share(Intent(Intent.ACTION_SEND).putExtra(Intent.EXTRA_TEXT, "A note"))
        assertTrue(people.sharing); assertSame("the adding goes on", half, people.shown)
        people.shareNot()
        assertSame(half, people.adding); assertEquals("Water the beds", first.chat.draft)
    }

    @Test fun aCrashIsShownToThePersonItHappenedTo() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        lastCrash(first.home).writeText("of the first"); lastCrash(new.home).writeText("of the second")
        new.pairing.disconnect { }
        idle("their files are gone") { !new.home.files.exists() }
        assertEquals("of the first", lastCrash(first.home).readText())
        assertEquals("where it was", File(ctx.filesDir, "last-crash.txt"), lastCrash(first.home))
    }

    @Test fun theSwitchForTheScreenLockTakesNamesAndWordsOffTheNotifications() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        for (one in listOf(first, new)) {
            Notifications.post(one.home, "s1", "Nous needs an answer", "", 2, null, one.alertName)
            UpdateAlerts.post(one.home, 7, "report", Update(7, "report", "test", "The kiln", "Free from noon", "2026-12-28T10:00:00Z", null), one.alertName)
        }
        val nm = ctx.getSystemService(NotificationManager::class.java)
        fun words() = nm.activeNotifications.map { n -> listOf(n.notification.extras.getCharSequence("android.subText"), n.notification.extras.getCharSequence("android.title")).joinToString("/") }.sorted()
        assertTrue("${words()}", words().any { "Bea" in it && "The kiln" !in it } && words().count { "The kiln" in it } == 2)
        new.askLock(true)
        assertFalse("${words()}", words().any { "Bea" in it }); assertEquals("those of the first stay", 1, words().count { "The kiln" in it })
        assertEquals("the approval still stands", 2, words().count { "Nous needs an answer" in it })
    }

    @Test fun aLinkThatIsNotFollowedLeavesNothingBehind() {
        val people = people(); val here = people.shown
        people.asked(PairingLink(base, "K7QM2XRD", "Bea"))
        here.settings.baseUrl = base   // Connect was pressed, and the code was refused
        people.asked(PairingLink(base, "K7QM2XRE", "Bea"))   // the next try
        people.linkRefused()
        idle("no address is kept") { !here.settings.configured && !here.pairing.state.busy }
        assertEquals(emptyList<AppGraph>(), people.connected)
    }

    @Test fun whoComesNextGetsNoDeviceNameOfAnother() {
        before()
        val people = people(); people.shown.settings.deviceName = "Name for the first only"
        assertFalse("first only" in second(people).settings.deviceName)
    }

    @Test fun whatNousDidNotConfirmIsSaidAlsoWhenNobodyIsLeft() {
        before()
        val people = people(); val first = people.shown
        val new = second(people)
        first.pairing.disconnect { }
        idle("the first is gone") { people.connected == listOf(new) }
        server.close()
        new.pairing.disconnect { }
        idle("nobody is left") { people.connected.isEmpty() && people.shown === first }
        assertEquals(PairingWords.UNPAIRED_UNCONFIRMED, people.parting)
    }

    @Test fun ofTwoGoogleProjectsOnlyTheRunningOneHasAlerts() {
        before()
        FirebaseApp.getApps(ctx).forEach { it.delete() }   // another test of this process can have left one
        val options = mapOf("project_id" to "one", "application_id" to "1:1:android:a", "api_key" to "A" + "b".repeat(38), "sender_id" to "1")
        val people = people(); val first = people.shown
        first.settings.firebaseOptions = options; first.settings.registration = "DONE"
        val new = second(people)
        new.settings.firebaseOptions = options + ("project_id" to "two"); new.settings.registration = "DONE"
        new.push.initialiseIfConfigured()
        try {
            assertTrue(new.push.runs()); assertTrue(first.push.otherRuns())
            assertEquals("whatever came of it before", NoAlerts.OTHER_PROJECT, first.push.noAlerts(rings = true)); assertNull(new.push.noAlerts(rings = true))
            new.settings.firebaseOptions = null   // or the removal asks WorkManager, which this test does not start
            new.pairing.disconnect { }
            idle("the other is gone") { people.connected == listOf(first) }
            assertEquals("until the app starts anew", NoAlerts.NOT_SENT, first.push.noAlerts(rings = true))
        } finally { FirebaseApp.getApps(ctx).forEach { it.delete() } }
    }

    @Test fun withOnePersonNothingIsInTheWay() {
        before()
        val people = people()
        rule.setContent { CompanionRoot(people, route) { route = it } }
        rule.waitForIdle()
        rule.onAllNodes(hasContentDescription("Change person", substring = true)).fetchSemanticsNodes().let { assertEquals(0, it.size) }
        rule.runOnIdle { route = Route.Settings }
        rule.waitForIdle()
        rule.onNode(hasText("Add a person") and hasClickAction()).performScrollTo().performClick()
        rule.waitForIdle()
        rule.onNode(hasSetTextAction() and hasText("Address of Nous")).assertExists()
        rule.onNode(hasText("Back") and hasClickAction()).performClick()
        rule.waitForIdle()
        assertEquals("", people.shown.home.id)
    }

    @Test fun whoIsAloneCanSetAName() {
        before()
        val people = people()
        rule.setContent { CompanionRoot(people, route) { route = it } }
        rule.runOnIdle { route = Route.Settings }
        rule.waitForIdle()
        rule.onNode(hasText("Set your name") and hasClickAction()).performScrollTo().performClick()
        rule.waitForIdle()
        rule.onNode(hasSetTextAction() and hasText("Name")).performTextReplacement("Bea")
        rule.onNode(hasText("Save") and hasClickAction()).performClick()
        rule.waitForIdle()
        assertEquals("Bea", people.shown.settings.personName)
        rule.onNode(hasText("Change your name") and hasClickAction()).assertExists()
    }

    @Test fun behindTheScreenLockNothingIsShownOrSaid() {
        before()
        ctx.applicationContext.getSystemService(KeyguardManager::class.java).let { shadowOf(it).setIsDeviceSecure(true) }
        run { val g = people().shown; g.settings.askLock = true }
        val people = people(); val first = people.shown
        assertTrue("after a start", first.locked); assertFalse(first.seen)
        rule.setContent { CompanionRoot(people, route) { route = it } }
        rule.waitForIdle()
        rule.onNode(hasText("Unlock") and hasClickAction()).assertExists()
        assertEquals(0, rule.onAllNodes(hasText("Water the beds")).fetchSemanticsNodes().size)
        rule.runOnIdle { first.unlock() }
        rule.waitForIdle()
        rule.onNode(hasText("Water the beds")).assertExists()
        val new = rule.runOnIdle { second(people) }
        assertTrue("left for another person", first.locked); assertFalse(new.locked)
        assertNull("no name in an alert", first.alertName); assertEquals("Bea", new.alertName)
    }

    private companion object { val SECOND = "nd1_" + "b".repeat(43) }
}

/** The names in the Android Keystore, which tests do not have. */
class SeenKeys : java.security.KeyStoreSpi() {
    /** Its number is given as Android 8 knows it. */
    @Suppress("DEPRECATION") class Shop : java.security.Provider("AndroidKeyStore", 1.0, "") { init { put("KeyStore.AndroidKeyStore", SeenKeys::class.java.name) } }
    companion object { val names: MutableSet<String> = java.util.concurrent.ConcurrentHashMap.newKeySet() }
    override fun engineDeleteEntry(alias: String) { names -= alias }
    override fun engineContainsAlias(alias: String) = alias in names
    override fun engineAliases(): java.util.Enumeration<String> = java.util.Collections.enumeration(names)
    override fun engineSize() = names.size
    override fun engineLoad(stream: java.io.InputStream?, password: CharArray?) {}
    override fun engineStore(stream: java.io.OutputStream?, password: CharArray?) {}
    override fun engineGetKey(alias: String, password: CharArray?): java.security.Key? = null
    override fun engineGetCertificateChain(alias: String): Array<java.security.cert.Certificate>? = null
    override fun engineGetCertificate(alias: String): java.security.cert.Certificate? = null
    override fun engineGetCreationDate(alias: String): java.util.Date? = null
    override fun engineSetKeyEntry(alias: String, key: java.security.Key?, password: CharArray?, chain: Array<out java.security.cert.Certificate>?) {}
    override fun engineSetKeyEntry(alias: String, key: ByteArray?, chain: Array<out java.security.cert.Certificate>?) {}
    override fun engineSetCertificateEntry(alias: String, cert: java.security.cert.Certificate?) {}
    override fun engineIsKeyEntry(alias: String) = alias in names
    override fun engineIsCertificateEntry(alias: String) = false
    override fun engineGetCertificateAlias(cert: java.security.cert.Certificate?): String? = null
}
