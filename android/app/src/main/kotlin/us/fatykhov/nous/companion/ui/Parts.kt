package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.RowScope
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal

/**
 * The navy bar every screen begins with. It lies under the status bar and keeps its own distance from it.
 * [second] is the line under the title: "Updated Dec 22 14:02 UTC" on an open card.
 */
@Composable
fun TopBar(title: String, connection: Connection? = null, refused: Refusal? = null, onBack: (() -> Unit)? = null, second: @Composable () -> Unit = {}) {
    val t = LocalNousTheme.current
    Row(
        Modifier.fillMaxWidth().background(t.bar)
            .windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Top + WindowInsetsSides.Horizontal))
            .heightIn(min = 56.dp).padding(start = if (onBack == null) Dimens.edge else 4.dp, end = Dimens.edge, top = 4.dp, bottom = 4.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        if (onBack != null) Box(
            Modifier.clip(CircleShape).clickable(role = Role.Button, onClick = onBack).heightIn(min = Dimens.touch).padding(horizontal = 12.dp),
            contentAlignment = Alignment.Center,
        ) { Text("Back", style = NousType.label, color = t.barInk) }
        Column(Modifier.weight(1f)) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(title, style = NousType.screenTitle, color = t.barInk, modifier = Modifier.weight(1f).semantics { heading() })
                if (connection != null) LivePill(connection, refused)
            }
            second()
        }
    }
}

/** The state of the connection in words; a colour alone would say nothing on the navy bar. */
@Composable
fun LivePill(connection: Connection, refused: Refusal?) {
    val t = LocalNousTheme.current
    val word = if (connection == Connection.ERROR && refused != null) "Not paired" else when (connection) {
        Connection.LIVE -> "Live"; Connection.CONNECTING -> "Connecting"; Connection.RESYNCING -> "Resyncing"; Connection.ERROR -> "Not connected"
    }
    Text(word, style = NousType.pill, color = t.bar, modifier = Modifier.background(t.barSoft, CircleShape).padding(horizontal = 10.dp, vertical = 2.dp).semantics { contentDescription = "Connection: ${word.lowercase()}" })
}

/** "Cards" and "Settings", on both screens. Chat becomes the first item when it exists. */
@Composable
fun BottomBar(route: Route, needsYou: Int, navigate: (Route) -> Unit) {
    val t = LocalNousTheme.current
    Column(Modifier.fillMaxWidth().background(t.bg)) {
        Hairline()
        Row(
            Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom + WindowInsetsSides.Horizontal)).padding(horizontal = Dimens.edge, vertical = 8.dp),
            horizontalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            BarItem("Cards", route == Route.Inbox, spoken = "Cards" + (if (needsYou > 0) ", $needsYou ${if (needsYou == 1) "needs" else "need"} you" else ""), onClick = { navigate(Route.Inbox) }) {
                if (needsYou > 0) Text(
                    "$needsYou", style = NousType.count, color = t.onAccent, textAlign = TextAlign.Center,
                    modifier = Modifier.background(t.accent, CircleShape).widthIn(min = 22.dp).padding(horizontal = 6.dp, vertical = 2.dp),
                )
            }
            BarItem("Settings", route == Route.Settings, spoken = "Settings", onClick = { navigate(Route.Settings) })
        }
    }
}

@Composable
private fun RowScope.BarItem(label: String, current: Boolean, spoken: String, onClick: () -> Unit, extra: @Composable () -> Unit = {}) {
    val t = LocalNousTheme.current
    val shape = CircleShape
    Row(
        Modifier.weight(1f)
            .then(if (current && t.light) Modifier.shadow(2.dp, shape, ambientColor = t.bar, spotColor = t.bar) else Modifier)
            .clip(shape)
            .then(if (current) Modifier.background(t.surface) else Modifier)
            .then(if (current && !t.light) Modifier.border(1.dp, t.border, shape) else Modifier)
            .clickable(role = Role.Tab, onClick = onClick)
            .heightIn(min = Dimens.touch).padding(horizontal = 8.dp)
            .semantics(mergeDescendants = true) { selected = current; contentDescription = spoken },
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.CenterHorizontally),
    ) {
        Text(label, style = if (current) NousType.label.copy(fontWeight = NousType.section.fontWeight) else NousType.label, color = if (current) t.text else t.muted)
        extra()
    }
}

/** A screen's content: scrolls, 16 dp from the edge, never wider than one can read. */
@Composable
fun Page(modifier: Modifier = Modifier, gap: Dp = 8.dp, content: @Composable ColumnScope.() -> Unit) {
    Box(modifier.fillMaxSize().verticalScroll(rememberScrollState()), contentAlignment = Alignment.TopCenter) {
        Column(Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom + WindowInsetsSides.Horizontal)).widthIn(max = Dimens.line + Dimens.edge * 2).fillMaxWidth().padding(Dimens.edge), verticalArrangement = Arrangement.spacedBy(gap), content = content)
    }
}

/** A card. [quiet] is one that needs nothing any more: an answered card, or the old place of an app that has moved. */
@Composable
fun NousCard(modifier: Modifier = Modifier, quiet: Boolean = false, padding: PaddingValues = PaddingValues(16.dp), gap: Dp = 12.dp, content: @Composable ColumnScope.() -> Unit) {
    val t = LocalNousTheme.current
    val shape = RoundedCornerShape(Dimens.card)
    val lifted = t.light && !quiet
    Column(
        modifier.fillMaxWidth()
            .then(if (lifted) Modifier.shadow(3.dp, shape, ambientColor = t.bar, spotColor = t.bar) else Modifier)
            .background(if (quiet) t.surfaceHover else t.surface, shape)
            .then(if (lifted) Modifier else Modifier.border(1.dp, t.border, shape))
            .clip(shape).padding(padding),
        verticalArrangement = Arrangement.spacedBy(gap), content = content,
    )
}

/** "Needs you", "Apps": the name of a group, with an optional quiet button at its right. */
@Composable
fun GroupHeading(text: String, modifier: Modifier = Modifier, action: @Composable () -> Unit = {}) {
    Row(modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
        Text(text, style = NousType.group, color = LocalNousTheme.current.text, modifier = Modifier.weight(1f).semantics { heading() })
        action()
    }
}

@Composable
fun Hairline(modifier: Modifier = Modifier) = HorizontalDivider(modifier, thickness = 1.dp, color = LocalNousTheme.current.border)

enum class PillTone { Plain, Ok, Warn, Wait, Info }

@Composable
fun Pill(text: String, tone: PillTone = PillTone.Plain, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    val (ground, ink) = when (tone) {
        PillTone.Plain -> t.surfaceHover to t.muted; PillTone.Ok -> t.okTint to t.ok; PillTone.Warn -> t.warnTint to t.warn
        PillTone.Wait -> t.waitTint to t.wait; PillTone.Info -> t.infoTint to t.info
    }
    Text(text, style = NousType.pill, color = ink, modifier = modifier.background(ground, CircleShape).padding(horizontal = 10.dp, vertical = 3.dp))
}

/** A screen that has only something to say: what happened, what to do, one button. */
@Composable
fun Notice(title: String, text: String, button: String? = null, onClick: () -> Unit = {}, below: @Composable ColumnScope.() -> Unit = {}) {
    val t = LocalNousTheme.current
    Page(gap = 16.dp) {
        Text(title, style = NousType.headline, color = t.text, modifier = Modifier.padding(top = 12.dp).semantics { heading() })
        Text(text, style = NousType.body, color = t.text)
        if (button != null) NousButton(onClick, Modifier.fillMaxWidth(), kind = ButtonKind.Primary) { Text(button) }
        below()
    }
}

/** For what cannot be taken back. [confirm] names what happens, [keep] what does not. */
@Composable
fun AskFirst(question: String, text: String, confirm: String, keep: String, onConfirm: () -> Unit, onDismiss: () -> Unit) {
    val t = LocalNousTheme.current
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(question, style = NousType.cardTitle, color = t.text) },
        text = { Text(text, style = NousType.body, color = t.text) },
        confirmButton = { NousButton(onClick = onConfirm, kind = ButtonKind.Danger) { Text(confirm) } },
        dismissButton = { NousButton(onClick = onDismiss, kind = ButtonKind.Borderless) { Text(keep) } },
        containerColor = t.surface, shape = RoundedCornerShape(Dimens.card),
    )
}

/** A field with its name above it and a hint, or what is wrong, below. */
@Composable
fun LabelledField(
    label: String, value: String, onValueChange: (String) -> Unit, hint: String = "", error: String = "",
    style: TextStyle = NousType.body, keyboard: KeyboardOptions = KeyboardOptions.Default, enabled: Boolean = true,
) {
    val t = LocalNousTheme.current
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        Text(label, style = NousType.label, color = t.text)
        OutlinedTextField(
            value = value, onValueChange = onValueChange, modifier = Modifier.fillMaxWidth().semantics { contentDescription = label },
            enabled = enabled, isError = error.isNotEmpty(), singleLine = true, textStyle = style, keyboardOptions = keyboard,
            shape = RoundedCornerShape(Dimens.tile), colors = fieldColors(),
        )
        if (error.isNotEmpty()) Text(error, style = NousType.small, color = t.crit) else if (hint.isNotEmpty()) Text(hint, style = NousType.small, color = t.muted)
    }
}

/** A name at the left, its value at the right. */
@Composable
fun ValueRow(name: String, value: String) {
    val t = LocalNousTheme.current
    Row(Modifier.fillMaxWidth().heightIn(min = 44.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        Text(name, style = NousType.row, color = t.text)
        Text(value, style = NousType.rowValue, color = t.text, textAlign = TextAlign.End, modifier = Modifier.weight(1f))
    }
}
