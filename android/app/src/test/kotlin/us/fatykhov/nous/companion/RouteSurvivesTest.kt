package us.fatykhov.nous.companion

import android.content.Intent
import android.net.Uri
import androidx.compose.ui.test.junit4.createEmptyComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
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

    @Test fun a_rebuilt_screen_shows_the_card_that_was_open() {
        val tapOnA = Intent(app, MainActivity::class.java).setData(Uri.parse("nouscompanion://s/a"))
        ActivityScenario.launch<MainActivity>(tapOnA).use { scenario ->
            rule.onNodeWithText("Words of a").assertExists()
            rule.onNodeWithText("← Inbox").performClick()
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
            rule.onNodeWithText("Disconnect this phone").assertExists()
        }
    }
}
