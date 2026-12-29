package us.fatykhov.nous.companion.ui

import android.provider.Settings
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.delay
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.Connection
import us.fatykhov.nous.companion.core.Refusal
import us.fatykhov.nous.companion.data.AppGraph
import java.time.ZoneId

/** Shown in the inbox and Settings when the address is plain http on a build that will not use clear text. */
const val NEEDS_HTTPS = "This app needs the https address of Nous. Remove this device, then connect again with the https address."

/** Opens Settings from anywhere in the tree (a refused tap offers it); a no-op where no shell provides it. */
val LocalOpenSettings = staticCompositionLocalOf<() -> Unit> { {} }

/** Opens an update from the chat; a no-op where no shell provides it. */
val LocalOpenUpdate = staticCompositionLocalOf<(Long) -> Unit> { {} }

/** Opens the Pair screen from wherever Nous refused this phone; a no-op where no shell provides it. */
val LocalOpenPairing = staticCompositionLocalOf<() -> Unit> { {} }

sealed interface Route {
    data object Chat : Route
    data object Updates : Route
    data object Inbox : Route
    data object Settings : Route
    /** One thing in full. [from] is where it was opened, the chat or its list: Back leads there. */
    sealed interface Opened : Route { val from: Route }
    data class Surface(val id: String, override val from: Route = Inbox) : Opened
    data class Report(val id: Long, override val from: Route = Updates) : Opened
    /** The conversations before the current one: their list, or one of them. In a wide window both. */
    data class Earlier(val session: String? = null) : Opened { override val from get() = Chat }
}

@Composable
fun CompanionApp(graph: AppGraph, route: Route, navigate: (Route) -> Unit) {
    val t = if (graph.settings.appearance.dark ?: isSystemInDarkTheme()) Themes.night else Themes.day
    // `settings.configured` is a plain file-backed property, invisible to Compose: after a
    // successful Connect the base URL was saved but nothing recomposed, so the Connect screen
    // stayed (on-device report). This state is what flips the shell. True once the first
    // connection is over, pairing included; saved, so that a rebuilt screen skips neither.
    var configured by rememberSaveable { mutableStateOf(graph.settings.configured) }
    // The Pair screen covers whatever opened it, and Back uncovers that: Connect the first time.
    var pairing by rememberSaveable { mutableStateOf(false) }
    val openPairing = { graph.pairing.clearNote(); pairing = true }
    // A Disconnect finishes on the app's scope, possibly after this screen was rebuilt
    // (a change to dark mode): read the settings again whenever that work changes state.
    val pairingWork = graph.pairing.state
    LaunchedEffect(pairingWork) { if ((configured || pairing) && !graph.settings.configured) { configured = false; pairing = false; navigate(Route.Chat) } }
    // A phone travels while the app's process lives on: read on every return and twice a minute, like the age of an open app.
    val life = LocalLifecycleOwner.current
    val zone by produceState(ZoneId.systemDefault(), life) { life.repeatOnLifecycle(Lifecycle.State.STARTED) { while (true) { value = ZoneId.systemDefault(); delay(30_000) } } }
    // Above the screens, so that a look at the cards changes nothing in the chat. A new connection begins at its end.
    val place = remember(configured) { ChatPlace() }
    val updatesPlace = remember(configured) { UpdatesPlace() }
    // Settings only cover what was there: it stays as it was, and Back leads to it. A card that ends meanwhile, and what this device may not see any more, is forgotten at once.
    val covered = remember(configured) { arrayOf<Route>(Route.Chat) }
    if (route != Route.Settings) covered[0] = route
    val holds = rememberShown(graph, covered[0]) {
        when (val it = covered[0]) {
            Route.Chat, Route.Inbox -> true
            is Route.Surface -> graph.engine.refused == null && (graph.store.surfaces[it.id] != null || graph.store.connection != Connection.LIVE)
            else -> graph.chat.state.open
        }
    }
    if (route == Route.Settings && !holds) covered[0] = Route.Chat
    val there = covered[0]
    val atUpdates = there == Route.Updates || (there as? Route.Report)?.from == Route.Updates
    SideEffect { if (!atUpdates) updatesPlace.left() }
    val earlierPlace = remember(configured) { EarlierPlace() }
    // What was searched for goes when "Earlier" is left, but not for a card that covers a conversation. The way to a message ends when its conversation is left.
    LaunchedEffect(there) {
        if (there !is Route.Earlier && (there as? Route.Opened)?.from !is Route.Earlier) graph.earlier.search.clear()
        graph.past?.first?.let { if (it != (there as? Route.Earlier)?.session) graph.past = null }
    }
    val bothFit = windowLayout(graph.settings) == WindowLayout.TWO_PANES
    val listBeside = roomFor() == WindowLayout.TWO_PANES
    val chatState = rememberShown(graph) { graph.chat.state }
    // A lost answer says nothing about whether there is a chat: what the last one said still holds.
    val said = remember(configured) { arrayOf(chatState) }
    if (chatState != ChatState.NOT_CONNECTED) said[0] = chatState
    // A phone that is not paired or may not chat yet is not meant: the chat tells it what to do.
    val noChat = said[0] == ChatState.OFF || said[0] == ChatState.NO_CHAT
    val home = if (noChat) Route.Inbox else Route.Chat
    // Then the cards have the whole window: a pane that only says so would lead to the pane beside it.
    val chat = !noChat && said[0] != ChatState.NOT_ALLOWED
    // Without a chat the app opens on the cards: once, at the first answer, and only while the person has not gone anywhere yet.
    var opened by rememberSaveable(configured) { mutableStateOf(false) }
    LaunchedEffect(configured, route, chatState) {
        if (opened || !configured || route == Route.Chat && (chatState == ChatState.LOADING || chatState == ChatState.NOT_PAIRED)) return@LaunchedEffect
        opened = true
        if (route == Route.Chat && noChat && graph.chat.run { messages.isEmpty() && entries.isEmpty() && draft.isEmpty() && attached.isEmpty() }) navigate(Route.Inbox)
    }
    // Draws the screen of any route, not only of the app's own: two can stand side by side.
    val screen: @Composable (Route) -> Unit = { shown ->
        when (shown) {
            Route.Chat -> ChatScreen(graph, place, openCard = { navigate(Route.Surface(it, Route.Chat)) }, openCards = { navigate(Route.Inbox) }, openSettings = { navigate(Route.Settings) }, openEarlier = { navigate(Route.Earlier(it)) })
            // Beside the chat a card covers nothing but this list, so Back leads to the chat when the tablet is held upright.
            Route.Inbox -> InboxScreen(graph) { navigate(if (route == Route.Chat && it is Route.Surface) it.copy(from = Route.Chat) else it) }
            Route.Updates -> if (LocalHead.current != Head.BESIDE) UpdatesScreen(graph, updatesPlace, (route as? Route.Report)?.id, openCards = { navigate(Route.Inbox) }) { navigate(Route.Report(it)) }
                else NothingChosen("Choose an update to read it here.".takeIf { chatState.open })
            is Route.Report -> key(shown.id) {
                val byList = atUpdates && listBeside && chat
                ReportScreen(graph, shown.id, byList, { navigate(if (byList) Route.Chat else shown.from) }, openCards = { navigate(Route.Inbox) }) { about -> graph.chat.about = about; place.write = true; if (!bothFit || byList) navigate(Route.Chat) }
            }
            Route.Settings -> SettingsScreen(graph, onDisconnect = { configured = false; navigate(Route.Chat) }, chat) { navigate(if (there == Route.Chat) home else there) }
            is Route.Earlier -> if (shown.session == null && LocalHead.current != Head.BESIDE) EarlierScreen(graph, earlierPlace, (route as? Route.Earlier)?.session, { navigate(Route.Chat) }, openCards = { navigate(Route.Inbox) }) { navigate(Route.Earlier(it)) }
                else ConversationScreen(graph, shown.session, earlierPlace, { navigate(Route.Earlier()) }, openCards = { navigate(Route.Inbox) }) { navigate(Route.Surface(it, shown)) }
            is Route.Surface -> key(shown.id) { SurfaceScreen(graph, shown.id) { navigate(shown.from) } }
        }
    }
    NousThemed(t) {
        CompositionLocalProvider(LocalOpenSettings provides { navigate(Route.Settings) }, LocalOpenPairing provides openPairing, LocalOpenUpdate provides { navigate(Route.Report(it, route as? Route.Earlier ?: Route.Chat)) }, LocalZone provides zone) {
            // Before the screens: what these have open goes first.
            val bothShown = route == Route.Inbox && chat && bothFit   // the cards beside the chat: Back leaves the app
            BackHandler(enabled = configured && !pairing && route !is Route.Opened && route != home && !bothShown) { navigate(home) }
            // On a phone from a conversation to their list, and from there to the chat.
            BackHandler(enabled = configured && !pairing && route is Route.Earlier) { navigate(if ((route as? Route.Earlier)?.session == null || listBeside) Route.Chat else Route.Earlier()) }
            AppShell(graph, route, alone = pairing || !configured, chat, navigate, rememberLive(graph), there) { shown ->
                if (pairing) PairScreen(graph, onBack = { pairing = false }) { pairing = false; configured = true }
                else if (!configured) ConnectScreen(graph, onBack = graph.people?.let { p -> { p.cancelAdding() }.takeIf { p.adding === graph } }) { navigate(Route.Chat); openPairing() }
                else screen(shown)
            }
            AwakeForSound(graph)
            AskWhere(graph)
            graph.viewing?.let { Viewer(graph, it) }
            graph.watching?.let { WebVideo(graph, it) }
            graph.page?.let { PageScreen(graph, it) }
            graph.seeing?.let { SeenViewer(graph, it) }
        }
    }
}

/** A refused action's sentence and, when pairing is the remedy, the way to it. */
@Composable
fun ActionError(message: String, refusal: Refusal?) {
    val t = LocalNousTheme.current
    Text(message, style = NousType.small, color = t.crit)
    if (refusal != null) NousButton(onClick = LocalOpenPairing.current) { Text("Pair this device") }
}

/** Material's default field colours are for ITS scheme; on the Nous ground the typed text was near-invisible. */
@Composable
fun fieldColors(): androidx.compose.material3.TextFieldColors {
    val t = LocalNousTheme.current
    return androidx.compose.material3.OutlinedTextFieldDefaults.colors(
        focusedTextColor = t.text, unfocusedTextColor = t.text, disabledTextColor = t.muted,
        cursorColor = t.accent,
        focusedBorderColor = t.accent, unfocusedBorderColor = t.field,
        focusedLabelColor = t.accent, unfocusedLabelColor = t.muted,
        focusedPlaceholderColor = t.muted, unfocusedPlaceholderColor = t.muted,
        focusedContainerColor = t.surface, unfocusedContainerColor = t.surface,
    )
}
