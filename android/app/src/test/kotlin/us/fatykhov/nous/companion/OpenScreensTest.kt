package us.fatykhov.nous.companion

import android.app.Notification
import android.app.NotificationManager
import android.os.SystemClock
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.platform.ViewRootForTest
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.click
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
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
import us.fatykhov.nous.companion.push.PushManager
import us.fatykhov.nous.companion.push.TokenState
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

    @Test fun a_numbered_list_starts_at_its_first_number() {
        rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"s","components":[{"id":"note","component":"Text","text":"3. third\n4. fourth"}]}}""") }
        for (number in listOf("3. ", "4. ")) rule.onNodeWithText(number).assertExists()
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

    @Test fun a_part_follows_every_value_it_shows() {
        fun note(text: String) = rule.runOnIdle { receive("""{"updateComponents":{"surfaceId":"s","components":[{"id":"note","component":"Text","text":$text}]}}""") }
        fun set(path: String, value: String) = rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"$path","value":"$value"}}""") }
        note("""{"path":"/sum"}""")
        rule.onAllNodesWithText("old sum").assertCountEquals(2)
        note("""{"call":"formatString","args":{"value":"${'$'}{/sum} for ${'$'}{/name}"}}""")
        set("/name", "Ada")
        rule.onNodeWithText("old sum for Ada").assertExists()
        set("/sum", "new sum")
        rule.onNodeWithText("new sum for Ada").assertExists()
    }

    private fun parsed(json: String) = Json.parseToJsonElement(json).jsonObject

    /** Counts how often a key that is not there is asked for: "variant" only by a Text that is drawn up, "tone" only by a LineChart that is drawn up or painted. */
    private class Counted(private val props: JsonObject, private val asked: String = "variant") : Map<String, JsonElement> by props {
        var draws = 0
        override fun get(key: String): JsonElement? { if (key == asked) draws++; return props[key] }
        override fun equals(other: Any?) = props == other
        override fun hashCode() = props.hashCode()
    }

    /** Changes parts of the card. [counting] goes in as the object it is, or it could not count. */
    private fun show(counting: JsonObject, vararg others: String) {
        val parts = JsonArray(listOf(counting) + others.map(::parsed))
        graph.store.apply(null, JsonObject(mapOf("updateComponents" to JsonObject(mapOf("surfaceId" to JsonPrimitive("s"), "components" to parts)))))
    }

    @Test fun only_the_parts_whose_value_changed_are_drawn_again() {
        val row = Counted(parsed("""{"id":"row","component":"Text","text":{"path":"name"}}"""))
        rule.runOnIdle {
            receive("""{"updateDataModel":{"surfaceId":"s","path":"/rows","value":[{"name":"one"},{"name":"two"},{"name":"three"}]}}""")
            show(JsonObject(row), """{"id":"note","component":"Column","children":{"componentId":"row","path":"/rows"}}""")
        }
        rule.onNodeWithText("three").assertExists()
        assertEquals(3, row.draws)
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"/rows/1/name","value":"second"}}""") }
        rule.onNodeWithText("second").assertExists()
        assertEquals("one of three rows changed", 4, row.draws)
        rule.onNodeWithTag("textfield:name").performTextInput("Ada")
        rule.runOnIdle { receive("""{"createSurface":{"surfaceId":"t","catalogId":"c","components":[],"dataModel":{}}}""") }
        rule.onNodeWithText("Ada").assertExists()
        assertEquals("typing and another card change no row", 4, row.draws)
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"/rows/3","value":{"name":"four"}}}""") }
        rule.onNodeWithText("four").assertExists()
    }

    @Test fun a_change_elsewhere_does_not_draw_a_section_again() {
        val inside = Counted(parsed("""{"id":"inside","component":"Text","text":{"path":"/sum"}}"""))
        rule.runOnIdle { show(JsonObject(inside), """{"id":"note","component":"Section","child":"inside"}""") }
        rule.onAllNodesWithText("old sum").assertCountEquals(2)
        rule.onNodeWithTag("textfield:name").performTextInput("Ada")
        rule.onNodeWithText("Ada").assertExists()
        assertEquals(1, inside.draws)
    }

    /** Both sections show the same chart: it is painted once when only the changed section is, twice when both are, never when nothing is painted at all. */
    @Test fun only_the_section_whose_value_changed_is_painted_again() {
        val line = Counted(parsed("""{"key":"v"}"""), "tone")
        val chart = parsed("""{"id":"chart","component":"LineChart","path":"/points"}""") + ("series" to JsonArray(listOf(JsonObject(line))))
        fun painted(): Int { val before = line.draws; rule.onRoot().captureToImage(); return line.draws - before }   // Robolectric paints only for a picture
        rule.runOnIdle {
            receive("""{"updateDataModel":{"surfaceId":"s","path":"/points","value":{"kind":"series","points":[{"v":1},{"v":2}]}}}""")
            show(JsonObject(chart),
                """{"id":"root","component":"Column","children":["one","two"]}""",
                """{"id":"one","component":"Section","child":"parts"}""",
                """{"id":"parts","component":"Column","children":["sum","size","chart"]}""",
                """{"id":"size","component":"Slider","value":{"path":"/size"}}""",
                """{"id":"two","component":"Section","child":"chart"}""")
        }
        painted()
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"/sum","value":"new sum"}}""") }
        assertEquals("a value changed in one of two sections", 1, painted())
        rule.onNodeWithTag("slider:size").performClick()
        assertEquals("a slider moved in one of two sections", 1, painted())
    }

    @Test fun a_card_opened_over_another_one_shows_its_own_values() {
        rule.runOnIdle {
            receive("""{"createSurface":{"surfaceId":"t","catalogId":"c","dataModel":{"sum":"other sum"},"components":[
                {"id":"root","component":"Column","children":["sum","note"]},
                {"id":"sum","component":"Text","text":{"path":"/sum"}},
                {"id":"note","component":"Text","text":"other note"}]}}""")
            route = Route.Surface("t")
        }
        rule.onNodeWithText("other sum").assertExists()
        rule.onNodeWithText("other note").assertExists()
        rule.onNodeWithText("old sum").assertDoesNotExist()
    }

    @Test fun an_open_dialog_shows_new_data() {
        rule.runOnIdle {
            receive("""{"updateDataModel":{"surfaceId":"s","path":"/detail","value":"old detail"}}""")
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"note","component":"Modal","trigger":"more","content":"detail"},
                {"id":"more","component":"Text","text":"More"},
                {"id":"detail","component":"Text","text":{"path":"/detail"}}]}}""")
        }
        rule.onNodeWithText("More").performClick()
        rule.onNodeWithText("old detail").assertExists()
        rule.runOnIdle { receive("""{"updateDataModel":{"surfaceId":"s","path":"/detail","value":"new detail"}}""") }
        rule.onNodeWithText("new detail").assertExists()
        rule.onNodeWithText("old detail").assertDoesNotExist()
    }

    @Test fun the_list_shows_a_new_card() {
        rule.runOnIdle { route = Route.Inbox }
        rule.onNodeWithText("New card").assertDoesNotExist()
        rule.runOnIdle { receive("""{"createSurface":{"surfaceId":"t","catalogId":"c","components":[],"dataModel":{},"metadata":{"extensions":{"com_nous_title":"New card"}}}}""") }
        rule.onNodeWithText("New card").assertExists()
    }

    @Test fun a_link_in_a_button_leaves_the_tap_to_the_button() {
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"go","component":"Button","child":"goText","action":{"functionCall":{"call":"openUrl","args":{"url":"https://example.com/button"}}}},
                {"id":"goText","component":"Text","text":"[Go on](https://example.com/label)"}]}}""")
        }
        rule.waitForIdle(); SystemClock.sleep(600)   // a button rests for a moment after it has come
        rule.onNodeWithText("Go on").performClick()
        assertEquals("https://example.com/button", shadowOf(ApplicationProvider.getApplicationContext<TestApp>()).nextStartedActivity?.dataString)
    }

    @Test fun a_link_takes_only_the_taps_on_itself() {
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"note","component":"Modal","trigger":"more","content":"inside"},
                {"id":"more","component":"Text","text":"Details: https://example.com/a"},
                {"id":"inside","component":"Text","text":"Inside"}]}}""")
        }
        val trigger = rule.onNodeWithTag("modal-trigger:note")
        trigger.performTouchInput { click(centerRight - Offset(5f, 0f)) }
        assertEquals("https://example.com/a", shadowOf(ApplicationProvider.getApplicationContext<TestApp>()).nextStartedActivity?.dataString)
        rule.onNodeWithText("Inside").assertDoesNotExist()
        trigger.performTouchInput { click(centerLeft + Offset(5f, 0f)) }
        rule.onNodeWithText("Inside").assertExists()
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
        rule.waitForIdle(); SystemClock.sleep(600)   // a button rests for a moment after it has come
        assertNull(app.nextStartedActivity)
        for ((button, address) in listOf("Go" to "https://example.com/button", "Send" to "https://example.com/sent")) {
            rule.onNodeWithText(button).performClick()
            assertEquals(address, app.nextStartedActivity?.dataString)
            assertNull(app.nextStartedActivity)
        }
    }

    /** What uiautomator is told about the part with this tag. */
    private fun resourceId(tag: String): String? {
        val node = rule.onNodeWithTag(tag).fetchSemanticsNode()
        return (node.root as ViewRootForTest).view.accessibilityNodeProvider.createAccessibilityNodeInfo(node.id)?.viewIdResourceName
    }

    @Test fun a_test_tag_is_the_resource_id_also_in_a_dialog() {
        rule.runOnIdle {
            receive("""{"updateComponents":{"surfaceId":"s","components":[
                {"id":"note","component":"Modal","trigger":"more","content":"inside"},
                {"id":"more","component":"Text","text":"More"},
                {"id":"inside","component":"TextField","label":"Inside","value":{"path":"/name"}}]}}""")
        }
        assertEquals("textfield:name", resourceId("textfield:name"))
        rule.onNodeWithTag("modal-trigger:note").performClick()
        assertEquals("textfield:inside", resourceId("textfield:inside"))
    }

    @Test fun text_typed_key_by_key_stays_whole() {
        for (key in listOf("A", "d", "a")) rule.onNodeWithTag("textfield:name").performTextInput(key)
        rule.onNodeWithText("Ada").assertExists()
        assertEquals(JsonPrimitive("Ada"), Pointer.get(graph.store.surfaces["s"]!!.dataModel, "/name"))
    }

    /** An app that is only a footer. All apps give their footer the same id. */
    private fun receiveApp(id: String) = receive("""{"createSurface":{"surfaceId":"$id","catalogId":"c","components":[
        {"id":"root","component":"Column","children":["footer"]},{"id":"footer","component":"AppFooter"}]}}""")

    @Test fun a_question_stays_with_the_card_it_was_asked_on() {
        rule.runOnIdle { receiveApp("a"); receiveApp("b"); route = Route.Surface("a") }
        rule.onNodeWithText("Close for good").performClick()
        rule.onNodeWithText("Close this app for good?").assertExists()
        rule.runOnIdle { route = Route.Surface("b") }
        rule.onNodeWithText("Close for good").assertExists()
        rule.onNodeWithText("Close this app for good?").assertDoesNotExist()
    }

    @Test fun a_button_pauses_when_the_connection_is_lost() {
        rule.onNodeWithText("Go").assertIsEnabled()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("Go").assertIsNotEnabled()
    }

    @Test fun a_card_that_is_not_here_is_gone_only_with_a_connection_and_keeps_its_notification() {
        val app = ApplicationProvider.getApplicationContext<TestApp>()
        val nm = app.getSystemService(NotificationManager::class.java)
        nm.notify("nope", PushManager.NOTIF_ID, Notification.Builder(app, PushManager.CHANNEL_APPROVALS).setContentTitle("t").build())
        rule.runOnIdle { route = Route.Surface("nope"); graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("Can't reach Nous").assertExists()
        rule.onNodeWithText("This card is no longer live").assertDoesNotExist()
        assertEquals(1, shadowOf(nm).size())
        rule.runOnIdle { graph.store.connection = Connection.LIVE }
        rule.onNodeWithText("This card is no longer live").assertExists()
        assertEquals(1, shadowOf(nm).size())
    }

    @Test fun a_footer_pauses_when_the_connection_is_lost() {
        rule.runOnIdle { receiveApp("a"); route = Route.Surface("a") }
        for (label in listOf("Close for good", "Refresh")) rule.onNodeWithText(label).assertIsEnabled()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        for (label in listOf("Close for good", "Refresh")) rule.onNodeWithText(label).assertIsNotEnabled()
    }

    @Test fun close_all_pauses_while_the_app_connects() {
        rule.runOnIdle { receiveApp("x:y:micro_app:1"); receiveApp("x:y:micro_app:2"); route = Route.Inbox }
        rule.onNodeWithText("Close all").assertIsEnabled()
        rule.runOnIdle { graph.store.connection = Connection.CONNECTING }
        rule.onNodeWithText("Close all").assertIsNotEnabled()
    }

    @Test fun settings_show_a_new_push_error() {
        rule.runOnIdle { route = Route.Settings }
        rule.onNodeWithText("Connection details").performScrollTo().performClick()
        try {
            rule.runOnIdle { TokenState.lastError = "boom" }
            rule.onNodeWithText("boom").assertExists()
        } finally { TokenState.lastError = null }
    }

    @Test fun settings_show_a_lost_connection() {
        rule.runOnIdle { route = Route.Settings }
        rule.onNodeWithText("Live").assertExists()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("Not connected").assertExists()
    }
}
