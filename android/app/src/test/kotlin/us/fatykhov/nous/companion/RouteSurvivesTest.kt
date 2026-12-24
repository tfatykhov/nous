package us.fatykhov.nous.companion

import android.content.Intent
import android.net.Uri
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.test.platform.app.InstrumentationRegistry
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.CardMedia
import us.fatykhov.nous.companion.data.Watching

/** Android builds the screen anew after a change of dark mode, text size or language, and after it ended the app in the background: what was open is open again. */
@RunWith(RobolectricTestRunner::class)
@Config(application = NousApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class RouteSurvivesTest {
    @get:Rule val rule = createEmptyComposeRule()
    private val app = ApplicationProvider.getApplicationContext<NousApp>()

    @Before fun twoCards() {
        // The process outlives this test: a later one that puts it in front must not make this app connect.
        ProcessLifecycleOwner.get().lifecycle.removeObserver(app.graph.lifecycle)
        app.graph.settings.baseUrl = "https://nous.invalid"
        for (id in listOf("a", "b")) app.graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"$id","catalogId":"c",
            "metadata":{"extensions":{"com_nous_title":"Title $id"}},"components":[{"id":"root","component":"Text","text":"Words of $id"}]}}""").jsonObject)
        app.graph.store.connection = Connection.LIVE
    }

    private val tapOnA = Intent(app, MainActivity::class.java).setData(Uri.parse("nouscompanion://s/a"))
    private val inTheChat get() = rule.onNodeWithContentDescription("Message to Nous")

    /** The app is open when the notification of the card "a" is tapped. */
    private fun ActivityScenario<MainActivity>.tapNotification() {
        onActivity { InstrumentationRegistry.getInstrumentation().callActivityOnNewIntent(it, tapOnA) }
        rule.onNodeWithText("Words of a").assertExists()
    }

    @Test fun a_rebuilt_app_returns_to_the_chat() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            inTheChat.assertExists()
            scenario.recreate()
            inTheChat.assertExists()
            scenario.tapNotification()   // over the chat, so Back leads there, also when Android builds the screen anew
            scenario.recreate()
            rule.onNodeWithText("Words of a").assertExists()
            rule.onNodeWithText("Back").performClick()
            inTheChat.assertExists()
        }
    }

    @Test fun a_notification_over_the_cards_or_settings_leads_back_to_the_cards() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            for (screen in listOf("Cards", "Settings")) {
                rule.onNode(hasText(screen) and hasClickAction()).performClick()
                scenario.tapNotification()
                rule.onNodeWithText("Back").performClick()
                rule.onNodeWithText("Title b").assertExists()
            }
        }
    }

    @Test fun a_video_of_another_site_ends_with_its_screen_and_with_what_a_new_intent_brings() {
        val video = Watching(CardMedia.video("https://vimeo.com/1234567", "https://nous.invalid") as CardMedia.Page, "Tides in a minute")
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            scenario.onActivity { app.graph.watching = video }
            rule.onNodeWithText("Tides in a minute").assertExists()
            scenario.recreate()
            rule.onNodeWithText("Tides in a minute").assertDoesNotExist()
            scenario.onActivity { app.graph.watching = video }
            scenario.onActivity { InstrumentationRegistry.getInstrumentation().callActivityOnNewIntent(it, Intent(app, MainActivity::class.java)) }
            rule.onNodeWithText("Tides in a minute").assertExists()   // only brought back to the front
            scenario.tapNotification()
            rule.onNodeWithText("Tides in a minute").assertDoesNotExist()
            scenario.onActivity { app.graph.watching = video }
        }
        // "Share" in another app can start a second screen.
        ActivityScenario.launch(MainActivity::class.java).use { inTheChat.assertExists(); rule.onNodeWithText("Tides in a minute").assertDoesNotExist() }
    }

    @Test fun a_rebuilt_screen_shows_the_card_that_was_open() {
        ActivityScenario.launch<MainActivity>(tapOnA).use { scenario ->
            rule.onNodeWithText("Words of a").assertExists()
            rule.onNodeWithText("Back").performClick()
            rule.onNodeWithText("Title b").performClick()
            rule.onNodeWithText("Words of b").assertExists()
            scenario.recreate()
            rule.onNodeWithText("Words of b").assertExists()
            rule.onNodeWithText("Words of a").assertDoesNotExist()
        }
    }

    @Test fun a_rebuilt_screen_stays_in_settings() {
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            rule.onNodeWithText("Settings").performClick()
            scenario.recreate()
            rule.onNodeWithText("Remove this device").assertExists()
        }
    }
}
