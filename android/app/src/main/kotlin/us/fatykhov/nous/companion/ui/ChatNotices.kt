package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.shadow
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.isTraversalGroup
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.text
import androidx.compose.ui.semantics.traversalIndex
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.PairingWords
import us.fatykhov.nous.companion.core.Words

/** The end of the list without a connection. The messages above it stay, and so does what is typed below. */
@Composable
internal fun ChatNotice(chat: () -> Chat) {
    if (chat().state != ChatState.NOT_CONNECTED) return
    val t = LocalNousTheme.current
    val shape = RoundedCornerShape(Dimens.card)
    var asked by remember { mutableStateOf<Long?>(null) }
    FlowRow(
        Modifier.fillMaxWidth().then(if (t.light) Modifier.shadow(6.dp, shape, ambientColor = t.bar.copy(alpha = 0.4f), spotColor = t.bar.copy(alpha = 0.4f)) else Modifier)
            .background(t.warnTint, shape).padding(start = 16.dp, top = 12.dp, end = 12.dp, bottom = 16.dp).semantics { isTraversalGroup = true },
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(4.dp), itemVerticalAlignment = Alignment.CenterVertically,
    ) {
        // As wide as its one line asks for, so with large text the button goes below it.
        val unchecked = chat().unchecked
        Text(if (unchecked) PairingWords.UNCHECKED_TITLE else "No connection to Nous", Modifier.weight(1f).width(IntrinsicSize.Max), style = NousType.group)
        // Read last, after what to do first.
        NousButton({ asked = chat().checkedAt; chat().retry() }, Modifier.semantics { traversalIndex = 1f }) { Text("Try again") }
        Text((if (unchecked) PairingWords.UNCHECKED else "Check that Tailscale is on, then try again.") + " What you typed stays in the field below.", Modifier.fillMaxWidth())
        Answer(chat, asked, if (unchecked) "This device still can't be checked." else "Still not connected.")
    }
}

/** A reply from before the New chat goes on. Only one that was asked for here or on the web can be stopped from here. */
@Composable
internal fun StillAnswering(chat: () -> Chat, show: (String) -> Unit) {
    val reply = chat().previous.firstOrNull() ?: return
    val here = reply.origin != "telegram"
    FlowRow(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, itemVerticalAlignment = Alignment.CenterVertically) {
        Text(
            "Nous is still answering in the previous conversation." + if (here) "" else " That reply is for Telegram and can't be stopped here.",
            Modifier.semantics { liveRegion = LiveRegionMode.Polite }, style = NousType.small, color = LocalNousTheme.current.muted,
        )
        // The first word begins where the line above begins. A press that began for one reply does not end on the next.
        key(reply.id) { Row(Modifier.offset(x = (-12).dp)) {
            if (here) TextButton("Stop", enabled = !chat().isStopping(reply), spoken = "Stop the reply in the previous conversation") { chat().stop(reply) }
            TextButton("Show", spoken = "Show the previous conversation") { reply.session?.let(show) }
        } }
    }
}

/** The chat is off, or the phone has to be paired first. It stands in place of the field, and nothing in it touches the pairing. */
@Composable
internal fun ChatClosed(chat: () -> Chat, openCards: () -> Unit, openSettings: () -> Unit) {
    val t = LocalNousTheme.current
    val now = chat()
    val state = now.state
    val alone = now.shown.isEmpty() && now.entries.isEmpty()
    var asked by remember { mutableStateOf<Long?>(null) }
    UnderMessages(line = !alone) {
        Column(
            (if (alone) Modifier.fillMaxHeight() else Modifier).verticalScroll(rememberScrollState()).padding(vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp, Alignment.CenterVertically),
        ) {
            Text(
                when (state) {
                    ChatState.NOT_ALLOWED -> "Chat is off for this device"
                    ChatState.NOT_PAIRED -> PairingWords.INBOX_NOT_PAIRED_TITLE
                    ChatState.SIGN_IN -> "Sign in again"
                    else -> "Chat is off"
                },
                Modifier.semantics { heading() }, style = if (alone) NousType.headline else NousType.cardTitle,
            )
            Text(
                when (state) {
                    // The sentence of such an answer is about the address, not about the chat.
                    ChatState.NO_CHAT -> "Nous has no chat right now. What you have not sent stays on this device."
                    // The server's sentence is about signing in on the web, which does not help here.
                    ChatState.NOT_PAIRED -> "Pair this device in the app's settings to chat."
                    ChatState.SIGN_IN -> now.reason ?: "The server asks you to sign in again."
                    else -> now.reason ?: "The chat is not available on this device."
                },
            )
            FlowRow(Modifier.padding(top = 12.dp), horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                val half = Modifier.weight(1f).width(IntrinsicSize.Max)
                if (state == ChatState.NOT_PAIRED) NousButton(openSettings, half, kind = ButtonKind.Primary) { Text("Open Settings") }
                else NousButton({ asked = chat().checkedAt; chat().retry() }, half, kind = ButtonKind.Primary) { Text("Check again") }
                if (state == ChatState.NOT_ALLOWED || state == ChatState.NO_CHAT) NousButton(openCards, half) { Text("Go to cards") }
            }
            Answer(chat, asked, if (state == ChatState.SIGN_IN) "Still not signed in." else "Still off.")
        }
    }
}

/** What stands under the messages: a line above it, clear of the system's bars, no wider than one can read. */
@Composable
internal fun UnderMessages(modifier: Modifier = Modifier, line: Boolean = true, content: @Composable ColumnScope.() -> Unit) {
    Column(modifier.fillMaxWidth().background(LocalNousTheme.current.bg), horizontalAlignment = Alignment.CenterHorizontally) {
        if (line) Hairline()
        Column(
            Modifier.windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom + WindowInsetsSides.Horizontal))
                .widthIn(max = Dimens.line + Dimens.edge * 2).fillMaxWidth().padding(horizontal = Dimens.edge, vertical = 8.dp),
            content = content,
        )
    }
}

/** What a tap on "Try again" or "Check again" has brought. [asked] is [Chat.checkedAt] at the tap, null before the first one. */
@Composable
private fun Answer(chat: () -> Chat, asked: Long?, still: String) {
    val checked = chat().checkedAt
    // A check that fails at once brings the same words again: without a moment of "Checking" the second tap would look lost.
    var soon by remember(asked) { mutableStateOf(true) }
    LaunchedEffect(asked) { delay(500); soon = false }
    val checking = soon || checked == asked
    val answer = remember(checking) { checked }   // the checks that the app makes on its own move the time without a word
    Said(
        if (asked == null) null else if (checking) "Checking" else "$still Checked ${Words.clock(checked)}.",
        aloud = checking || checked == answer,
    )
}

/** Is said by itself when it changes. A screen reader hears that only from a part it knew before, so this one is there without words too. */
@Composable
internal fun Said(words: String?, modifier: Modifier = Modifier, aloud: Boolean = true) {
    Box(Modifier.fillMaxWidth().heightIn(min = 1.dp).clearAndSetSemantics {
        if (aloud) liveRegion = LiveRegionMode.Polite
        if (words != null) text = AnnotatedString(words)
    }) {
        if (words != null) Text(words, modifier, style = NousType.small)
    }
}
