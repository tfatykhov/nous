package us.fatykhov.nous.companion.ui

import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.unit.Dp

enum class WindowLayout { PHONE, ONE_PANE, TWO_PANES }

/** How the frame divides a window of this size. [rail] is the width the rail really has. */
fun layoutFor(width: Dp, height: Dp, rail: Dp): WindowLayout = WindowLayout.PHONE

/** How a screen's head is drawn: the navy bar of a phone, the head of the one or left pane, or that of the right pane, with "Hide". */
enum class Head { BAR, PANE, BESIDE }

val LocalHead = staticCompositionLocalOf { Head.BAR }

/** The card that stands in the right pane, or null. A list marks its row, the chat its card. */
val LocalShownBeside = compositionLocalOf<String?> { null }
