package us.fatykhov.nous.companion

import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import us.fatykhov.nous.companion.core.PairingLink
import us.fatykhov.nous.companion.data.Endpoints
import us.fatykhov.nous.companion.data.Home
import us.fatykhov.nous.companion.ui.CompanionRoot
import us.fatykhov.nous.companion.ui.Route

class MainActivity : ComponentActivity() {
    /** Where the person was, by their id: the next one begins at the chat. */
    private var at by mutableStateOf<Pair<String, Route>>("" to Route.Chat)
    private val people get() = (application as NousApp).people
    private var route: Route
        get() = at.let { (who, where) -> if (who == people.shown.home.id) where else Route.Chat }
        set(v) { at = people.shown.home.id to v }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // The navy bar lies under the status bar by day and in the dark, so its icons are always light. Below, they follow the page.
        drawToTheEdges()
        // A rebuilt screen shows what was open. The intent is still the one that started the app and may name another card.
        // A video of another site is asked for only after a press, so neither a new screen nor a rebuilt one goes on with it.
        people.shown.watching = null
        route = if (savedInstanceState == null) routeFor(intent, Route.Inbox)
            else if (savedInstanceState.getString("person") != people.shown.home.id) Route.Chat else routeOf(savedInstanceState.getString("route"), savedInstanceState.getString("from"))
        if (savedInstanceState == null && isNewShare(intent)) people.share(intent)
        setContent {
            LaunchedEffect(people.shown.settings.appearance) { drawToTheEdges() }
            val hidden = people.shown.settings.askLock
            LaunchedEffect(hidden) { hideFromRecents(hidden) }
            CompanionRoot(people, route) { route = it }
        }
    }

    /** The list of recent apps shows no picture of what stands behind the screen lock. Before Android 13 that also ends screenshots. */
    private fun hideFromRecents(hidden: Boolean) {
        if (Build.VERSION.SDK_INT >= 33) setRecentsScreenshotEnabled(!hidden)
        else window.setFlags(if (hidden) WindowManager.LayoutParams.FLAG_SECURE else 0, WindowManager.LayoutParams.FLAG_SECURE)
    }

    /** Asked again by itself when the device turns dark or light, and by us after a choice in Settings. The two colours, the library's own, show only before Android 10. */
    private fun drawToTheEdges() = enableEdgeToEdge(
        statusBarStyle = SystemBarStyle.dark(Color.TRANSPARENT),
        navigationBarStyle = SystemBarStyle.auto(Color.argb(0xe6, 0xff, 0xff, 0xff), Color.argb(0x80, 0x1b, 0x1b, 0x1b)) { device ->
            (application as NousApp).graph.settings.appearance.dark ?: (device.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK == Configuration.UI_MODE_NIGHT_YES)
        },
    )

    /** Registers for push on every return. The permission dialog is an activity of its own, so its answer reaches Nous here. */
    override fun onResume() {
        super.onResume()
        for (g in people.connected) if (!g.pairing.state.busy) g.push.registerIfPossible()   // must not put back the row a running Disconnect deletes
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        // It does not cover what the intent brings.
        people.shown.run { if (isShare(intent) || intent.data != null) { watching = null; reading = null; page = null } }
        // Back from the card leads to the chat only if that, or a card opened from it, is what the card now covers.
        route = routeFor(intent, when (val r = route) { Route.Chat -> r; is Route.Opened -> r.from; else -> Route.Inbox })
        if (isNewShare(intent)) people.share(intent)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putString("person", people.shown.home.id)
        outState.putString("route", nameOf(route))
        (route as? Route.Opened)?.let { outState.putString("from", nameOf(it.from)) }
    }

    /** A link of any page. It only leads to a question. */
    private fun connect(link: Uri) {
        val address = link.getQueryParameter("a").orEmpty().let { if (Endpoints.namesSomebody(it)) "" else Endpoints.address(it) }
        val asked = PairingLink.of(address, Endpoints.of(address), link.getQueryParameter("c"), link.getQueryParameter("n"), people.shown.debuggable)
        if (asked != null) people.asked(asked) else Toast.makeText(this, "This link is not complete. Show a new one in the dashboard.", Toast.LENGTH_LONG).show()
    }

    private fun nameOf(route: Route): String = when (route) {
        Route.Chat -> "chat"
        Route.Updates -> "updates"
        is Route.Report -> "u:${route.id}"
        Route.Inbox -> "inbox"
        Route.Settings -> "settings"
        is Route.Surface -> "s:${route.id}"
        is Route.Earlier -> "e:${route.session.orEmpty()}"
    }

    private fun routeOf(saved: String?, from: String? = null): Route = when {
        saved == "inbox" -> Route.Inbox
        saved == "updates" -> Route.Updates
        saved != null && saved.startsWith("u:") -> Route.Report(saved.removePrefix("u:").toLong(), routeOf(from))
        saved == "settings" -> Route.Settings
        saved != null && saved.startsWith("e:") -> Route.Earlier(saved.removePrefix("e:").ifEmpty { null })
        saved != null && saved.startsWith("s:") -> Route.Surface(saved.removePrefix("s:"), routeOf(from))
        else -> Route.Chat
    }

    /** A notification tap carries `nouscompanion://s/<id>` for a card, `nouscompanion://u/<id>` for an update, `nouscompanion://u` for their list and `nouscompanion://c/<id>` for a reply in the chat. */
    private fun routeFor(intent: Intent?, behind: Route): Route {
        if (isShare(intent)) return Route.Chat
        val data = intent?.data ?: return route
        if (data.scheme != "nouscompanion" || data.isOpaque) return route   // an opaque one has no parts to ask for
        if (data.host == "connect") {
            // From the list of recent apps the old one comes again.
            if (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY == 0) connect(data)
            return route
        }
        // The notification of another person leads to them, and one of somebody who is not here any more to nobody.
        val whose = people.find(data.getQueryParameter(Home.PERSON))?.takeIf { it.settings.configured } ?: return route
        val from = if (whose === people.shown) behind else Route.Inbox   // the way back is not through what another person had open
        people.show(whose)
        if (data.scheme == "nouscompanion" && data.host == "s") {
            val id = data.pathSegments.firstOrNull() ?: return Route.Inbox
            return Route.Surface(id, from)
        }
        if (data.scheme == "nouscompanion" && data.host == "u") {
            val id = data.pathSegments.firstOrNull()?.toLongOrNull() ?: return Route.Updates
            return Route.Report(id, if (from == Route.Chat) from else Route.Updates)
        }
        if (data.scheme == "nouscompanion" && data.host == "c") {
            // Nothing that covers the chat stays over it.
            whose.run { tapped(data.pathSegments.firstOrNull()?.toLongOrNull()); details = null; seeing = null; reading = null; view(null) }
            return Route.Chat
        }
        return route
    }
}
