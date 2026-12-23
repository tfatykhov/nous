package us.fatykhov.nous.companion

import android.content.Context
import androidx.activity.ComponentActivity
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performTextInput
import androidx.lifecycle.Lifecycle
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.After
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route
import java.util.TimeZone

/** The app's times do not name their zone, so after a flight every one of them must be the new zone's. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp")
class ZoneTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val home = TimeZone.getDefault()

    @After fun back() = TimeZone.setDefault(home)

    private fun fly(zone: String) = TimeZone.setDefault(TimeZone.getTimeZone(zone))
    private fun shown(words: String) = rule.onNodeWithText(words, substring = true, useUnmergedTree = true).assertExists()

    /** An app with a deadline, as the server writes one. */
    private fun show(at: Route) {
        val graph = AppGraph(ApplicationProvider.getApplicationContext<Context>())
        graph.settings.baseUrl = "http://127.0.0.1:9"
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement(
            """{"createSurface":{"surfaceId":"nous:refine:micro_app:1","catalogId":"c","dataModel":{"deadline":"2026-12-23T18:00:00+00:00","meta":{"composedAt":"2026-12-22T14:02:00Z"}},"components":[
            {"id":"root","component":"Column","children":["h","answer","until"]},{"id":"h","component":"AppHeader","title":"Lisbon trip budget","composedAt":{"path":"/meta/composedAt"}},
            {"id":"answer","component":"TextField","label":"Answer","value":{"path":"/answer"}},
            {"id":"until","component":"Text","text":{"call":"formatDate","args":{"value":{"path":"/deadline"},"format":"'You can answer until 'MMM d HH:mm'.'"}}}],
            "metadata":{"extensions":{"com_nous_nonce":"n","com_nous_priority":0,"com_nous_title":"Lisbon trip budget"}}}}""").jsonObject)
        rule.setContent { CompanionApp(graph, at) {} }
    }

    private fun flyWithTheAppInThePocket(zone: String) {
        rule.activityRule.scenario.moveToState(Lifecycle.State.CREATED)
        fly(zone)
        rule.activityRule.scenario.moveToState(Lifecycle.State.RESUMED)
    }

    @Test fun a_row_of_the_list() {
        show(Route.Inbox)
        shown("Updated Dec 22 14:02")
        flyWithTheAppInThePocket("America/New_York")
        shown("Updated Dec 22 09:02")
    }

    @Test fun the_bar_of_an_open_app() {
        show(APP)
        shown("Updated Dec 22 14:02")
        flyWithTheAppInThePocket("America/New_York")
        shown("Updated Dec 22 09:02")
    }

    /** West of the old zone the old time would leave more hours than there are. */
    @Test fun the_deadline_in_an_open_card_and_what_was_typed_stays() {
        show(APP)
        rule.onNode(hasSetTextAction()).performTextInput("Tram tickets")
        shown("You can answer until Dec 23 18:00.")
        flyWithTheAppInThePocket("America/New_York")
        shown("You can answer until Dec 23 13:00.")
        fly("Asia/Kolkata")   // while the card is on the screen
        rule.mainClock.advanceTimeBy(31_000)
        shown("You can answer until Dec 23 23:30.")
        shown("Tram tickets")
    }

    private companion object { val APP = Route.Surface("nous:refine:micro_app:1") }
}
