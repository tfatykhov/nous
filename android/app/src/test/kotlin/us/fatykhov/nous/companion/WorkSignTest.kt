package us.fatykhov.nous.companion

import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.MotionDurationScale
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.unit.dp
import androidx.activity.ComponentActivity
import androidx.lifecycle.Lifecycle
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.Picture
import us.fatykhov.nous.companion.ui.StillSign
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.WorkSign
import us.fatykhov.nous.companion.ui.pictureOf
import kotlin.coroutines.CoroutineContext
import kotlin.coroutines.EmptyCoroutineContext

/** The sign beside "Nous is working": which picture stands there, how long it stays, and when it moves. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xxhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
abstract class SignTest(context: CoroutineContext) {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>(context)
    internal var picture by mutableStateOf(Picture.NOUS)

    internal fun show(first: Picture) {
        picture = first
        rule.mainClock.autoAdvance = false   // with it, a test shows no motion without an end
        rule.setContent { NousThemed(Themes.day) { WorkSign(picture) } }
        frames(3)
    }
    internal fun frames(n: Int) = repeat(n) { rule.mainClock.advanceTimeByFrame() }
    internal fun shot() = rule.onRoot().captureToImage().asAndroidBitmap()
    /** The colour at a place of the drawing, whose plate goes from 18 to 90. */
    private fun ink(x: Float, y: Float) = shot().getPixel(((x - 18) / 72 * 40 * 3).toInt(), ((y - 18) / 72 * 40 * 3).toInt())
    private fun near(a: Int, b: Int) = listOf(0, 8, 16).all { Math.abs((a shr it and 255) - (b shr it and 255)) < 12 }
    internal fun amber(x: Float, y: Float) = near(ink(x, y), 0xfff2b84b.toInt())
    internal fun white(x: Float, y: Float) = near(ink(x, y), 0xffeef2f3.toInt())
    internal fun plate(x: Float, y: Float) = near(ink(x, y), Themes.day.sign.toArgb())
}

class WorkSignTest : SignTest(EmptyCoroutineContext) {
    @Test fun each_kind_has_its_picture() {
        for ((kinds, expected) in listOf(
            listOf("search", "memory") to Picture.SEARCH, listOf("page", "browser", "file") to Picture.READ, listOf("command") to Picture.RUN, listOf("card") to Picture.WRITE,
            listOf("chart") to Picture.CHART, listOf("think", "helper", "send", "service", "other", "a kind of tomorrow", null) to Picture.NOUS,
        )) for (kind in kinds) assertEquals("$kind", expected, pictureOf(kind))
        assertEquals(Picture.WRITE, pictureOf("search", writing = true))
    }

    @Test fun a_picture_stays_600_ms_and_only_the_newest_follows() {
        show(Picture.READ)
        assertTrue(amber(36f, 41f))
        picture = Picture.RUN; rule.mainClock.advanceTimeBy(200)
        picture = Picture.CHART; rule.mainClock.advanceTimeBy(200)
        assertTrue("still the first", amber(36f, 41f))
        rule.mainClock.advanceTimeBy(1_600)   // the bars have grown
        assertTrue("then the newest", amber(69f, 40f) && white(54f, 60f) && plate(36f, 41f))
        picture = Picture.READ; frames(2); picture = Picture.CHART
        rule.mainClock.advanceTimeBy(100)
        assertTrue("one change at once, the other waits", !amber(69f, 40f) || !plate(36f, 41f))
    }

    @Test fun it_moves_while_it_is_seen_and_the_app_is_in_front() {
        show(Picture.READ)
        assertTrue(amber(36f, 41f))
        rule.mainClock.advanceTimeBy(1_200)
        assertTrue("the marker is at the second line", amber(36f, 54f) && plate(36f, 41f))
        rule.activityRule.scenario.moveToState(Lifecycle.State.CREATED)
        rule.mainClock.advanceTimeBy(1_000)
        rule.activityRule.scenario.moveToState(Lifecycle.State.RESUMED)
        frames(3)
        assertTrue("it goes on where it rested", amber(36f, 54f))
        rule.mainClock.advanceTimeBy(1_000)
        assertTrue(amber(36f, 67f))
    }

    @Test fun it_rests_out_of_view() {
        val scroll = ScrollState(0)
        rule.mainClock.autoAdvance = false
        rule.setContent { NousThemed(Themes.day) { Column(Modifier.verticalScroll(scroll)) { WorkSign(Picture.READ); Spacer(Modifier.height(3_000.dp)) } } }
        frames(3)
        rule.mainClock.advanceTimeBy(1_200)
        assertTrue(amber(36f, 54f))
        rule.runOnUiThread { scroll.dispatchRawDelta(5_000f) }; frames(3)
        rule.mainClock.advanceTimeBy(1_000)
        rule.runOnUiThread { scroll.dispatchRawDelta(-5_000f) }; frames(3)
        assertTrue("it goes on where it rested", amber(36f, 54f))
    }

    @Test fun a_screen_reader_does_not_meet_it() {
        show(Picture.SEARCH)
        rule.onAllNodes(SemanticsMatcher("anything") { it.config.any { (key, _) -> key != SemanticsProperties.TestTag } }).assertCountEquals(0)
    }
}

/** On a device that is set to show no animations. */
class StillSignTest : SignTest(object : MotionDurationScale { override val scaleFactor = 0f }) {
    @Test fun every_picture_stands_complete() {
        val places = mapOf<Picture, () -> Boolean>(
            Picture.NOUS to { white(36f, 50f) && amber(65f, 34f) && amber(74f, 34f) && amber(65f, 70f) && plate(78f, 50f) },
            Picture.SEARCH to { amber(62f, 51f) && amber(64f, 63f) && plate(52f, 51f) },
            Picture.READ to { amber(36f, 41f) && white(50f, 54f) },
            Picture.RUN to { white(46f, 54f) && amber(63f, 66f) },
            Picture.WRITE to { white(72f, 41f) && white(72f, 54f) && amber(60f, 67f) },
            Picture.CHART to { white(39f, 60f) && white(54f, 49f) && amber(69f, 36f) },
        )
        show(Picture.NOUS)
        for (one in Picture.entries) {
            picture = one; rule.waitForIdle()   // nothing moves, so nothing else would bring the change
            rule.mainClock.advanceTimeBy(700); frames(3)
            assertTrue("$one", places.getValue(one)())
            val before = shot(); rule.mainClock.advanceTimeBy(500)
            assertTrue("$one stands still", before.sameAs(shot()))
        }
    }

    @Test fun the_sign_of_an_ended_reply_is_the_icon() {
        rule.setContent { NousThemed(Themes.day) { StillSign() } }
        val shot = shot()
        fun at(x: Float, y: Float) = shot.getPixel(((x - 18) / 72 * 72).toInt(), ((y - 18) / 72 * 72).toInt())
        assertEquals(0xfff2b84b.toInt(), at(74f, 40f)); assertEquals(0xffeef2f3.toInt(), at(40f, 50f)); assertFalse(at(84f, 50f) == at(74f, 40f))
    }
}
