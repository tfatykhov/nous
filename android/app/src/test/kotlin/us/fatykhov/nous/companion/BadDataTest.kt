package us.fatykhov.nous.companion

import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Themes

/** A card with unusual values is still drawn. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class BadDataTest {
    @get:Rule val rule = createComposeRule()

    @Test fun a_table_with_a_very_long_word_is_drawn() {
        val graph = AppGraph(ApplicationProvider.getApplicationContext())
        graph.store.apply(null, Json.parseToJsonElement("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[
            {"id":"root","component":"DataTable","columns":[{"key":"k","label":"Key"}],"rows":[{"k":"${"x".repeat(100_000)}"}]}]}}""").jsonObject)
        val host = SurfaceHost(graph, "s")
        rule.setContent { NousThemed(Themes.nousDefault) { CompositionLocalProvider(LocalSurfaceHost provides host) { Render("root", null, 0, emptyList()) } } }
        rule.onNodeWithText("Key").assertExists()
    }
}
