package us.fatykhov.nous.companion

import android.webkit.WebSettings
import androidx.test.platform.app.InstrumentationRegistry
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Test
import us.fatykhov.nous.companion.core.Pages
import us.fatykhov.nous.companion.ui.PageCheck

/** Needs a device or an emulator: `./gradlew :app:connectedDebugAndroidTest`. Run it on a web view before 156 and on one from 156 on. */
class PageCheckTest {
    @Test fun the_check_tells_by_itself_whether_this_web_view_keeps_the_rules() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val (agent, holds) = runBlocking(Dispatchers.Main) { WebSettings.getDefaultUserAgent(context) to PageCheck.measure(context) }   // the check asks for no version
        assertEquals(agent, Pages.supports(agent), holds)
    }
}
