package us.fatykhov.nous.companion

import android.content.Context
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithText
import androidx.test.core.app.ApplicationProvider
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.data.AppGraph

/** The chat inside the app. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class ChatWiringTest {
    @get:Rule val rule = createComposeRule()
    private val ctx: Context = ApplicationProvider.getApplicationContext()

    @Test fun what_shows_the_chat_is_drawn_again_and_what_shows_the_cards_is_not() {
        val g = AppGraph(ctx, FakeBox())
        var cardsDrawn = 0
        rule.setContent { Draft(g); Cards(g) { cardsDrawn++ } }
        rule.runOnIdle { cardsDrawn = 0; g.chat.draft = "Yes" }
        rule.onNodeWithText("Draft: Yes").assertExists()
        assertEquals(0, cardsDrawn)
    }
}

@Composable private fun Draft(g: AppGraph) = Text("Draft: ${g.chat.draft}")
@Composable private fun Cards(g: AppGraph, drawn: () -> Unit) { g.store.surfaces.size; drawn() }
