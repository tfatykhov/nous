package us.fatykhov.nous.companion

import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.sp
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.ui.NousType

/** What every screen shares: the letters, the colours, the bars, the buttons and the window. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34])
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LookBaseTest {
    @get:Rule val rule = createComposeRule()

    /** The font's own default is weight 600 at full width, so a weight or a width that is not asked for shows here. */
    @Test fun letters_come_from_the_bundled_font_in_every_weight_and_figures_are_narrow() {
        lateinit var width: (String, TextStyle) -> Int
        rule.setContent { val m = rememberTextMeasurer(); width = { text, style -> m.measure(AnnotatedString(text), style.copy(fontSize = 60.sp, letterSpacing = 0.sp), softWrap = false).size.width } }
        rule.waitForIdle()
        val text = "Household money, 1,840 kWh"
        val byWeight = listOf(NousType.body, NousType.label, NousType.section, NousType.headline).map { width(text, it) }
        assertEquals("400, 550, 650 and 700, each wider than the one before", byWeight.distinct().sorted(), byWeight)
        assertNotEquals("the phone's own letters", width(text, NousType.body.copy(fontFamily = FontFamily.SansSerif)), byWeight.first())
        assertTrue("a figure is narrower than a title", width("1,840 kWh", NousType.figure) < width("1,840 kWh", NousType.headline) * 0.95)
        assertEquals("figures stand under each other", width("111", NousType.body), width("888", NousType.body))
    }
}
