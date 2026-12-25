package us.fatykhov.nous.companion.ui

import android.content.ActivityNotFoundException
import android.view.accessibility.AccessibilityManager
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.PickVisualMediaRequest
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.interaction.collectIsFocusedAsState
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.isImeVisible
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextRange
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Attached
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatButton
import us.fatykhov.nous.companion.core.ChatEntry
import us.fatykhov.nous.companion.core.ChatFile
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.MOST_FILES
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.FileSource
import us.fatykhov.nous.companion.data.Room
import us.fatykhov.nous.companion.data.Uploads

/** The text field and its one button, and what goes with the message. The chat holds the text; the field adds only the cursor and the word that the keyboard is still at. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
internal fun Composer(graph: AppGraph, chat: () -> Chat, modifier: Modifier = Modifier, place: ChatPlace? = null, showEarlier: (String) -> Unit = {}) {
    val t = LocalNousTheme.current
    val uploads = graph.uploads
    val now = chat()
    var typed by remember { mutableStateOf(TextFieldValue()) }
    // Not what was typed last, but what the chat has put there or taken away: the cursor goes to its end.
    val shown = if (typed.text == now.draft) typed else TextFieldValue(now.draft, TextRange(now.draft.length))
    SideEffect { typed = shown }
    val source = remember { MutableInteractionSource() }
    val focused by source.collectIsFocusedAsState()
    val field = remember { FocusRequester() }
    if (place?.write == true) LaunchedEffect(place) { field.requestFocus(); place.write = false }
    val stop = now.button == ChatButton.STOP || now.button == ChatButton.STOP_OFF

    UnderMessages(modifier.atLowerEdge()) {
        val notices = listOfNotNull(
            now.notice, "New chat did not reach Nous.".takeIf { now.newChatLost },
            "Attach up to five files per message.".takeIf { uploads.tooMany }, "Text files together may be up to 2 MB.".takeIf { now.textFilesTooLong },
        )
        Said(notices.joinToString("\n").ifEmpty { null }, Modifier.padding(bottom = 8.dp))
        StillAnswering(chat, showEarlier)
        now.about?.let { about ->
            Row(Modifier.fillMaxWidth().heightIn(min = Dimens.touch), Arrangement.spacedBy(12.dp), Alignment.CenterVertically) {
                Text(about.label, Modifier.weight(1f), style = NousType.rowValue, color = t.text, maxLines = 2, overflow = TextOverflow.Ellipsis)
                TextButton("Remove", spoken = "Remove ${about.label}") { chat().about = null }
            }
        }
        // The field and its button are measured first: in a low window the rows get what is left.
        if (now.attached.isNotEmpty()) Column(Modifier.weight(1f, fill = false).fillMaxWidth().padding(bottom = 8.dp).heightIn(max = 220.dp).verticalScroll(rememberScrollState())) {
            for (one in now.attached) key(one.key) { AttachedRow(one, graph, uploads) }
        }
        val room = now.attached.size < MOST_FILES
        // On a small screen or with large text the field needs the whole line.
        val above = LocalWindowInfo.current.containerDpSize.width / LocalDensity.current.fontScale < 330.dp
        // Sideways, over the keyboard, there is no room for another line.
        val low = WindowInsets.isImeVisible && LocalWindowInfo.current.containerDpSize.height < 480.dp
        val switch = graph.sounds.canRead && !low
        if (above || switch) FlowRow(Modifier.fillMaxWidth(), Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
            AttachButton(uploads, room)
            if (switch) ReadRepliesSwitch(graph, narrow = above)
        }
        Row(verticalAlignment = Alignment.Bottom, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (!above && !switch) AttachButton(uploads, room)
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
                modifier = Modifier.weight(1f).focusRequester(field).heightIn(Dimens.touch, 160.dp).semantics { if (shown.text.isEmpty()) contentDescription = "Message to Nous" },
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

/** Reads each reply to what is sent from here as soon as it can be. [narrow]: its words take two lines, so that it still fits beside something. */
@Composable
private fun ReadRepliesSwitch(graph: AppGraph, narrow: Boolean) {
    val t = LocalNousTheme.current
    var speaks by remember { mutableStateOf(graph.screenReader.isTouchExplorationEnabled) }
    DisposableEffect(graph) {
        val listener = AccessibilityManager.TouchExplorationStateChangeListener { speaks = it; if (it) graph.replies.off() }
        graph.screenReader.addTouchExplorationStateChangeListener(listener)
        onDispose { graph.screenReader.removeTouchExplorationStateChangeListener(listener) }
    }
    val on = graph.settings.readReplies && !speaks
    Row(
        Modifier.heightIn(min = Dimens.touch).toggleable(on, enabled = !speaks, role = Role.Switch) { graph.settings.readReplies = it; if (!it) graph.replies.off() },
        Arrangement.spacedBy(12.dp), Alignment.CenterVertically,
    ) {
        Column(if (narrow) Modifier.widthIn(max = 100.dp * LocalDensity.current.fontScale) else Modifier, horizontalAlignment = Alignment.End) {
            Text("Read replies aloud", style = NousType.label, color = t.text, textAlign = TextAlign.End)
            if (speaks) Text("Off while the screen reader is on", style = NousType.small, color = t.muted, textAlign = TextAlign.End)
        }
        Switch(on, onCheckedChange = null, enabled = !speaks)
    }
}

/** The two places to pick from. Neither needs a permission: Android shows the page, and this app gets only what is picked there. */
@Composable
private fun AttachButton(uploads: Uploads, enabled: Boolean) {
    val t = LocalNousTheme.current
    var asked by remember { mutableStateOf(false) }
    val pictures = rememberLauncherForActivityResult(ActivityResultContracts.PickMultipleVisualMedia(MOST_FILES)) { uploads.add(it) }
    val files = rememberLauncherForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uploads.add(it) }
    fun open(page: () -> Unit) { asked = false; try { page() } catch (_: ActivityNotFoundException) {} }
    Box {
        TextButton("Attach", enabled) { asked = true }
        DropdownMenu(asked, { asked = false }, containerColor = t.surface, shape = RoundedCornerShape(Dimens.tile)) {
            DropdownMenuItem({ Text("Pictures", style = NousType.body, color = t.text) }, { open { pictures.launch(PickVisualMediaRequest(ActivityResultContracts.PickVisualMedia.ImageOnly)) } })
            // Of any kind: a file of code is often of none that Android knows. Nous says what it does not read.
            DropdownMenuItem({ Text("Files", style = NousType.body, color = t.text) }, { open { files.launch(arrayOf("*/*")) } })
        }
    }
}

/** A file beside the draft: what it is or how far it has got, and the way to take it away. */
@Composable
private fun AttachedRow(one: Attached, graph: AppGraph, uploads: Uploads) {
    val t = LocalNousTheme.current
    val upload = uploads[one.key]
    val trouble = upload?.trouble
    Row(Modifier.fillMaxWidth().heightIn(min = Dimens.touch), Arrangement.spacedBy(12.dp), Alignment.CenterVertically) {
        one.file?.takeIf { it.kind == ChatFile.Kind.IMAGE }?.let { file ->
            val side = with(LocalDensity.current) { 40.dp.roundToPx() }
            val look = rememberLook(graph, remember(file) { FileSource.of(file) }, remember(side) { Room(side, side, cover = true) })
            look.picture?.let { PictureView(it, null, Modifier.size(40.dp).clip(RoundedCornerShape(8.dp)), ContentScale.Crop) }
        }
        Column(Modifier.weight(1f)) {
            Column(Modifier.semantics(mergeDescendants = true) {}) {
                Text(one.name, style = NousType.rowValue, color = t.text, maxLines = 1, overflow = TextOverflow.MiddleEllipsis)
                val words = one.file?.info ?: trouble ?: upload?.percent?.takeIf { it in 1..99 }?.let { "Uploading, $it %" } ?: "Uploading"
                // Said once it is there or has failed, not with every percent.
                Text(words, Modifier.semantics { if (one.file != null || trouble != null) liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = if (trouble != null) t.crit else t.muted)
            }
            if (trouble != null) Box(Modifier.offset(x = (-12).dp)) { TextButton("Try again", spoken = "Try again: ${one.name}") { uploads.retry(one.key) } }
        }
        TextButton("Remove", spoken = "Remove ${one.name}") { uploads.remove(one.key) }
    }
}

/** What was tapped here and is not in the list yet: a message, or a New chat. Below it stands how it goes on, and what a tap does. */
@Composable
internal fun EntryRow(graph: AppGraph, chat: () -> Chat, entry: ChatEntry) {
    val t = LocalNousTheme.current
    val now = chat()
    // Most messages have arrived within a second, so a word would only flash.
    var slow by remember(entry.clientId) { mutableStateOf(false) }
    LaunchedEffect(entry.clientId) { delay(1_000); slow = true }

    // Only into a field that is there and empty: else the text would be out of sight, or what is typed would be lost.
    val takesBack = entry.refusal != null && now.state.open && now.draft.isBlank() && now.attached.isEmpty() && now.about == null
    val words = when {
        takesBack -> "${entry.refusal}\nTap to change it"
        entry.refusal != null -> entry.refusal + if (now.state.open) "\nSend or clear what is in the message field first." else ""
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
    val below: (@Composable () -> Unit)? = if (words == null) null else {{
        Text(words, color = if (entry.waits) t.muted else t.crit, style = NousType.small)
    }}
    val text = entry.text
    if (text == null) NewChatLine(entry.at, modifier, below ?: {}) else YourMessage(text, entry.files.map { ChatPart.File(it) }, graph, modifier, entry.about?.let { ChatPart.About(it.label, it.update) }, below)
}
