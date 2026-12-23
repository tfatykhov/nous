package us.fatykhov.nous.companion

import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.junit4.StateRestorationTester
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route

/** What a person chose or typed is still there when Android builds the screen anew. A question is asked again. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class RebuiltScreenTest {
    @get:Rule val rule = createComposeRule()
    private val screen = StateRestorationTester(rule)

    private fun show(route: Route, components: String = "") {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "https://nous.invalid"
        graph.store.connection = Connection.LIVE
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[$components]}}""").jsonObject)
        screen.setContent { CompanionApp(graph, route) { } }
    }

    @Test fun the_chosen_tab_stays() {
        show(Route.Surface("s"), """{"id":"root","component":"Tabs","tabs":[{"title":"One","child":"one"},{"title":"Two","child":"two"}]},
            {"id":"one","component":"Text","text":"first"},{"id":"two","component":"Text","text":"second"}""")
        rule.onNodeWithText("Two").performClick()
        screen.emulateSavedInstanceStateRestore()
        rule.onNodeWithText("second").assertExists()
    }

    @Test fun a_typed_pairing_code_stays() {
        show(Route.Settings)
        rule.onNodeWithText("Pair this device").performScrollTo().performClick()
        rule.onNode(hasSetTextAction()).performTextInput("K7QM2XRD")
        screen.emulateSavedInstanceStateRestore()
        rule.onNodeWithText("K7QM2XRD").assertExists()
    }

    @Test fun closing_for_good_is_asked_again() {
        show(Route.Surface("s"), """{"id":"root","component":"AppFooter"}""")
        rule.onNodeWithText("Close for good").performClick()
        rule.onNodeWithText("Close this app for good?").assertExists()
        screen.emulateSavedInstanceStateRestore()
        rule.onNodeWithText("Close for good").assertExists()
        rule.onNodeWithText("Close this app for good?").assertDoesNotExist()
    }
}
