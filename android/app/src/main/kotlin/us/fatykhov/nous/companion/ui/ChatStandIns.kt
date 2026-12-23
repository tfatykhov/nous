package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.Block
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatEntry
import us.fatykhov.nous.companion.core.ChatMessage
import us.fatykhov.nous.companion.core.ChatPart
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.core.Words
import us.fatykhov.nous.companion.data.AppGraph

// Stands in for the parts of the chat that are built beside this one. The file goes when they are in.

internal val AppGraph.chat: Chat get() = TODO("chat-wiring")

internal fun Words.clock(ms: Long): String = time(ms).split(" ")[2]

internal fun Chat.waitsItsTurn(reply: ChatMessage): Boolean =
    reply.activity == "waiting" && messages.any { it.running && it.id < reply.id && it.session == reply.session }

@Composable
internal fun Composer(chat: () -> Chat, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    Column(modifier.fillMaxWidth()) {
        Hairline()
        Row(Modifier.padding(horizontal = 16.dp, vertical = 10.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            BasicTextField(chat().draft, { chat().draft = it }, Modifier.weight(1f).heightIn(min = 48.dp).background(t.surface), textStyle = NousType.body.copy(color = t.text))
            NousButton({ chat().send() }, kind = ButtonKind.Primary) { Text("Send") }
        }
    }
}

@Composable
internal fun EntryRow(chat: () -> Chat, entry: ChatEntry) {
    val text = entry.text
    if (text == null) NewChatLine(entry.at) else YourWords(text)
}

@Composable
internal fun ChatNotice(chat: () -> Chat) {
    if (chat().state == ChatState.NOT_CONNECTED) NousCard { Text("No connection to Nous") }
}

@Composable
internal fun ChatClosed(chat: () -> Chat, openCards: () -> Unit, openSettings: () -> Unit) {
    Text(chat().reason ?: "The chat is not available on this device.", Modifier.padding(16.dp))
}

@Composable
internal fun ChatCard(graph: AppGraph, part: ChatPart.Surface, messageId: Long, newerBelow: Boolean, toNewest: () -> Unit, open: (String) -> Unit) {
    val here = rememberShown(graph, part) { part.surfaceId in graph.store.surfaces }
    val answered = rememberShown(graph, part) { graph.store.answered[part.surfaceId] }
    when {
        answered != null -> NousCard(quiet = true) { Text("You answered: ${answered.answer}") }
        newerBelow -> NousCard(Modifier.clickable(onClick = toNewest).semantics(mergeDescendants = true) {}, quiet = true, gap = 0.dp) { Text(part.title); Text("Shown again further down") }
        here -> CompositionLocalProvider(LocalSurfaceHost provides remember(graph, part.surfaceId) { SurfaceHost(graph, part.surfaceId) }) {
            NousCard { Render("root", null, 0, emptyList()) }
        }
        else -> NousCard { Text(part.title, Modifier.semantics { heading() }) }
    }
}

@Composable
internal fun MarkdownBlocks(blocks: List<Block>, color: Color, base: TextStyle, onLink: (String) -> Unit) {
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) { for (b in blocks) StandInBlock(b, color, base) }
}

@Composable
private fun StandInBlock(block: Block, color: Color, base: TextStyle) = Text(block.plain(), style = base, color = color)

@Composable
internal fun TopBar(title: String, connection: Connection, refused: Refusal?, action: @Composable () -> Unit) {
    Box {
        TopBar(title, connection, refused)
        Box(Modifier.align(Alignment.BottomCenter)) { action() }
    }
}

@Composable
internal fun BarButton(label: String, enabled: Boolean = true, onClick: () -> Unit) {
    Box(
        Modifier.clickable(enabled = enabled, role = Role.Button, onClick = onClick).heightIn(min = Dimens.touch).padding(horizontal = 12.dp).alpha(if (enabled) 1f else 0.45f),
        contentAlignment = Alignment.Center,
    ) { Text(label, style = NousType.label, color = LocalNousTheme.current.barInk) }
}
