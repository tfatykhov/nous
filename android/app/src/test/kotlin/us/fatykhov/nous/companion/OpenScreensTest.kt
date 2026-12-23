package us.fatykhov.nous.companion

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Pointer
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.Route

/** A screen that is already open follows the store: new data, new parts, typed text, a lost connection. Being drawn again has no effect outside the screen. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class OpenScreensTest {
    @get:Rule val rule = createComposeRule()
    private lateinit var graph: AppGraph
    private var route by mutableStateOf<Route>(Route.Surface("s"))

    private fun receive(envelope: String) = graph.store.apply(null, Json.parseToJsonElement(envelope).jsonObject)

    @Before fun openACard() {
        graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.settings.baseUrl = "https://nous.invalid"
        graph.store.connection = Connection.LIVE
        receive("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{"sum":"old sum","name":""},"components":[
            {"id":"root","component":"Column","children":["sum","note","name","go"]},
            {"id":"sum","component":"Text","text":{"path":"/sum"}},
            {"id":"note","component":"Text","text":"old note"},
            {"id":"name","component":"TextField","label":"Name","value":{"path":"/name"}},
            {"id":"go","component":"Button","child":"goText","action":{"event":{"name":"go"}}},
            {"id":"goText","component":"Text","text":"Go"}]}}""")
        rule.setContent { CompanionApp(graph, route) { } }
        rule.onNodeWithText("old sum").assertExists()
    }

    @Test fun a_card_shows_new_data() {
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"/sum","value":"new sum"}}""") }
        rule.onNodeWithText("new sum").assertExists()
        rule.onNodeWithText("old sum").assertDoesNotExist()
    }

    @Test fun a_card_shows_changed_and_added_parts() {
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"s","components":[{"id":"note","component":"Text","text":"new note"}]}}""") }
        rule.onNodeWithText("new note").assertExists()
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"root","component":"Column","children":["sum","note","name","go","more"]},
                {"id":"more","component":"Text","text":"added later"}]}}""")
        }
        rule.onNodeWithText("added later").assertExists()
    }

    @Test fun the_list_shows_a_new_card() {
        rule.runOnIdle { route = Route.Inbox }
        rule.onNodeWithText("New card").assertDoesNotExist()
        rule.runOnIdle { receive("""{"createSurface":{"surfaceId":"t","catalogId":"c","components":[],"dataModel":{},"metadata":{"extensions":{"com_nous_title":"New card"}}}}""") }
        rule.onNodeWithText("New card").assertExists()
    }

    @Test fun only_a_press_opens_an_address() {
        val app = shadowOf(ApplicationProvider.getApplicationContext<TestApp>())
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"note","component":"Text","text":{"call":"openUrl","args":{"url":"https://example.com/text"}}},
                {"id":"go","component":"Button","child":"goText","action":{"functionCall":{"call":"openUrl","args":{"url":"https://example.com/button"}}}},
                {"id":"sum","component":"Button","child":"sendText","action":{"event":{"name":"send","context":{"link":{"call":"openUrl","args":{"url":"https://example.com/sent"}}}}}},
                {"id":"sendText","component":"Text","text":"Send"}]}}""")
        }
        rule.waitForIdle()
        assertNull(app.nextStartedActivity)
        for ((button, address) in listOf("Go" to "https://example.com/button", "Send" to "https://example.com/sent")) {
            rule.onNodeWithText(button).performClick()
            assertEquals(address, app.nextStartedActivity?.dataString)
            assertNull(app.nextStartedActivity)
        }
    }

    @Test fun text_typed_key_by_key_stays_whole() {
        for (key in listOf("A", "d", "a")) rule.onNodeWithContentDescription("textfield:name").performTextInput(key)
        rule.onNodeWithText("Ada").assertExists()
        assertEquals(JsonPrimitive("Ada"), Pointer.get(graph.store.surfaces["s"]!!.dataModel, "/name"))
    }

    @Test fun a_button_pauses_when_the_connection_is_lost() {
        rule.onNodeWithText("Go").assertIsEnabled()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("Go").assertIsNotEnabled()
    }

    @Test fun settings_show_a_lost_connection() {
        rule.runOnIdle { route = Route.Settings }
        rule.onNodeWithText("live").assertExists()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("error").assertExists()
    }
}
