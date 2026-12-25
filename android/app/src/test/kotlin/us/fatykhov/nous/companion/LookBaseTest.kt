package us.fatykhov.nous.companion

import android.app.UiModeManager
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.net.Uri
import android.util.TypedValue
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.width
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.graphics.luminance
import androidx.compose.ui.graphics.toArgb
import androidx.compose.ui.input.InputMode
import androidx.compose.ui.input.InputModeManager
import androidx.compose.ui.input.key.Key
import androidx.compose.ui.platform.LocalInputModeManager
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.semantics.getOrNull
import androidx.compose.ui.test.DarkMode
import androidx.compose.ui.test.DeviceConfigurationOverride
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.FontScale
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.WindowInsets
import androidx.compose.ui.test.assertHeightIsAtLeast
import androidx.compose.ui.test.assertHeightIsEqualTo
import androidx.compose.ui.test.assertIsFocused
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.assertIsSelected
import androidx.compose.ui.test.assertTextContains
import androidx.compose.ui.test.captureToImage
import androidx.compose.ui.test.getUnclippedBoundsInRoot
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.onRoot
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performKeyInput
import androidx.compose.ui.test.performScrollTo
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.test.pressKey
import androidx.compose.ui.test.requestFocus
import androidx.compose.ui.test.swipeUp
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.TextLayoutResult
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.unit.width
import androidx.core.graphics.Insets
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.ProcessLifecycleOwner
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowDialog
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.Appearance
import us.fatykhov.nous.companion.ui.AskFirst
import us.fatykhov.nous.companion.ui.BarButton
import us.fatykhov.nous.companion.ui.BottomBar
import us.fatykhov.nous.companion.ui.CompanionApp
import us.fatykhov.nous.companion.ui.InboxScreen
import us.fatykhov.nous.companion.ui.LabelledField
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousCard
import us.fatykhov.nous.companion.ui.NousTheme
import us.fatykhov.nous.companion.ui.NousThemed
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Page
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.Route
import us.fatykhov.nous.companion.ui.SurfaceHost
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.TopBar
import us.fatykhov.nous.companion.ui.ValueRow
import us.fatykhov.nous.companion.ui.catalog.wordsOn
import java.io.File
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit

/** What every screen shares: the letters, the colours, the bars, the buttons and the window. */
@RunWith(RobolectricTestRunner::class)
@Config(application = TestApp::class, sdk = [34], qualifiers = "w390dp-h844dp-xhdpi")
@GraphicsMode(GraphicsMode.Mode.NATIVE)
class LookBaseTest {
    @get:Rule val rule = createComposeRule()

    private var scale by mutableFloatStateOf(1f)
    private var width by mutableStateOf(390.dp)

    private fun show(content: @Composable () -> Unit) = rule.setContent {
        DeviceConfigurationOverride(DeviceConfigurationOverride.FontScale(scale)) { NousThemed(Themes.day) { Box(Modifier.width(width)) { content() } } }
    }

    private fun resize(scale: Float, width: Dp = 390.dp) = rule.runOnIdle { this.scale = scale; this.width = width }

    private fun bounds(text: String) = rule.onNodeWithText(text, useUnmergedTree = true).getUnclippedBoundsInRoot()

    private fun AppGraph.receive(envelope: String) = store.apply(null, Json.parseToJsonElement(envelope).jsonObject)

    private fun graph(vararg envelopes: String) = AppGraph(ApplicationProvider.getApplicationContext()).apply {
        settings.baseUrl = "https://nous.invalid"
        store.connection = Connection.LIVE
        for (e in envelopes) receive(e)
    }

    /** The card "s" as it stands on its screen. */
    @Composable private fun Shown(graph: AppGraph) =
        Page { NousCard { CompositionLocalProvider(LocalSurfaceHost provides SurfaceHost(graph, "s")) { Render("root", null, 0, emptyList()) } } }

    /** Every text has its room: none is cut off or covered, and no line ends inside a word. What moves sideways may lie outside. */
    private fun assertAllTextIsWhole(at: String) {
        val texts = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes()
        assertTrue("$at: nothing is shown", texts.isNotEmpty())
        for (node in texts) {
            val shown = mutableListOf<TextLayoutResult>().also { node.config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
            val text = shown.layoutInput.text.text
            assertFalse("$at: cut off below: $text", shown.didOverflowHeight)
            for (line in 0 until shown.lineCount) assertTrue("$at: cut off at the side: $text", shown.getLineRight(line) - shown.getLineLeft(line) <= node.size.width + 1f)
            if (generateSequence(node) { it.parent }.none { SemanticsProperties.HorizontalScrollAxisRange in it.config }) assertEquals("$at: covered: $text", node.size.width.toFloat(), node.boundsInRoot.width, 1f)
            assertEquals("$at: covered: $text", node.size.height.toFloat(), node.boundsInRoot.height, 1f)
            for (line in 0 until shown.lineCount - 1) {
                val end = shown.getLineEnd(line)
                assertFalse("$at: broken inside a word: $text", text[end - 1].isLetterOrDigit() && text[end].isLetterOrDigit())
            }
        }
    }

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

    // ---------------------------------------------------------------- colours

    private fun contrast(a: Color, b: Color): Float { val (dark, light) = listOf(a.luminance(), b.luminance()).sorted(); return (light + 0.05f) / (dark + 0.05f) }

    /** WCAG 2.1 AA, computed from the tokens: 4.5 to 1 for text, 3 to 1 for the edge of a field and for the bars and lines of a chart. */
    @Test fun text_and_field_edges_meet_contrast_light_and_dark() {
        for ((name, t) in listOf("day" to Themes.day, "night" to Themes.night)) with(t) {
            fun need(least: Float, inks: Map<String, Color>, grounds: Map<String, Color>) {
                for ((ink, a) in inks) for ((ground, b) in grounds) assertTrue("$name: $ink on $ground is ${contrast(a, b)} to 1, needs $least", contrast(a, b) >= least)
            }
            val sheets = mapOf("a card" to surface, "the page" to bg, "a tile" to surfaceHover)
            need(4.5f, mapOf("text" to text, "muted" to muted, "link" to link, "ok" to ok, "warn" to warn, "crit" to crit, "wait" to wait, "info" to info), sheets)
            need(4.5f, mapOf("text" to text, "muted" to muted, "unread" to accent, "a warning" to crit), mapOf("my own message, the chosen row" to mine))
            for ((word, ink, tint) in listOf(Triple("ok", ok, okTint), Triple("warn", warn, warnTint), Triple("crit", crit, critTint), Triple("wait", wait, waitTint), Triple("info", info, infoTint)))
                need(4.5f, mapOf(word to ink), mapOf("its pill" to tint))
            need(3f, mapOf("the outline of the chosen tab" to accent), mapOf("it" to mine, "its track" to surfaceHover, "a card" to surface, "the page" to bg))
            need(4.5f, mapOf("the label" to onAccent), mapOf("the main button" to accent, "the pressed main button" to accentDim))
            need(4.5f, mapOf("the title" to barInk, "the time" to barSoft), mapOf("the navy bar" to bar))
            need(4.5f, mapOf("the state" to bar), mapOf("its pill on the navy bar" to barSoft))
            need(3f, mapOf("a field's edge" to field, "the edge in use" to accent, "the edge of an error" to crit), sheets - "a tile")
            need(3f, mapOf("series 1" to series1, "series 2" to series2, "series 3" to series3, "series 4" to series4), sheets - "the page")
        }
    }

    /** The server still names a theme with every app. The web draws them, the app has one look. */
    @Test fun old_theme_ids_draw_the_current_look() {
        fun app(id: String, theme: String) = """{"createSurface":{"surfaceId":"nous:agent:micro_app:$id","catalogId":"c","metadata":{"extensions":{"com_nous_title":"Energy use"$theme}},"components":[
            {"id":"root","component":"Column","children":["a","b"]},{"id":"a","component":"Text","text":"214 kWh"},{"id":"b","component":"Button","child":"a","action":{"event":{"name":"go"}}}]}}"""
        val old = listOf("nous-default", "nous-dark", "alpine-dusk", "harbor", "paper", "signal", "report", "no-such-theme")
        val graph = graph(app("none", ""), *old.map { app(it, ""","com_nous_theme":"$it"""") }.toTypedArray())
        var open by mutableStateOf("none")
        rule.setContent { CompanionApp(graph, Route.Surface("nous:agent:micro_app:$open")) { } }
        fun picture() = rule.onRoot().captureToImage().asAndroidBitmap().let { b -> IntArray(b.width * b.height).also { b.getPixels(it, 0, b.width, 0, 0, b.width, b.height) } }
        rule.onNodeWithText("Energy use").assertExists()
        val current = picture()
        for (id in old) { rule.runOnIdle { open = id }; assertArrayEquals(id, current, picture()) }
    }

    @Test fun a_dark_phone_gets_the_dark_look() {
        val graph = graph()
        var dark by mutableStateOf(true)
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.DarkMode(dark)) { CompanionApp(graph, Route.Settings) { } } }
        fun check(t: NousTheme) {
            val shot = rule.onRoot().captureToImage().asAndroidBitmap()
            assertEquals("the bar", t.bar.toArgb(), shot.getPixel(4, 4))
            assertEquals("the page", t.bg.toArgb(), shot.getPixel(4, (56 + 6) * 2))   // under the bar on top: further down a card's shadow reaches the edge
            assertEquals("the bar below", t.bg.toArgb(), shot.getPixel(4, shot.height - 4))
        }
        check(Themes.night)
        rule.runOnIdle { dark = false }
        check(Themes.day)
    }

    @Test fun the_choice_in_settings_goes_before_the_device_and_is_kept() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        var graph by mutableStateOf(graph())
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.DarkMode(true)) { CompanionApp(graph, Route.Settings) { } } }
        fun page() = rule.onRoot().captureToImage().asAndroidBitmap().let { it.getPixel(4, it.height - 4) }
        fun choice(label: String) = rule.onNode(hasText(label) and SemanticsMatcher.expectValue(SemanticsProperties.Role, Role.RadioButton)).performScrollTo()
        choice("Same as device").assertIsSelected()
        for ((label, t, mode) in listOf(
            Triple("Light", Themes.day, UiModeManager.MODE_NIGHT_NO), Triple("Same as device", Themes.night, UiModeManager.MODE_NIGHT_AUTO),
            Triple("Dark", Themes.night, UiModeManager.MODE_NIGHT_YES), Triple("Light", Themes.day, UiModeManager.MODE_NIGHT_NO),
        )) {
            choice(label).performClick().assertIsSelected()
            assertEquals(label, t.bg.toArgb(), page())
            assertEquals("Android is told: $label", mode, shadowOf(context.getSystemService(UiModeManager::class.java)).applicationNightMode)
        }
        rule.runOnIdle { graph = AppGraph(context) }; assertEquals("the app started again", Themes.day.bg.toArgb(), page())
        rule.runOnIdle { graph.settings.clear(); graph = AppGraph(context) }   // the pairing removed
        assertEquals("", graph.settings.baseUrl)
        assertEquals("still light", Themes.day.bg.toArgb(), page())
    }

    /** For the start screen Android takes the ground only from a colour with a name. One written into the theme itself becomes white, also in the dark. */
    @Test fun the_start_screen_has_the_ground_of_the_app() {
        val context = ApplicationProvider.getApplicationContext<Context>()
        for ((night, t) in listOf(Configuration.UI_MODE_NIGHT_NO to Themes.day, Configuration.UI_MODE_NIGHT_YES to Themes.night)) {
            val there = context.createConfigurationContext(Configuration(context.resources.configuration).apply { uiMode = Configuration.UI_MODE_TYPE_NORMAL or night })
            val look = android.view.ContextThemeWrapper(there, R.style.Theme_NousCompanion).obtainStyledAttributes(intArrayOf(android.R.attr.windowBackground))
            assertEquals(t.bg.toArgb(), there.getColor(look.getResourceId(0, 0))); look.recycle()
        }
    }

    /** What Android draws follows the choice at once. Its own switch to the app's look does not happen here, as before Android 12. */
    @Config(application = NousApp::class)
    @Test fun the_bar_of_the_device_follows_the_choice() {
        val app = ApplicationProvider.getApplicationContext<NousApp>()
        ProcessLifecycleOwner.get().lifecycle.removeObserver(app.graph.lifecycle)
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            fun icons(): Pair<Boolean, Boolean> { lateinit var found: Pair<Boolean, Boolean>
                scenario.onActivity { a -> found = WindowCompat.getInsetsController(a.window, a.window.decorView).let { it.isAppearanceLightStatusBars to it.isAppearanceLightNavigationBars } }
                return found }
            for ((look, darkBelow) in listOf(Appearance.DEVICE to true, Appearance.DARK to false, Appearance.LIGHT to true)) {
                scenario.onActivity { app.graph.settings.appearance = look }; rule.waitForIdle()
                assertEquals("$look", false to darkBelow, icons())
            }
        }
    }

    // ----------------------------------------------------------------- window

    /** The switch does not build the screen anew: what is open and typed stays. What Android itself draws has to be told. */
    @Config(application = NousApp::class)
    @Test fun a_dark_switch_keeps_the_open_card() {
        val app = ApplicationProvider.getApplicationContext<NousApp>()
        ProcessLifecycleOwner.get().lifecycle.removeObserver(app.graph.lifecycle)   // a later test that puts the process in front must not make this app connect
        app.graph.settings.baseUrl = "https://nous.invalid"
        app.graph.receive("""{"createSurface":{"surfaceId":"a","catalogId":"c","dataModel":{"day":""},"components":[{"id":"root","component":"Column","children":["where","day"]},
            {"id":"where","component":"ChoicePicker","label":"Where","filterable":true,"options":[{"label":"Ballroom","value":"b"}],"value":{"path":"/where"}},
            {"id":"day","component":"DateTimeInput","label":"Day","enableDate":true,"value":{"path":"/day"}}]}}""")
        app.graph.store.connection = Connection.LIVE
        ActivityScenario.launch<MainActivity>(Intent(app, MainActivity::class.java).setData(Uri.parse("nouscompanion://s/a"))).use { scenario ->
            fun darkIcons(): Pair<Boolean, Boolean> { lateinit var found: Pair<Boolean, Boolean>
                scenario.onActivity { a -> found = WindowCompat.getInsetsController(a.window, a.window.decorView).let { it.isAppearanceLightStatusBars to it.isAppearanceLightNavigationBars } }
                return found }
            rule.onNode(hasSetTextAction()).performTextInput("Ball")
            assertEquals("light icons on the navy bar, dark ones on the pale page", false to true, darkIcons())

            scenario.onActivity { a ->
                val night = Configuration(a.resources.configuration).apply { uiMode = (uiMode and Configuration.UI_MODE_NIGHT_MASK.inv()) or Configuration.UI_MODE_NIGHT_YES }
                @Suppress("DEPRECATION") a.resources.updateConfiguration(night, a.resources.displayMetrics)
                a.onConfigurationChanged(night); a.window.decorView.dispatchConfigurationChanged(night)
            }
            rule.onNodeWithText("Ball").assertExists()
            assertEquals("light icons above and below", false to false, darkIcons())
            val shot = rule.onRoot().captureToImage().asAndroidBitmap()
            assertEquals("the page is dark", Themes.night.bg.toArgb(), shot.getPixel(4, shot.height - 4))

            rule.onNodeWithTag("datetime:day").performClick()
            val light = TypedValue().also { assertTrue(ShadowDialog.getLatestDialog().context.theme.resolveAttribute(android.R.attr.isLightTheme, it, true)) }
            assertEquals("the date dialog is dark too", 0, light.data)
        }
    }

    /** Without `uiMode` there Android builds the screen anew at the switch. */
    @Test fun the_manifest_keeps_the_screen_when_dark_is_switched() =
        assertTrue(Regex("""android:configChanges="[^"]*\buiMode\b""").containsMatchIn(File("src/main/AndroidManifest.xml").readText()))

    // ------------------------------------------------------------------- bars

    /** At normal size everything stands as drawn. At 200% "Not connected" goes under the title; on an open card Back and the state come first, then the title, then the time. */
    @Test fun top_bar_wraps_at_200() {
        val time = "Updated Dec 20 18:30, 2 days ago"
        var open by mutableStateOf(false)
        show {
            Column {
                if (open) TopBar("Lisbon trip budget", Connection.LIVE, onBack = {}) { Text(time) } else TopBar("Settings", Connection.ERROR)
                Text("page")
            }
        }
        assertEquals("56 high under the status bar", 56f, bounds("page").top.value, 0.5f)
        assertEquals("16 from the edge", 16f, bounds("Settings").left.value, 0.5f)
        assertTrue("the state stands beside it", bounds("Not connected").left > bounds("Settings").right && bounds("Not connected").top < bounds("Settings").bottom)
        resize(2f, 320.dp)
        assertTrue("the state goes under the title when both do not fit", bounds("Not connected").top >= bounds("Settings").bottom)
        assertAllTextIsWhole("list at 200%")

        rule.runOnIdle { open = true }
        resize(1f)
        assertEquals("one height for every screen", 56f, bounds("page").top.value, 0.5f)
        assertTrue("the title stands beside Back", bounds("Lisbon trip budget").left > bounds("Back").right)
        assertEquals("the time stands under the title", bounds("Lisbon trip budget").left, bounds(time).left)
        rule.onNodeWithText("Back").assertHeightIsAtLeast(48.dp)
        for (narrow in listOf(390.dp, 320.dp)) {
            resize(2f, narrow)
            val (back, live, title, below) = listOf("Back", "Live", "Lisbon trip budget", time).map(::bounds)
            assertTrue("Back and the state first", back.top < live.bottom && live.top < back.bottom && title.top >= maxOf(back.bottom, live.bottom))
            assertTrue("then the time", below.top >= title.bottom)
            assertEquals("both at the edge", 16f to 16f, title.left.value to below.left.value)
            assertAllTextIsWhole("card at 200%, $narrow")
        }
    }

    /** A title comes from the server: up to 120 characters, line breaks too. */
    @Config(qualifiers = "w390dp-h400dp-xhdpi")
    @Test fun a_long_title_leaves_room_for_the_page() {
        val lines = (10..49).toList(); var presses = 0
        show { Column { TopBar(lines.joinToString("\n"), Connection.LIVE, onBack = {}) { Text("Updated Dec 20 18:30") }; Page(Modifier.testTag("page")) { NousButton({ presses++ }) { Text("Answer") } } } }
        for ((i, size) in listOf(1f to 390.dp, 2f to 390.dp, 2f to 320.dp).withIndex()) {
            resize(size.first, size.second)
            val page = rule.onNodeWithTag("page").getUnclippedBoundsInRoot()
            assertTrue("$size: the page begins at ${page.top}", page.top <= 200.dp && page.bottom <= 400.dp)
            rule.onNodeWithText("Answer").performScrollTo().performClick()
            assertEquals("$size", i + 1, presses)
        }
        val title = rule.onNodeWithText(lines.joinToString(" "))
        repeat(9) { title.performTouchInput { swipeUp() } }
        val moved = title.fetchSemanticsNode().config[SemanticsProperties.VerticalScrollAxisRange]
        assertTrue("the rest of the title can be reached", moved.maxValue() > 0f && moved.value() == moved.maxValue())
    }

    /** Drawn as title, state, button. What does not fit goes into the next row, and nothing lies over anything. */
    @OptIn(ExperimentalTestApi::class)
    @Test fun a_screens_own_button_has_its_place_in_the_bar() {
        var on by mutableStateOf(true); var presses = 0
        lateinit var input: InputModeManager
        show { input = LocalInputModeManager.current; Column { TopBar("Chat", Connection.ERROR, action = { BarButton("New chat", enabled = on) { presses++ } }); Text("page") } }
        assertEquals("one height for every screen", 56f, bounds("page").top.value, 0.5f)
        assertTrue("title, state, button", bounds("Chat").right < bounds("Not connected").left && bounds("Not connected").right < bounds("New chat").left)
        for (narrow in listOf(390.dp, 320.dp)) {
            resize(2f, narrow)
            val parts = listOf("Chat", "Not connected", "New chat", "page").map(::bounds)
            for ((i, a) in parts.withIndex()) for (b in parts.drop(i + 1)) assertTrue("$narrow: $a lies over $b", a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top)
            assertAllTextIsWhole("the bar with a button at 200%, $narrow")
        }
        rule.runOnIdle { assertTrue(input.requestInputMode(InputMode.Keyboard)) }
        val button = rule.onNodeWithText("New chat").assertHeightIsAtLeast(48.dp).requestFocus()
        button.performKeyInput { pressKey(Key.Enter) }
        rule.runOnIdle { on = false }
        button.assertIsNotEnabled().assertIsFocused().performKeyInput { pressKey(Key.Enter) }
        button.performClick()
        assertEquals("a paused button does nothing", 1, presses)
    }

    /** With three buttons they stand at the side of a phone held sideways. */
    @Config(qualifiers = "w844dp-h390dp-land-xhdpi")
    @Test fun nothing_lies_under_the_buttons_at_the_side() {
        val graph = graph()
        val buttons = WindowInsetsCompat.Builder().setInsets(WindowInsetsCompat.Type.navigationBars(), Insets.of(0, 0, 96, 0)).build()   // 48 dp
        rule.setContent { DeviceConfigurationOverride(DeviceConfigurationOverride.WindowInsets(buttons)) { CompanionApp(graph, Route.Settings) { } } }
        assertTrue("the rail stands at the other side", bounds("Live").right < 112.dp)
        for (node in rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsActions.GetTextLayoutResult), useUnmergedTree = true).fetchSemanticsNodes())
            assertTrue("${node.config.getOrNull(SemanticsProperties.Text)}", node.boundsInRoot.right <= (844 - 48) * 2f)
    }

    @Test fun a_lost_connection_does_not_look_like_a_live_one() {
        var state by mutableStateOf(Connection.LIVE); var refused by mutableStateOf<Refusal?>(null)
        show { TopBar("Cards", state, refused) }
        fun ground(word: String): Int { val b = bounds(word); return rule.onRoot().captureToImage().asAndroidBitmap().getPixel(((b.left.value - 5) * 2).toInt(), (b.top.value + b.bottom.value).toInt()) }
        assertEquals(Themes.day.barSoft.toArgb(), ground("Live"))
        rule.runOnIdle { state = Connection.ERROR }
        assertEquals(Themes.day.warnTint.toArgb(), ground("Not connected"))
        rule.runOnIdle { refused = Refusal.NOT_PAIRED }
        assertEquals(Themes.day.warnTint.toArgb(), ground("Not paired"))
    }

    @Test fun the_bar_below_grows_with_its_words_and_the_count_stays_round() {
        show { BottomBar(Route.Inbox, 2, null) { } }
        val chat = rule.onNodeWithContentDescription("Chat"); val cards = rule.onNodeWithContentDescription("Cards, 2 need you"); val settings = rule.onNodeWithContentDescription("Settings")
        /** Width and height of the navy circle with the number in it. */
        fun count(): Pair<Float, Float> {
            val shot = rule.onRoot().captureToImage().asAndroidBitmap(); val navy = Themes.day.accent.toArgb()
            val spots = (0 until shot.height).flatMap { y -> (0 until shot.width).filter { x -> shot.getPixel(x, y) == navy }.map { x -> x to y } }
            return (spots.maxOf { it.first } - spots.minOf { it.first } + 1) / 2f to (spots.maxOf { it.second } - spots.minOf { it.second } + 1) / 2f
        }
        cards.assertHeightIsEqualTo(48.dp)
        assertEquals("the count is a circle of 22", 22f, count().first, 1f); assertEquals(count().first, count().second, 1f)
        for (other in listOf(chat, settings)) assertEquals("three equal columns", cards.getUnclippedBoundsInRoot().width.value, other.getUnclippedBoundsInRoot().width.value, 0.6f)
        for (narrow in listOf(390.dp, 360.dp)) {
            resize(2f, narrow)
            for (item in listOf(chat, cards, settings)) item.assertHeightIsAtLeast(56.dp)
            assertEquals("the count is still round", count().first, count().second, 1f)
            assertTrue("side by side, the chat first", cards.getUnclippedBoundsInRoot().left >= chat.getUnclippedBoundsInRoot().right && settings.getUnclippedBoundsInRoot().left >= cards.getUnclippedBoundsInRoot().right)
            assertAllTextIsWhole("the bar below at 200%, $narrow")
        }
    }

    // ------------------------------------------------------ buttons and fields

    /** Without its focus the next Tab would start at the top of the screen. */
    @OptIn(ExperimentalTestApi::class)
    @Test fun a_paused_button_is_disabled_and_keeps_focus() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[
            {"id":"root","component":"Button","child":"goText","action":{"event":{"name":"go"}}},{"id":"goText","component":"Text","text":"Go"}]}}""")
        var busy by mutableStateOf(false); var presses = 0
        lateinit var input: InputModeManager
        show { input = LocalInputModeManager.current; Column { NousButton(onClick = { presses++ }, busy = busy) { Text("Refresh") }; Shown(graph) } }
        rule.runOnIdle { assertTrue("a button takes no focus in touch mode", input.requestInputMode(InputMode.Keyboard)) }

        rule.onNodeWithText("Go").requestFocus().assertIsFocused()
        rule.runOnIdle { graph.store.connection = Connection.ERROR }
        rule.onNodeWithText("Go").assertIsNotEnabled().assertIsFocused()

        val refresh = rule.onNodeWithText("Refresh").requestFocus().assertIsFocused()
        refresh.performKeyInput { pressKey(Key.Enter) }
        assertEquals(1, presses)
        rule.runOnIdle { busy = true }
        refresh.assertIsNotEnabled().assertIsFocused().performKeyInput { pressKey(Key.Enter) }
        refresh.performClick()
        assertEquals("a paused button sends nothing", 1, presses)
    }

    /** The old button was switched off for Android, which did not count such a press either. */
    @OptIn(ExperimentalTestApi::class)
    @Test fun a_press_that_began_on_a_paused_button_does_not_count() {
        var paused by mutableStateOf(false); val presses = mutableListOf<String>()
        lateinit var input: InputModeManager
        show { input = LocalInputModeManager.current; Column { NousButton({ presses += "Refresh" }, busy = paused) { Text("Refresh") }; BarButton("New chat", enabled = !paused) { presses += "New chat" } } }
        for (name in listOf("Refresh", "New chat")) {
            presses.clear()
            val button = rule.onNodeWithText(name)
            fun press(how: String, down: () -> Unit, up: () -> Unit) {
                rule.runOnIdle { paused = true }
                down(); rule.mainClock.advanceTimeBy(300)
                rule.runOnIdle { paused = false }
                up()
                rule.runOnIdle { assertEquals("$name, $how: begun while paused", emptyList<String>(), presses) }
                down(); up()
                rule.runOnIdle { assertEquals("$name, $how: a new press", listOf(name), presses); presses.clear() }
            }
            press("finger", { button.performTouchInput { down(center) } }, { button.performTouchInput { up() } })
            rule.runOnIdle { assertTrue(input.requestInputMode(InputMode.Keyboard)) }
            button.requestFocus()
            press("Enter", { button.performKeyInput { keyDown(Key.Enter) } }, { button.performKeyInput { keyUp(Key.Enter) } })
        }
    }

    /** A tree from the server can lead back into itself, a thousand times over. */
    @Test fun a_button_that_contains_itself_does_not_stop_the_list() {
        val selves = List(1000) { "\"column\"" }.joinToString(",")
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","metadata":{"extensions":{"com_nous_priority":2}},"components":[
            {"id":"root","component":"Button","child":"column","action":{"event":{"name":"go"}}},
            {"id":"column","component":"Column","children":[$selves,"go"]},{"id":"go","component":"Text","text":"Go"}]}}""")
        // Beside the test, because work without an end could not be stopped here.
        val words = CompletableFuture.supplyAsync { wordsOn(SurfaceHost(graph, "s"), Json.parseToJsonElement("\"column\""), null) }
        assertEquals("Go", words.get(5, TimeUnit.SECONDS))
        show { InboxScreen(graph) {} }
        rule.onNodeWithText("Go", useUnmergedTree = true).assertExists()
    }

    /** Two quick presses reach the buttons before the screen is drawn without the question. */
    @Test fun only_the_first_answer_to_a_question_counts() {
        val answers = mutableListOf<String>()
        show { AskFirst("Remove this device?", "Cards stop here.", "Remove", "Keep it", onConfirm = { answers += "remove" }, onDismiss = { answers += "keep" }) }
        val (remove, keep) = listOf("Remove", "Keep it").map { rule.onNodeWithText(it).fetchSemanticsNode().config[SemanticsActions.OnClick].action!! }
        rule.runOnUiThread { remove(); remove(); keep() }
        assertEquals(listOf("remove"), answers)
    }

    @Test fun a_field_shows_a_long_address_whole_and_is_read_with_its_name_and_hint() {
        val hint = "Tailscale shows it. It ends in ts.net."
        var typed by mutableStateOf("https://nous.example-tailnet.ts.net"); var wrong by mutableStateOf("")
        show { LabelledField("Address of Nous", typed, { typed = it }, hint, wrong, singleLine = false) }
        val field = rule.onNode(hasSetTextAction())
        field.assertTextContains("Address of Nous").assertTextContains(hint)
        assertFalse("TalkBack would step through this instead of the typed text", SemanticsProperties.ContentDescription in field.fetchSemanticsNode().config)
        assertEquals("the name, 8, the box (48), 6, the hint", 48f, (bounds(hint).top - bounds("Address of Nous").bottom).value - 14, 1f)
        resize(2f)
        val shown = mutableListOf<TextLayoutResult>().also { field.fetchSemanticsNode().config[SemanticsActions.GetTextLayoutResult].action!!(it) }.single()
        assertEquals("two lines", 2, shown.lineCount)

        val line = rule.onNodeWithText(hint, useUnmergedTree = true).fetchSemanticsNode()
        assertFalse("a hint is not news", SemanticsProperties.LiveRegion in line.config)
        rule.runOnIdle { typed = "nous"; wrong = "This is not an address." }
        val error = rule.onNodeWithText("This is not an address.").fetchSemanticsNode()   // no part of the field any more
        assertEquals("said once, where the hint was", line.id to LiveRegionMode.Polite, error.id to error.config[SemanticsProperties.LiveRegion])
        assertEquals("This is not an address.", field.fetchSemanticsNode().config[SemanticsProperties.Error])
        assertAllTextIsWhole("a field at 200%")
    }

    @Test fun a_value_goes_under_its_name_when_the_text_is_large() {
        show { ValueRow("Address of Nous", "nous.example.ts.net") }
        rule.onNodeWithText("Address of Nous").assertTextContains("nous.example.ts.net").assertHeightIsAtLeast(44.dp)   // one stop for a screen reader
        assertEquals("at the right end", 390f, bounds("nous.example.ts.net").right.value, 0.6f)
        resize(2f)
        assertTrue(bounds("nous.example.ts.net").top >= bounds("Address of Nous").bottom)
        assertEquals("at the left", 0f, bounds("nous.example.ts.net").left.value, 0.6f)
        assertAllTextIsWhole("a value at 200%")
    }

    // ----------------------------------------------------- the parts of a card

    @Test fun a_quiet_card_is_not_brighter_than_a_live_one_in_the_dark() {
        rule.setContent { NousThemed(Themes.night) { NousCard(Modifier.testTag("card"), quiet = true) { Text("Answered") } } }
        assertEquals(Themes.night.bg.toArgb(), rule.onNodeWithTag("card").captureToImage().asAndroidBitmap().getPixel(80, 12))
    }

    @Config(qualifiers = "w390dp-h3000dp-mdpi")
    @Test fun what_one_can_press_in_a_form_is_48_high_and_whole_at_200() {
        val options = """"options":[{"label":"Ballroom","value":"b"},{"label":"Terrace","value":"t"},{"label":"Conference","value":"c"}]"""
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{"agree":false,"one":["b"],"many":["t"],"day":"","n":3},"components":[
            {"id":"root","component":"Column","children":["agree","one","many","chips","day","n","tabs"]},
            {"id":"agree","component":"CheckBox","label":"I agree","value":{"path":"/agree"}},
            {"id":"one","component":"ChoicePicker","label":"One","variant":"mutuallyExclusive",$options,"value":{"path":"/one"}},
            {"id":"many","component":"ChoicePicker","label":"Many","variant":"multipleSelection","filterable":true,$options,"value":{"path":"/many"}},
            {"id":"chips","component":"ChoicePicker","label":"Chips","displayStyle":"chips",$options,"value":{"path":"/many"}},
            {"id":"day","component":"DateTimeInput","label":"Day","enableDate":true,"value":{"path":"/day"}},
            {"id":"n","component":"Slider","label":"Guests","min":0,"max":10,"value":{"path":"/n"}},
            {"id":"tabs","component":"Tabs","tabs":[{"title":"Overview","child":"text"},{"title":"Details","child":"text"},{"title":"History","child":"text"}]},
            {"id":"text","component":"Text","text":"first"}]}}""")
        show { Shown(graph) }
        for (size in listOf(1f, 2f)) {
            resize(size)
            val pressable = rule.onAllNodes(hasClickAction())
            val found = pressable.fetchSemanticsNodes().size
            assertEquals("a box, 9 choices, a filter, a date and 3 tabs, each one stop", 15, found)
            for (i in 0 until found) pressable[i].assertHeightIsAtLeast(48.dp)
            assertAllTextIsWhole("a form at $size")
        }
    }

    @Config(qualifiers = "w390dp-h4000dp-mdpi")
    @Test fun texts_of_charts_and_tables_have_their_room() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{
            "p":{"kind":"series","points":[{"t":"Transport","v":310},{"t":"Hotel","v":1920.5},{"t":"Entertainment","v":-46}]},
            "l":{"kind":"series","points":[{"t":"1","december":10.5,"november":13},{"t":"2","december":1012,"november":14}]},
            "rows":[{"use":"Heating","kwh":96,"change":"9 less"},{"use":"Everything else","kwh":25,"change":"7 less"}]},"components":[
            {"id":"root","component":"Column","children":["side","up","lines","list","score","metric","chips","table"]},
            {"id":"side","component":"BarChart","label":"By category","path":"/p","orientation":"horizontal"},
            {"id":"up","component":"BarChart","label":"Upright","path":"/p"},
            {"id":"lines","component":"LineChart","label":"kWh a day","path":"/l","series":[{"key":"december","label":"December this year"},{"key":"november","label":"November this year"}]},
            {"id":"list","component":"DeltaList","rows":[{"label":"Transport","delta":"+60","from":"250","to":"310","tone":"warn"}]},
            {"id":"score","component":"ScoreCard","title":"Regression suite","status":"passing","tone":"ok","items":[{"label":"Passed","value":"1,204"},{"label":"Skipped","value":"3"}]},
            {"id":"metric","component":"MetricCard","label":"Cost of the month","value":"1,840","unit":"EUR","delta":"+4%","tone":"crit","caption":"to pay"},
            {"id":"chips","component":"ChipRow","items":[{"label":"Open pull requests","value":"12","detail":"3 new"}]},
            {"id":"table","component":"DataTable","columns":[{"key":"use","label":"Use"},{"key":"kwh","label":"kWh","align":"end"},{"key":"change","label":"Change","align":"end"}],"rows":{"path":"/rows"}}]}}""")
        show { Shown(graph) }
        assertEquals(2, rule.onAllNodes(hasText("Entertainment")).fetchSemanticsNodes().size)   // the charts are drawn, not a word about broken data
        rule.onNodeWithText("250 to 310").assertExists()
        for (size in listOf(1f, 2f)) { resize(size); assertAllTextIsWhole("a report at $size") }
        resize(1f)
        val sideways = rule.onAllNodes(SemanticsMatcher.keyIsDefined(SemanticsProperties.HorizontalScrollAxisRange)).fetchSemanticsNodes()
        assertTrue("what fits does not move sideways", sideways.all { it.config[SemanticsProperties.HorizontalScrollAxisRange].maxValue() == 0f })
    }

    @Test fun table_names_go_above_figures_at_200() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","dataModel":{"rows":[{"use":"Heating","kwh":96,"change":"9 less"},{"use":"Everything else","kwh":25,"change":"7 less"}]},"components":[
            {"id":"root","component":"DataTable","columns":[{"key":"use","label":"Use"},{"key":"kwh","label":"kWh","align":"end"},{"key":"change","label":"Change","align":"end"}],"rows":{"path":"/rows"}}]}}""")
        show { Shown(graph) }
        assertEquals("one line", bounds("Heating").top, bounds("96").top)
        resize(2f)
        for ((name, figures) in listOf("Use" to listOf("kWh", "Change"), "Heating" to listOf("96", "9 less"), "Everything else" to listOf("25", "7 less"))) for (figure in figures)
            assertTrue("$figure stands under $name", bounds(figure).top >= bounds(name).bottom)
        assertEquals("the last figures end where the card's text ends", 390f - 32, bounds("9 less").right.value, 1f)
        assertAllTextIsWhole("a table at 200%")
    }

    @Test fun a_figure_is_value_then_name_then_change() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[{"id":"root","component":"MetricCard","label":"used","value":"214","unit":"kWh","delta":"18 less than Nov 1 to 20","tone":"ok"}]}}""")
        show { Shown(graph) }
        val (value, name, change) = listOf("214 kWh", "used", "18 less than Nov 1 to 20").map(::bounds)
        assertTrue(value.bottom <= name.top && name.bottom <= change.top)
        assertEquals("no pill around the change", name.left, change.left)
        rule.onNodeWithText("214 kWh").assertTextContains("used").assertTextContains("18 less than Nov 1 to 20")   // one stop for a screen reader
    }

    /** The rows are 36 high, but the first name stands as far from what is above as any text does. */
    @Test fun a_list_begins_with_its_first_name() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[{"id":"root","component":"Column","children":["a","b","list","c"]},
            {"id":"a","component":"Text","text":"one"},{"id":"b","component":"Text","text":"two"},{"id":"c","component":"Text","text":"three"},
            {"id":"list","component":"DeltaList","rows":[{"label":"Food","delta":"140 more"},{"label":"Transport","delta":"60 more"}]}]}}""")
        show { Shown(graph) }
        fun gap(upper: String, lower: String) = (bounds(lower).top - bounds(upper).bottom).value
        assertEquals(gap("one", "two"), gap("two", "Food"), 1f)
        assertEquals(gap("one", "two"), gap("Transport", "three"), 1f)
        assertEquals("rows of 36 and a line", 37f, (bounds("Transport").top - bounds("Food").top).value, 0.6f)
        resize(2f)
        assertAllTextIsWhole("a list at 200%")
        assertTrue(bounds("Food").top >= bounds("two").bottom)
    }

    @Test fun a_dialog_is_closed_by_a_word() {
        val graph = graph("""{"createSurface":{"surfaceId":"s","catalogId":"c","components":[{"id":"root","component":"Modal","trigger":"more","content":"text"},
            {"id":"more","component":"Text","text":"More"},{"id":"text","component":"Text","text":"All the details"}]}}""")
        show { Shown(graph) }
        rule.onNodeWithTag("modal-trigger:root").performClick()
        rule.onNodeWithText("All the details").assertExists()
        rule.onNodeWithText("Close").performClick()
        rule.onNodeWithText("All the details").assertDoesNotExist()
    }
}
