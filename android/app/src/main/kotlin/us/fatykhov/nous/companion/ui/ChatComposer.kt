package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatButton
import us.fatykhov.nous.companion.core.ChatEntry

/** The text field and its one button. The chat holds the text; the field adds only the cursor and the word that the keyboard is still at. */
@Composable
internal fun Composer(chat: () -> Chat, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    val now = chat()
    var typed by remember { mutableStateOf(TextFieldValue()) }
    // Not what was typed last, but what the chat has put there or taken away: the cursor goes to its end.
    val shown = if (typed.text == now.draft) typed else TextFieldValue(now.draft, TextRange(now.draft.length))
    SideEffect { typed = shown }
    val source = remember { MutableInteractionSource() }
    val focused by source.collectIsFocusedAsState()
    val stop = now.button == ChatButton.STOP || now.button == ChatButton.STOP_OFF

    UnderMessages(modifier) {
        val notices = listOfNotNull(now.notice, "New chat did not reach Nous.".takeIf { now.newChatLost })
        Said(notices.joinToString("\n").ifEmpty { null }, Modifier.padding(bottom = 8.dp))
        Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            BasicTextField(
                value = shown,
                onValueChange = {
                    // The keyboard may write once more before the field has shown what the chat did to the text. That must not undo it.
                    if (typed.text == chat().draft) {
                        typed = it
                        if (it.text != chat().draft) chat().draft = it.text
                    }
                },
                // With typed text there is no name: TalkBack would step through the name instead of the text.
                modifier = Modifier.weight(1f).heightIn(Dimens.touch, 160.dp).semantics { if (shown.text.isEmpty()) contentDescription = "Message to Nous" },
                textStyle = NousType.body.copy(color = t.text),
                keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Sentences),
                interactionSource = source,
                cursorBrush = SolidColor(t.accent),
                decorationBox = { field ->
                    val shape = RoundedCornerShape(24.dp)
                    Box(
                        Modifier.background(t.surface, shape).border(1.dp, if (focused) t.accent else t.field, shape).padding(horizontal = 16.dp, vertical = 12.dp),
                        contentAlignment = Alignment.CenterStart,
                    ) {
                        if (shown.text.isEmpty()) Text("Message", Modifier.clearAndSetSemantics { }, color = t.muted)
                        field()
                    }
                },
            )
            NousButton(
                onClick = { if (stop) chat().stop() else chat().send() },
                enabled = now.button == ChatButton.SEND || now.button == ChatButton.STOP,
                kind = if (stop) ButtonKind.Default else ButtonKind.Primary,
            ) {
                // The longer name is on the word itself: on the button, both would be read.
                Text(if (stop) "Stop" else "Send", Modifier.semantics { if (stop) contentDescription = "Stop the reply" })
            }
        }
    }
}

/** What was tapped here and is not in the list yet: a message, or a New chat. Below it stands how it goes on, and what a tap does. */
@Composable
internal fun EntryRow(chat: () -> Chat, entry: ChatEntry) {
    val t = LocalNousTheme.current
    val now = chat()
    // Most messages have arrived within a second, so a word would only flash.
    var slow by remember(entry.clientId) { mutableStateOf(false) }
    LaunchedEffect(entry.clientId) { delay(1_000); slow = true }

    // Only into a field that is there and empty: else the text would be out of sight, or what is typed would be lost.
    val takesBack = entry.refusal != null && now.state.open && now.draft.isBlank()
    val words = when {
        takesBack -> "${entry.refusal}\nTap to change it"
        entry.refusal != null -> entry.refusal + if (now.state.open) "\nSend or clear what you typed first." else ""
        entry.setAside -> "Not sent. Tap to try again"
        entry.accepted -> null
        now.busy -> "Not sent yet, Nous is busy"
        else -> "Sending".takeIf { slow }
    }
    val tap: Pair<String, () -> Unit>? = when {
        takesBack -> "change it" to { chat().takeBack(entry.clientId) }
        entry.setAside -> "try again" to { chat().retry(entry.clientId) }
        else -> null
    }
    val modifier = if (tap == null) Modifier else Modifier.clip(RoundedCornerShape(Dimens.card, Dimens.card, 4.dp, 4.dp))
        .clickable(onClickLabel = tap.first, role = Role.Button, onClick = tap.second).heightIn(min = Dimens.touch)
    val below = @Composable {
        if (words != null) Text(words, color = if (entry.waits) t.muted else t.crit, style = NousType.small)
    }
    val text = entry.text
    if (text == null) NewChatLine(entry.at, modifier, below) else YourWords(text, modifier, below)
}
