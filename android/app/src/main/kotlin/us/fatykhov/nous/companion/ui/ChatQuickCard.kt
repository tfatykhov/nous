package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.relocation.BringIntoViewRequester
import androidx.compose.foundation.relocation.bringIntoViewRequester
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.core.CardForm
import us.fatykhov.nous.companion.core.Chat
import us.fatykhov.nous.companion.core.ChatState
import us.fatykhov.nous.companion.core.QuickCard
import us.fatykhov.nous.companion.core.stringOrNull
import us.fatykhov.nous.companion.ui.catalog.Choice
import us.fatykhov.nous.companion.ui.catalog.MOVED
import us.fatykhov.nous.companion.ui.catalog.PickBox
import us.fatykhov.nous.companion.ui.catalog.Steady
import us.fatykhov.nous.companion.ui.catalog.pickDate

/** A small question in the reply [message]. All its words are shown as they are: no Markdown, no links. */
@Composable
internal fun ReplyCard(card: QuickCard, message: Long, place: ChatPlace, chat: () -> Chat) = key(card.id) {
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    // Looked at again each minute: a wait does not go on while the device sleeps.
    if (card.open(now)) LaunchedEffect(card.openUntil) { while (now < card.openUntil) { delay((card.openUntil - now).coerceAtMost(60_000)); now = System.currentTimeMillis() } }
    val open = card.open(now); val height = remember { intArrayOf(0) }
    // One that ends while the reader has scrolled up stays as high as it was, like the cards from Cards: nothing below jumps under the finger.
    val least = remember(open) { if (place.following) 0 else height[0] }
    Box(Modifier.heightIn(min = with(LocalDensity.current) { least.toDp() }).onSizeChanged { height[0] = it.height }, propagateMinConstraints = true) {
        when {
            open -> OpenCard(card, message, chat)
            card.state == "answered" -> QuietCard(card.title, card.answer?.let { "Answered: $it" } ?: "Answered")
            else -> QuietCard(card.title, "No longer open")
        }
    }
}

@Composable
private fun OpenCard(card: QuickCard, message: Long, chat: () -> Chat) {
    val t = LocalNousTheme.current; val list = LocalCardList.current
    val form = rememberShown(chat, card) { chat().form(card) }
    val ready = rememberShown(chat) { chat().takesAnswers }
    val steady = remember(list) { list?.let(::Steady) }
    var held by remember { mutableStateOf(false) }; var presses by remember { mutableIntStateOf(0) }
    // What is missing stands here too: its field can be above the screen.
    val note = if (held) MOVED else form.note ?: card.fields.firstOrNull { it.id in form.missing }?.let { "${it.label}: ${wanted(it)}" }
    val view = remember { BringIntoViewRequester() }
    // Only after a press: a card that the reader scrolls back to says nothing and moves nothing.
    LaunchedEffect(note, presses) { if (note != null && presses > 0) { list?.news = note; if (!held) list.scrollTo(view) } }
    // On the page itself and without a filled button: an approval looks different, and a press here approves nothing.
    Column(Modifier.fillMaxWidth().border(1.dp, t.border, RoundedCornerShape(Dimens.card)).padding(16.dp), Arrangement.spacedBy(12.dp)) {
        Column(Modifier.semantics(mergeDescendants = true) { heading() }, Arrangement.spacedBy(2.dp)) {
            Quiet("Quick question")
            Text(card.title, style = NousType.cardTitle, color = t.text)
        }
        if (card.text != null) Text(card.text!!, style = NousType.body, color = t.text)
        for (field in card.fields) key(field.id) { FieldOf(field, form) { chat().fill(card, field.id, it) } }
        FlowRow(steady?.watch ?: Modifier, Arrangement.spacedBy(8.dp), Arrangement.spacedBy(8.dp)) {
            for (button in card.buttons) {
                val busy = form.sending == button.id
                NousButton(
                    {
                        list?.news = ""; presses++   // the same words again would not be spoken
                        held = steady?.tooSoon() == true
                        if (!held) chat().answer(message, card, button)
                    },
                    enabled = ready, busy = busy,
                    contentPadding = PaddingValues(horizontal = if (busy) 10.dp else 21.dp, vertical = 14.dp),   // the sign for it takes its room from the sides
                ) { Text(button.label) }
            }
        }
        // Below the buttons, so that they stay where they are for the next press.
        if (note != null) Text(note, Modifier.bringIntoViewRequester(view), style = NousType.small, color = t.crit)
    }
}

private fun wanted(field: QuickCard.Field) = when (field.kind) { QuickCard.Kind.TEXT -> "Write something here."; QuickCard.Kind.DATE -> "Pick a date."; else -> "Choose one." }

@Composable
private fun FieldOf(field: QuickCard.Field, form: CardForm, fill: (JsonElement) -> Unit) {
    val value = form.values[field.id]; val wrong = field.id in form.missing; val enabled = form.sending == null
    if (field.kind == QuickCard.Kind.TEXT) {
        val was = value?.stringOrNull.orEmpty()
        LabelledField(field.label, was, { fill(JsonPrimitive(QuickCard.line(it, was))) }, error = if (wrong) wanted(field) else "", enabled = enabled)
        return
    }
    val ctx = LocalContext.current
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        FieldName(field.label)
        when (field.kind) {
            QuickCard.Kind.DATE -> {
                val date = value?.stringOrNull.orEmpty()
                PickBox(field.label, date.ifEmpty { "Pick a date" }, date.isEmpty(), wrong = wrong, enabled = enabled) { pickDate(ctx) { fill(JsonPrimitive(it)) } }
            }
            QuickCard.Kind.CHOICE -> field.options.forEachIndexed { i, option -> Choice(option, value == JsonPrimitive(i), single = true, enabled = enabled) { fill(JsonPrimitive(i)) } }
            else -> {
                val ticks = QuickCard.ticks(value)
                field.options.forEachIndexed { i, option -> Choice(option, i in ticks, single = false, enabled = enabled) { on -> fill(JsonArray((if (on) ticks + i else ticks - i).sorted().map(::JsonPrimitive))) } }
            }
        }
        if (wrong) Text(wanted(field), style = NousType.small, color = LocalNousTheme.current.crit)
    }
}
