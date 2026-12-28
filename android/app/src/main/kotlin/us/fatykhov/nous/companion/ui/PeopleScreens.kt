package us.fatykhov.nous.companion.ui

import android.app.Activity
import android.app.KeyguardManager
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.withResumed
import us.fatykhov.nous.companion.core.PairingLink
import us.fatykhov.nous.companion.core.PersonName
import us.fatykhov.nous.companion.data.AppGraph
import us.fatykhov.nous.companion.data.People

/** The app of the person on the screen. Nothing of one lives on in that of the next: each begins with screens of its own. */
@Composable
fun CompanionRoot(people: People, route: Route, navigate: (Route) -> Unit) {
    val graph = people.shown
    key(graph.home.id) {
        val link = people.link
        if (link != null) Alone(graph) { LinkScreen(people, graph, link) }
        else if (people.sharing) Alone(graph) { ShareScreen(people, graph) }
        else if (graph.locked) Alone(graph) { LockScreen(people, graph) }
        else CompanionApp(graph, route, navigate)
    }
    people.parting?.let { sentence -> NousThemed(themeOf(graph)) { Told("Look in the dashboard", sentence) { people.partingRead() } } }
}

@Composable
private fun themeOf(graph: AppGraph) = if (graph.settings.appearance.dark ?: isSystemInDarkTheme()) Themes.night else Themes.day

/** A screen without the bars that lead elsewhere. */
@Composable
private fun Alone(graph: AppGraph, content: @Composable () -> Unit) = NousThemed(themeOf(graph)) {
    Box(Modifier.fillMaxSize().background(LocalNousTheme.current.bg)) { content() }
}

/** The first letters of a name. Always beside the name or spoken with it, so that it needs no explaining. */
@Composable
internal fun PersonSign(name: String, ground: Color, ink: Color, modifier: Modifier = Modifier) {
    val size = 36.dp * LocalDensity.current.fontScale.coerceIn(1f, 1.5f)
    Box(modifier.size(size).background(ground, CircleShape).clearAndSetSemantics { }, Alignment.Center) {
        Text(PersonName.initials(name), style = NousType.pill, color = ink, maxLines = 1, softWrap = false)
    }
}

/** At the top of the chat, while there is more than one person: who it is, and the way to the others. */
@Composable
internal fun personButton(graph: AppGraph): (@Composable () -> Unit)? {
    val people = graph.people ?: return null
    if (people.connected.size < 2) return null
    return {
        val t = LocalNousTheme.current
        val inBar = LocalHead.current == Head.BAR
        var open by remember { mutableStateOf(false) }
        val name = people.nameOf(graph)
        Box {
            Box(
                Modifier.clip(CircleShape).clickable(role = Role.Button) { open = true }.widthIn(min = Dimens.touch).heightIn(min = Dimens.touch).semantics { contentDescription = "$name. Change person" },
                Alignment.Center,
            ) { PersonSign(name, if (inBar) t.barSoft else t.mine, if (inBar) t.bar else t.text) }
            DropdownMenu(open, { open = false }, containerColor = t.surface, shape = RoundedCornerShape(Dimens.card), border = if (t.light) null else BorderStroke(1.dp, t.border)) {
                PersonRows(people, graph) { open = false }
                Hairline(Modifier.padding(horizontal = 16.dp))
                PlainRow("Add a person") { open = false; people.add() }
            }
        }
    }
}

/** Everybody on this device. The one on the screen is marked in words. */
@Composable
private fun PersonRows(people: People, graph: AppGraph, those: List<AppGraph> = people.connected, choose: ((AppGraph) -> Unit)? = null, chosen: () -> Unit = {}) {
    val t = LocalNousTheme.current
    for (one in those) key(one.home.id) {
        val name = people.nameOf(one); val here = one === graph
        Row(
            Modifier.fillMaxWidth().clickable(role = Role.Button) { chosen(); if (choose != null) choose(one) else if (!here) people.show(one) }.heightIn(min = 56.dp).padding(horizontal = 16.dp, vertical = 8.dp).semantics(mergeDescendants = true) { if (choose == null) selected = here },
            Arrangement.spacedBy(12.dp), Alignment.CenterVertically,
        ) {
            PersonSign(name, t.mine, t.text)
            Column(Modifier.widthIn(max = NO_END)) {
                Text(name, style = NousType.row, color = t.text, maxLines = 2, overflow = TextOverflow.Ellipsis)
                if (here && choose == null) Text("On the screen now", style = NousType.small, color = t.muted)
            }
        }
    }
}

@Composable
private fun PlainRow(words: String, onClick: () -> Unit) = Box(
    Modifier.fillMaxWidth().clickable(role = Role.Button, onClick = onClick).heightIn(min = Dimens.touch).padding(horizontal = 16.dp, vertical = 12.dp), Alignment.CenterStart,
) { Text(words, style = NousType.row, color = LocalNousTheme.current.text) }

/** In Settings. While one person is here there is no list, only the way to add another. */
@Composable
internal fun PeopleGroup(graph: AppGraph) {
    val people = graph.people ?: return
    val several = people.connected.size > 1
    val called = graph.settings.personName
    var naming by rememberSaveable { mutableStateOf(false) }
    GroupHeading("People", Modifier.padding(top = 12.dp))
    NousCard(padding = PaddingValues(vertical = 4.dp), gap = 0.dp) {
        if (several) { PersonRows(people, graph) { }; Hairline(Modifier.padding(horizontal = 16.dp)) }
        if (several || called != null) {
            PlainRow("Change your name") { naming = true }
            Hairline(Modifier.padding(horizontal = 16.dp))
        }
        AskForLock(graph)
        Hairline(Modifier.padding(horizontal = 16.dp))
        PlainRow("Add a person") { people.add() }
    }
    if (naming) NameDialog(people.nameOf(graph), { naming = false }) { graph.settings.personName = it; naming = false }
}

@Composable
private fun NameDialog(now: String, close: () -> Unit, keep: (String?) -> Unit) {
    val t = LocalNousTheme.current
    var name by rememberSaveable { mutableStateOf(now) }
    AlertDialog(
        onDismissRequest = close,
        title = { Text("Your name", style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() }) },
        text = { LabelledField("Name", name, { name = it.take(PersonName.MOST) }, hint = "Only this device uses it.") },
        confirmButton = { NousButton(onClick = { keep(PersonName.of(name)) }, enabled = PersonName.of(name) != null, kind = ButtonKind.Primary) { Text("Save") } },
        dismissButton = { NousButton(onClick = close, kind = ButtonKind.Borderless) { Text("Cancel") } },
        containerColor = t.surface, shape = RoundedCornerShape(Dimens.card),
    )
}

/** Switching it needs the screen lock itself: so it is known to work, and nobody else switches it off. */
@Composable
private fun AskForLock(graph: AppGraph) {
    val t = LocalNousTheme.current
    val on = graph.settings.askLock
    val lock = rememberScreenLock { graph.askLock(!on) }
    Row(
        Modifier.fillMaxWidth().toggleable(on, role = Role.Switch) { lock.ask("Nous", if (on) "To switch off the question for the screen lock" else "To switch on the question for the screen lock") }.padding(horizontal = 16.dp, vertical = 12.dp),
        Arrangement.spacedBy(16.dp), Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f)) {
            Text("Ask for the screen lock", style = NousType.row, color = t.text)
            Text("Fingerprint, face or PIN, before the app shows your chat and cards. Notifications then say nothing about their content.", style = NousType.small, color = t.muted)
            if (lock.missing) Text(NO_LOCK, style = NousType.small, color = t.crit, modifier = Modifier.padding(top = 4.dp))
        }
        Switch(on, onCheckedChange = null)
    }
}

private const val NO_LOCK = "This device has no screen lock. Set one up in Android's settings first."

/** Android's own question for fingerprint, face, PIN, pattern or password. */
private class ScreenLock(private val manager: KeyguardManager, private val open: (android.content.Intent) -> Unit) {
    var missing by mutableStateOf(false); private set
    fun ask(title: String, why: String) {
        // Deprecated for a library that would only wrap it. It works on every Android this app runs on, and needs no permission.
        @Suppress("DEPRECATION") val page = manager.createConfirmDeviceCredentialIntent(title, why)
        missing = page == null
        if (page != null) open(page)
    }
}

@Composable
private fun rememberScreenLock(done: () -> Unit): ScreenLock {
    val context = LocalContext.current
    val launcher = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { if (it.resultCode == Activity.RESULT_OK) done() }
    return remember(context) { ScreenLock(context.getSystemService(KeyguardManager::class.java), launcher::launch) }
}

/** In place of everything of a person who wants it so. Android's question comes by itself, once. */
@Composable
private fun LockScreen(people: People, graph: AppGraph) {
    val t = LocalNousTheme.current
    val name = people.nameOf(graph)
    val lock = rememberScreenLock { graph.unlock() }
    val ask = { lock.ask(name, "Unlock to see your chat and cards") }
    var asked by rememberSaveable { mutableStateOf(false) }
    val life = LocalLifecycleOwner.current
    LaunchedEffect(Unit) { life.lifecycle.withResumed { if (!asked) { asked = true; ask() } } }
    Column(Modifier.fillMaxSize()) {
        TopBar("Nous")
        Page(gap = 20.dp) {
            Opening(name, "Unlock with the screen lock of this device.")
            if (lock.missing) Text(NO_LOCK, style = NousType.body, color = t.crit)
            NousButton(onClick = ask, modifier = Modifier.fillMaxWidth(), kind = ButtonKind.Primary) { Text("Unlock") }
            val others = people.connected.filter { it !== graph }
            if (others.isNotEmpty()) {
                GroupHeading("Change person", Modifier.padding(top = 12.dp))
                NousCard(padding = PaddingValues(vertical = 4.dp), gap = 0.dp) { PersonRows(people, graph, others) }
            }
        }
    }
}

/** What another app shares begins to go to a Nous as soon as it is in the message field, so it is asked first whose. */
@Composable
private fun ShareScreen(people: People, graph: AppGraph) {
    BackHandler { people.shareNot() }
    Column(Modifier.fillMaxSize()) {
        TopBar("Nous")
        Page(gap = 20.dp) {
            Opening("Who is this for?", "It goes into that person's message field. Nothing is sent as a message before Send.")
            NousCard(padding = PaddingValues(vertical = 4.dp), gap = 0.dp) { PersonRows(people, graph, choose = people::shareWith) }
            NousButton(onClick = people::shareNot, modifier = Modifier.fillMaxWidth(), kind = ButtonKind.Borderless) { Text("Not now") }
        }
    }
}

/** What a pressed link asks for. Any page can hold one, so the whole name of the computer stands here, and nothing was asked there yet. */
@Composable
private fun LinkScreen(people: People, graph: AppGraph, link: PairingLink) {
    val t = LocalNousTheme.current
    val connecting = rememberConnecting(graph)
    val work = graph.pairing.state
    val busy = connecting.busy || work.busy
    val paired = rememberPaired(graph) != null
    LaunchedEffect(paired) { if (paired) people.linkDone() }
    BackHandler { if (!busy) people.linkRefused() }
    Column(Modifier.fillMaxSize()) {
        TopBar("Nous")
        Page(gap = 20.dp) {
            Opening(if (link.name != null) "Connect as ${link.name}?" else "Connect this device?", "This device will show the cards and the chat of the Nous at this address:")
            NousCard(padding = PaddingValues(horizontal = 16.dp, vertical = 12.dp)) { Text(link.address.removePrefix("https://"), style = NousType.cardTitle, color = t.text) }
            Text("Go on only if you know this address and asked for the link yourself.", style = NousType.body, color = t.text)
            people.sameAddress(graph, link.address)?.let { Text("${people.nameOf(it)} is connected to this address already. If that is you, you need nothing more.", style = NousType.body, color = t.warn) }
            Column {
                Trouble(connecting, if (work.isError) work.note else "")
                NousButton(
                    onClick = { graph.pairing.clearNote(); connecting.connect(link.address, graph.settings.deviceName) { graph.pairing.pair(link.code, link.name) } },
                    modifier = Modifier.fillMaxWidth(), busy = busy, kind = ButtonKind.Primary,
                ) { Text(if (busy) "Connecting…" else "Connect") }
                NousButton(onClick = people::linkRefused, modifier = Modifier.fillMaxWidth().padding(top = 8.dp), enabled = !busy, kind = ButtonKind.Borderless) { Text("Not now") }
            }
        }
    }
}

/** Something the person has to know, with nothing to choose. */
@Composable
private fun Told(title: String, text: String, read: () -> Unit) {
    val t = LocalNousTheme.current
    AlertDialog(
        onDismissRequest = read,
        title = { Text(title, style = NousType.cardTitle, color = t.text, modifier = Modifier.semantics { heading() }) },
        text = { Text(text, style = NousType.body, color = t.text) },
        confirmButton = { NousButton(onClick = read, kind = ButtonKind.Primary) { Text("OK") } },
        containerColor = t.surface, shape = RoundedCornerShape(Dimens.card),
    )
}
