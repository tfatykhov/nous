package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.LocalIndication
import androidx.compose.material.ripple.RippleAlpha
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.LocalRippleConfiguration
import androidx.compose.material3.LocalTextStyle
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RippleConfiguration
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.material3.ripple
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.ExperimentalTextApi
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontVariation
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.LineHeightStyle
import androidx.compose.ui.unit.TextUnit
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.em
import androidx.compose.ui.unit.sp
import us.fatykhov.nous.companion.R
import us.fatykhov.nous.companion.core.Tone

/**
 * One look for every screen and every card, by day and in the dark. The app follows the phone's
 * setting and ignores the theme a card names: the web keeps the seven themes, the app has one.
 */
data class NousTheme(
    val light: Boolean,
    val bg: Color, val surface: Color, val surfaceHover: Color, val mine: Color,
    val text: Color, val muted: Color, val border: Color, val ctl: Color, val field: Color,
    val accent: Color, val onAccent: Color, val link: Color, val mark: Color,
    val bar: Color, val barInk: Color, val barSoft: Color,
    val ok: Color, val okTint: Color, val warn: Color, val warnTint: Color, val crit: Color, val critTint: Color,
    val wait: Color, val waitTint: Color, val info: Color, val infoTint: Color,
    val series3: Color, val series4: Color,
    /** The plate of the working sign. */
    val sign: Color,
) {
    val soft get() = muted
    val accentDim get() = mark
    val accentGlow get() = accent.copy(alpha = 0.15f)
    val locked get() = info
    /** The plate of the working sign on the navy of the bar, by day and in the dark. */
    val barSign get() = Color(0xff1d466f)
    val nodeDecision get() = wait
    val scrim get() = text.copy(alpha = 0.5f)
    val series1 get() = mark
    val series2 get() = field
    val chartAxis get() = muted
    val chartGrid get() = border
    val display get() = NousType.family
    val mono: FontFamily get() = FontFamily.Monospace

    /** Semantic token by name, for `:core` results like `Graphs.dagStatusToken`. */
    fun token(name: String): Color = when (name) {
        "ok" -> ok; "warn" -> warn; "crit" -> crit; "accent" -> accent; "muted" -> muted
        "locked" -> locked; "soft" -> soft; "node-decision" -> nodeDecision; "border" -> border
        "series-1" -> series1; "series-2" -> series2; "series-3" -> series3; "series-4" -> series4
        "chart-axis" -> chartAxis; "chart-grid" -> chartGrid
        else -> muted
    }
    fun tone(t: Tone): Color = when (t) { Tone.OK -> ok; Tone.WARN -> warn; Tone.CRIT -> crit; Tone.NEUTRAL -> mark }
    fun toneInk(t: Tone): Color = if (t == Tone.NEUTRAL) text else tone(t)
}

private fun c(hex: Long) = Color(hex or 0xFF000000)

object Themes {
    val day = NousTheme(
        light = true,
        bg = c(0xeef2f3), surface = c(0xffffff), surfaceHover = c(0xf4f7f8), mine = c(0xdbe6ef),
        text = c(0x14202b), muted = c(0x56687a), border = c(0xe3e9ec), ctl = c(0xc9d4da), field = c(0x7a8896),
        accent = c(0x12304f), onAccent = c(0xffffff), link = c(0x2346c8), mark = c(0x274455),
        bar = c(0x12304f), barInk = c(0xffffff), barSoft = c(0xdbe6ef),
        ok = c(0x23703d), okTint = c(0xe3f2e8), warn = c(0x8a5a0e), warnTint = c(0xf8efdc), crit = c(0xb02a22), critTint = c(0xfbe9e8),
        wait = c(0x7b3fa0), waitTint = c(0xefe3f6), info = c(0x1b6a9c), infoTint = c(0xe3ecf3),
        series3 = c(0xa8408f), series4 = c(0xd0620d),
        sign = c(0x12304f),
    )
    val night = NousTheme(
        light = false,
        bg = c(0x0b1521), surface = c(0x132235), surfaceHover = c(0x1a2d44), mine = c(0x1f3a58),
        text = c(0xe6eef5), muted = c(0x9fb6c9), border = c(0x263c55), ctl = c(0x3f5b78), field = c(0x6b86a1),
        accent = c(0x86a9d4), onAccent = c(0x0b1f36), link = c(0x9db8ff), mark = c(0xb2c7dc),
        bar = c(0x12304f), barInk = c(0xffffff), barSoft = c(0xb2c7dc),
        ok = c(0x86d3a0), okTint = c(0x153526), warn = c(0xe9bd72), warnTint = c(0x362a12), crit = c(0xffa49c), critTint = c(0x3d1d20),
        wait = c(0xc4b5fd), waitTint = c(0x2b2549), info = c(0x8fc4ec), infoTint = c(0x16324a),
        series3 = c(0xd479c0), series4 = c(0xd0620d),
        sign = c(0x1d466f),
    )
    val nousDefault = day
}

/** Every text size of the app. No other file sets its own. */
object NousType {
    /** Archivo, a variable font in one file. Every weight is asked for by name: the file's own default is 600. */
    @OptIn(ExperimentalTextApi::class)
    private fun archivo(weight: Int, width: Float = 100f) =
        Font(R.font.archivo, FontWeight(weight), variationSettings = FontVariation.Settings(FontVariation.weight(weight), FontVariation.width(width)))
    val family = FontFamily(archivo(400), archivo(550), archivo(650), archivo(700))
    private fun style(size: Int, weight: Int, line: Float, spacing: TextUnit = TextUnit.Unspecified, family: FontFamily = this.family) = TextStyle(
        fontFamily = family, fontSize = size.sp, fontWeight = FontWeight(weight), lineHeight = (size * line).sp,
        letterSpacing = spacing, fontFeatureSettings = "tnum",
        lineHeightStyle = LineHeightStyle(LineHeightStyle.Alignment.Center, LineHeightStyle.Trim.None),   // as drawn: by default Compose cuts the first and the last line down to the letters
    )
    val headline = style(26, 700, 1.2f, (-0.01).em)      // Connect, Pair, a screen that only explains something
    val railTitle = style(21, 700, 1.25f, (-0.01).em)
    val screenTitle = style(20, 650, 1.25f, (-0.01).em)
    val cardTitle = style(18, 650, 1.3f)
    val group = style(16, 650, 1.4f)                     // "Needs you", "Apps"
    val appRow = style(16, 550, 1.4f)
    val body = style(16, 400, 1.5f)
    val codeField = style(20, 550, 1.2f, 0.04.em)
    val section = style(15, 650, 1.4f)
    val label = style(15, 550, 1.2f)                     // buttons, the name above a field
    val row = style(15, 400, 1.4f)
    val rowValue = style(15, 650, 1.4f)
    val small = style(14, 400, 1.45f)
    val smallStrong = style(14, 650, 1.45f)              // "Unread", "Warning"
    val pill = style(13, 550, 1.4f)
    val count = style(13, 650, 1.4f)
    val figure = style(22, 700, 1.25f, family = FontFamily(archivo(700, width = 82f)))
    val strong = SpanStyle(fontWeight = section.fontWeight)   // bold words inside a text, in its own size
}

/** Distances: 4, 8, 12, 16, 24. These have a meaning of their own. */
object Dimens {
    val edge = 16.dp
    val card = 18.dp      // radius
    val tile = 12.dp      // radius of a tile and of a field
    val touch = 48.dp     // the least height of anything one can press
    val line = 640.dp     // no text runs wider than this
    val wide = 960.dp     // a page with groups side by side or a table
}

val LocalNousTheme = staticCompositionLocalOf { Themes.day }

/** A press and the keyboard's focus, in the ink of the place: so they show on the navy bar and on a filled button too. A paused button keeps only the focus. */
@OptIn(ExperimentalMaterial3Api::class)
internal fun pressLook(pressed: Boolean = true) =
    RippleConfiguration(rippleAlpha = RippleAlpha(draggedAlpha = 0.18f, focusedAlpha = 0.14f, hoveredAlpha = 0.10f, pressedAlpha = if (pressed) 0.22f else 0f))

/**
 * Installs the look, also for Material's own dialogs and fields, and the press feedback: without an
 * indication of its own every `Modifier.clickable` falls back to Compose's faint black overlay.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun NousThemed(theme: NousTheme, content: @Composable () -> Unit) {
    val scheme = (if (theme.light) lightColorScheme() else darkColorScheme()).copy(
        primary = theme.accent, onPrimary = theme.onAccent, primaryContainer = theme.mine, onPrimaryContainer = theme.text,
        secondaryContainer = theme.mine, onSecondaryContainer = theme.text,
        background = theme.bg, onBackground = theme.text, surface = theme.surface, onSurface = theme.text,
        surfaceVariant = theme.surfaceHover, onSurfaceVariant = theme.muted, surfaceTint = theme.surface,
        surfaceContainerLowest = theme.surface, surfaceContainerLow = theme.surface, surfaceContainer = theme.surface,
        surfaceContainerHigh = theme.surface, surfaceContainerHighest = theme.surfaceHover,
        outline = theme.field, outlineVariant = theme.border, error = theme.crit, errorContainer = theme.critTint, onErrorContainer = theme.crit,
    )
    val type = Typography(bodyLarge = NousType.body, bodyMedium = NousType.body, bodySmall = NousType.small, labelLarge = NousType.label, headlineSmall = NousType.cardTitle)
    MaterialTheme(colorScheme = scheme, typography = type) {
        CompositionLocalProvider(
            LocalNousTheme provides theme,
            LocalContentColor provides theme.text,
            LocalTextStyle provides NousType.body,
            LocalIndication provides ripple(),
            LocalRippleConfiguration provides pressLook(),
            content = content,
        )
    }
}
