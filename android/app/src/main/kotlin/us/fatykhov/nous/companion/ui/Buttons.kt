package us.fatykhov.nous.companion.ui

import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.Spring
import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.animation.core.spring
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsPressedAsState
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.LocalRippleConfiguration
import androidx.compose.material3.LocalTextStyle
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shape
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.input.key.KeyEventType
import androidx.compose.ui.input.key.onPreviewKeyEvent
import androidx.compose.ui.input.key.type
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.disabled
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp

/** [Chosen] is the one of several that holds: a tab, a filter, a chip. It is quiet, so that only the main action is filled. */
enum class ButtonKind { Default, Primary, Borderless, Danger, Chosen }

/**
 * The ink a button asks its label to use. The catalog `Text` renderer paints
 * in the theme's text colour, so a primary button's label ignored the
 * button's `on-accent` ink; on the web the child simply inherits it. Null
 * outside a button.
 */
val LocalButtonInk = compositionLocalOf<Color?> { null }

const val PRESSED_SCALE = 0.96f

/** How strongly a paused button or field is drawn. */
internal const val PAUSED = 0.45f

/** Counts a press only when it also began while the button was [on]. A button switched off for Android does that by itself, a paused one does not. */
internal class Press {
    var on = true
    var onClick: () -> Unit = {}
    private var beganPaused = false
    val watch = Modifier
        .pointerInput(Unit) { awaitEachGesture { beganPaused = false; awaitFirstDown(requireUnconsumed = false, pass = PointerEventPass.Initial); beganPaused = !on } }
        .onPreviewKeyEvent { if (it.type == KeyEventType.KeyDown && it.nativeKeyEvent.repeatCount == 0) beganPaused = !on; false }   // a key held down repeats
    fun end() { val counts = on && !beganPaused; beganPaused = false; if (counts) onClick() }
}

@Composable
internal fun rememberPress(on: Boolean, onClick: () -> Unit) = remember { Press() }.also { it.on = on; it.onClick = onClick }

/**
 * Every button in the app, so they all look and respond like one. A press answers three ways: a ripple, the surface
 * easing down to 96 %, and another fill or edge.
 *
 * With [enabled] false or [busy] true it is paused: pale, "disabled" for a screen reader, and a press does nothing. It is
 * not switched off for Android, because that takes the keyboard's focus from the whole screen.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun NousButton(
    onClick: () -> Unit,
    modifier: Modifier = Modifier,
    enabled: Boolean = true,
    kind: ButtonKind = ButtonKind.Default,
    busy: Boolean = false,
    shape: Shape = RoundedCornerShape(30.dp),   // a full round up to 60 dp; rounder, a label of three lines would touch the corners
    contentPadding: PaddingValues = PaddingValues(horizontal = 21.dp, vertical = 14.dp),
    content: @Composable RowScope.() -> Unit,
) {
    val t = LocalNousTheme.current
    val interaction = remember { MutableInteractionSource() }
    val pressed by interaction.collectIsPressedAsState()
    val on = enabled && !busy
    val press = rememberPress(on, onClick)
    val active = pressed && on
    val scale by animateFloatAsState(
        targetValue = if (active) PRESSED_SCALE else 1f,
        animationSpec = spring(dampingRatio = Spring.DampingRatioNoBouncy, stiffness = Spring.StiffnessMedium),
        label = "press-scale",
    )
    // A new look comes at once, like everything around it. Only a press glides.
    val container by key(t) { animateColorAsState(
        when (kind) {
            ButtonKind.Primary -> if (active) t.accentDim else t.accent
            ButtonKind.Default -> if (active) t.surfaceHover else t.surface
            ButtonKind.Danger -> if (active) t.critTint.copy(alpha = 0.7f) else t.critTint
            ButtonKind.Chosen -> t.mine
            ButtonKind.Borderless -> if (active) t.surfaceHover else Color.Transparent
        },
        label = "press-fill",
    ) }
    val ink = when (kind) {
        ButtonKind.Primary -> t.onAccent
        ButtonKind.Default, ButtonKind.Chosen -> t.text
        ButtonKind.Danger -> t.crit
        ButtonKind.Borderless -> if (active) t.text else t.soft
    }
    val border = when (kind) {
        ButtonKind.Default -> BorderStroke(1.dp, if (active) t.accent else t.ctl)
        ButtonKind.Chosen -> BorderStroke(1.dp, t.accent)   // the ground alone is too close to that of the others
        else -> null
    }
    CompositionLocalProvider(LocalRippleConfiguration provides pressLook(pressed = on)) {
        Button(
            onClick = press::end,
            modifier = modifier.then(press.watch).heightIn(min = Dimens.touch).graphicsLayer { scaleX = scale; scaleY = scale; alpha = if (on) 1f else PAUSED }.semantics { if (!on) disabled() },
            shape = shape,
            colors = ButtonDefaults.buttonColors(containerColor = container, contentColor = ink),
            border = border,
            elevation = null,
            interactionSource = interaction,
            contentPadding = contentPadding,
        ) {
            CompositionLocalProvider(LocalButtonInk provides ink, LocalTextStyle provides NousType.label.copy(textAlign = TextAlign.Center)) {
                if (busy) {
                    CircularProgressIndicator(
                        modifier = Modifier.size(14.dp).testTag("busy"),
                        color = ink, strokeWidth = 2.dp,
                    )
                    Spacer(Modifier.width(8.dp))
                }
                content()
            }
        }
    }
}
