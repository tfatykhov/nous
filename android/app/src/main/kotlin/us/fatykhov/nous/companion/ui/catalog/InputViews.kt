package us.fatykhov.nous.companion.ui.catalog

import android.app.DatePickerDialog
import android.app.TimePickerDialog
import android.content.Context
import android.view.ContextThemeWrapper
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Checkbox
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Slider
import androidx.compose.material3.SliderDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.semantics.toggleableState
import androidx.compose.ui.state.ToggleableState
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import java.util.Calendar
import java.util.Locale
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.R
import us.fatykhov.nous.companion.core.Functions
import us.fatykhov.nous.companion.core.Inputs
import us.fatykhov.nous.companion.core.Node
import us.fatykhov.nous.companion.ui.ButtonKind
import us.fatykhov.nous.companion.ui.Dimens
import us.fatykhov.nous.companion.ui.EvenRow
import us.fatykhov.nous.companion.ui.FieldName
import us.fatykhov.nous.companion.ui.LocalNousTheme
import us.fatykhov.nous.companion.ui.LocalSurfaceHost
import us.fatykhov.nous.companion.ui.NousButton
import us.fatykhov.nous.companion.ui.NousField
import us.fatykhov.nous.companion.ui.NousType
import us.fatykhov.nous.companion.ui.Render
import us.fatykhov.nous.companion.ui.Themes
import us.fatykhov.nous.companion.ui.str

@Composable
private fun Failures(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    for (f in host.functions.runChecks(node.props["checks"] as? JsonArray, host.ctx(node.scope)))
        Text(f.message ?: "Invalid.", style = NousType.small, color = t.crit, modifier = Modifier.testTag("check-failure"))
}

// -------------------------------------------------------------- TextField

@Composable
fun TextFieldView(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val variant = node.props.str("variant") ?: "shortText"
    val label = host.text(node.props["label"], node.scope)
    val placeholder = host.text(node.props["placeholder"], node.scope)
    val bound = Inputs.boundPath(node.props, node.scope) != null
    // The model is the source of truth; the field re-reads it on every store change.
    val current = Inputs.textValue(Inputs.read(host.store, host.functions, host.surfaceId, node.props, node.scope))
    Column(verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.fillMaxWidth()) {
        NousField(
            value = current,
            onValueChange = { v -> Inputs.write(host.store, host.surfaceId, node.props, node.scope, JsonPrimitive(v)) },
            // With typed text there is no name here: TalkBack would step through the name instead of the text, and nobody could
            // correct a word letter by letter. A password is never read out, so its field keeps the name.
            modifier = Modifier.fillMaxWidth().testTag("textfield:${node.componentId}")
                .semantics { if (current.isEmpty() || variant == "obscured") contentDescription = label },
            readOnly = !bound,
            placeholder = placeholder,
            singleLine = variant != "longText",
            minLines = if (variant == "longText") 3 else 1,
            visual = if (variant == "obscured") PasswordVisualTransformation() else VisualTransformation.None,
            keyboard = KeyboardOptions(keyboardType = when (variant) { "number" -> KeyboardType.Number; "obscured" -> KeyboardType.Password; else -> KeyboardType.Text }),
            above = { FieldName(label) },
        )
        Failures(node)
    }
}

// --------------------------------------------------- CheckBox, ChoicePicker

/** One thing to tick, or one of several. The whole row is pressed, and is one stop for a screen reader. */
@Composable
internal fun Choice(label: String, on: Boolean, single: Boolean, modifier: Modifier = Modifier, enabled: Boolean = true, choose: (Boolean) -> Unit) {
    val press = if (single) Modifier.selectable(on, enabled, Role.RadioButton) { choose(true) } else Modifier.toggleable(on, enabled, Role.Checkbox, onValueChange = choose)
    Row(modifier.fillMaxWidth().then(press).heightIn(min = Dimens.touch).padding(vertical = 8.dp), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(12.dp)) {
        // Material lets the colours glide. A new look comes at once.
        key(LocalNousTheme.current) { if (single) RadioButton(selected = on, onClick = null) else Checkbox(checked = on, onCheckedChange = null) }
        Text(label, style = NousType.body, color = LocalNousTheme.current.text)
    }
}

@Composable
fun CheckBoxView(node: Node.Render) {
    val host = LocalSurfaceHost.current
    val checked = Inputs.checkValue(Inputs.read(host.store, host.functions, host.surfaceId, node.props, node.scope))
    val label = host.text(node.props["label"], node.scope)
    Column(modifier = Modifier.fillMaxWidth()) {
        Choice(label, checked, single = false, Modifier.testTag("checkbox:${node.componentId}").semantics { contentDescription = label }) { v ->
            Inputs.write(host.store, host.surfaceId, node.props, node.scope, JsonPrimitive(v))
        }
        Failures(node)
    }
}

@Composable
fun ChoicePickerView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val multiple = node.props.str("variant") == "multipleSelection"
    val chips = node.props.str("displayStyle") == "chips"
    val filterable = (node.props["filterable"] as? JsonPrimitive)?.content == "true"
    var filter by rememberSaveable { mutableStateOf("") }
    val options = Inputs.options(node.props, host.functions, host.ctx(node.scope))
    val visible = Inputs.filtered(options, filter, filterable)
    val selected = Inputs.selected(Inputs.read(host.store, host.functions, host.surfaceId, node.props, node.scope))
    fun choose(value: String, checked: Boolean) {
        val next = Inputs.choose(selected, value, checked, multiple)
        Inputs.write(host.store, host.surfaceId, node.props, node.scope, JsonArray(next.map { JsonPrimitive(it) }))
    }
    Column(verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.fillMaxWidth()) {
        FieldName(host.text(node.props["label"], node.scope))
        if (filterable) NousField(filter, { filter = it }, Modifier.fillMaxWidth(), placeholder = "Filter options")
        if (chips) FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            for (o in visible) {
                val on = o.value in selected
                NousButton(
                    onClick = { choose(o.value, !on) }, kind = if (on) ButtonKind.Chosen else ButtonKind.Default, contentPadding = PaddingValues(horizontal = 16.dp, vertical = 14.dp),
                    modifier = Modifier.testTag("option:${o.value}").semantics { if (multiple) { role = Role.Checkbox; toggleableState = ToggleableState(on) } else { role = Role.RadioButton; this.selected = on } },
                ) { Text(o.label) }
            }
        } else for (o in visible) Choice(o.label, o.value in selected, single = !multiple, Modifier.testTag("option:${o.value}")) { choose(o.value, it) }
        if (visible.isEmpty()) Text("No matching options.", style = NousType.small, color = t.muted)
        Failures(node)
    }
}

// ----------------------------------------------------------------- Slider

@Composable
fun SliderView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val spec = Inputs.sliderSpec(node.props)
    val value = Inputs.sliderValue(Inputs.read(host.store, host.functions, host.surfaceId, node.props, node.scope), spec)
    val label = host.text(node.props["label"], node.scope)
    Column(verticalArrangement = Arrangement.spacedBy(2.dp), modifier = Modifier.fillMaxWidth()) {
        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Box(Modifier.weight(1f)) { FieldName(label) }
            Text(Functions.jsNumber(value), style = NousType.rowValue, color = t.text)
        }
        Slider(
            value = value.toFloat(), valueRange = spec.min.toFloat()..spec.max.toFloat(),
            onValueChange = { v -> Inputs.write(host.store, host.surfaceId, node.props, node.scope, JsonPrimitive(Inputs.sliderSnap(v.toDouble(), spec))) },
            colors = SliderDefaults.colors(thumbColor = t.accent, activeTrackColor = t.accent, inactiveTrackColor = t.border),
            modifier = Modifier.testTag("slider:${node.componentId}").semantics { contentDescription = label },
        )
        Failures(node)
    }
}

// ---------------------------------------------------------- DateTimeInput

@Composable
fun DateTimeInputView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val ctx = LocalContext.current
    val kind = Inputs.dateKind(node.props)
    val raw = Inputs.textValue(Inputs.read(host.store, host.functions, host.surfaceId, node.props, node.scope))
    val shown = Inputs.normalizeForControl(raw, kind)
    val label = host.text(node.props["label"], node.scope)
    val text = shown.ifEmpty { when (kind) { Inputs.DateKind.DATE -> "Pick a date"; Inputs.DateKind.TIME -> "Pick a time"; Inputs.DateKind.DATETIME -> "Pick date & time" } }
    fun write(v: String) = Inputs.write(host.store, host.surfaceId, node.props, node.scope, JsonPrimitive(v))
    fun pickTime(then: (String) -> Unit) {
        val c = Calendar.getInstance()
        TimePickerDialog(themed(ctx), { _, h, m -> then("%02d:%02d".format(h, m)) }, c.get(Calendar.HOUR_OF_DAY), c.get(Calendar.MINUTE), true).show()
    }
    Column(verticalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.fillMaxWidth()) {
        FieldName(label)
        PickBox(label, text, shown.isEmpty(), Modifier.testTag("datetime:${node.componentId}")) {
            when (kind) {
                Inputs.DateKind.DATE -> pickDate(ctx) { write(it) }
                Inputs.DateKind.TIME -> pickTime { write(it) }
                Inputs.DateKind.DATETIME -> pickDate(ctx) { d -> pickTime { tm -> write("${d}T$tm") } }
            }
        }
        Failures(node)
    }
}

/** Looks like a field, and a press opens Android's own page to pick from. [empty]: [text] says what to do, and is no value. */
@Composable
internal fun PickBox(label: String, text: String, empty: Boolean, modifier: Modifier = Modifier, wrong: Boolean = false, enabled: Boolean = true, pick: () -> Unit) {
    val t = LocalNousTheme.current
    Text(text, style = NousType.body, color = if (empty) t.muted else t.text,
        modifier = modifier.semantics { if (label.isNotEmpty()) contentDescription = "$label, $text" }
            .fillMaxWidth().clip(RoundedCornerShape(Dimens.tile)).background(t.surface).border(if (wrong) 2.dp else 1.dp, if (wrong) t.crit else t.field, RoundedCornerShape(Dimens.tile))
            .clickable(enabled, role = Role.Button, onClick = pick).heightIn(min = Dimens.touch).padding(horizontal = 14.dp, vertical = 12.dp))
}

/** The screen stays when dark is switched on or off, and its own theme with it. A new one is dark when the phone is dark. */
private fun themed(ctx: Context) = ContextThemeWrapper(ctx, R.style.Theme_NousCompanion)

/** Begins at today. Gives YYYY-MM-DD. */
internal fun pickDate(ctx: Context, then: (String) -> Unit) {
    val c = Calendar.getInstance()
    DatePickerDialog(themed(ctx), { _, y, m, d -> then("%04d-%02d-%02d".format(Locale.ROOT, y, m + 1, d)) }, c.get(Calendar.YEAR), c.get(Calendar.MONTH), c.get(Calendar.DAY_OF_MONTH)).show()
}

// ------------------------------------------------------------------ Modal

@Composable
fun ModalView(node: Node.Render) {
    val t = LocalNousTheme.current
    var open by remember { mutableStateOf(false) }   // open state is renderer-local: Modal has no bound value
    // Without words of its own, TalkBack skips a box that holds only a button. That button takes the tap itself, so nothing else would open the dialog.
    Box(modifier = Modifier.testTag("modal-trigger:${node.componentId}").clickable { open = true }.heightIn(min = Dimens.touch).semantics { contentDescription = "Show details" }, contentAlignment = Alignment.CenterStart) {
        node.props.str("trigger")?.let { Render(it, node.scope, node.depth, node.ancestors) }
    }
    // A window of its own, with the ground of a card.
    if (open) Dialog(onDismissRequest = { open = false }) { CompositionLocalProvider(LocalNousTheme provides if (t.light) Themes.day else Themes.night) {
        Column(Modifier.semantics { testTagsAsResourceId = true }.background(t.surface, RoundedCornerShape(Dimens.card)).border(1.dp, t.border, RoundedCornerShape(Dimens.card)).padding(16.dp).verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(12.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) { NousButton(onClick = { open = false }, kind = ButtonKind.Borderless) { Text("Close") } }
            node.props.str("content")?.let { Render(it, node.scope, node.depth, node.ancestors) }
        }
    } }
}

// ------------------------------------------------------------------- Tabs

@Composable
fun TabsView(node: Node.Render) {
    val host = LocalSurfaceHost.current; val t = LocalNousTheme.current
    val tabs = Inputs.tabs(node.props, host.functions, host.ctx(node.scope))
    if (tabs.isEmpty()) return
    var requested by rememberSaveable { mutableIntStateOf(0) }
    val active = Inputs.activeTab(requested, tabs.size)
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        EvenRow(Modifier.fillMaxWidth().background(t.surfaceHover, RoundedCornerShape(24.dp))) {
            tabs.forEachIndexed { i, tab ->
                val on = i == active
                NousButton(
                    onClick = { requested = i }, kind = if (on) ButtonKind.Chosen else ButtonKind.Borderless, contentPadding = PaddingValues(horizontal = 14.dp, vertical = 14.dp),
                    modifier = Modifier.testTag("tab:$i").semantics { role = Role.Tab; selected = on },
                ) { Text(tab.title) }
            }
        }
        // Only the ACTIVE panel is composed: an inactive subtree would run its bindings invisibly.
        tabs[active].child?.let { Render(it, node.scope, node.depth, node.ancestors) }
    }
}
