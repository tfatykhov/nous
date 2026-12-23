package us.fatykhov.nous.companion.ui

import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import us.fatykhov.nous.companion.core.ActivityRules
import us.fatykhov.nous.companion.core.Answered
import us.fatykhov.nous.companion.core.Words

/** What stays of a card that was answered on this phone, in the list and where the open card was, until the person leaves. For a screen reader it is one stop. */
@Composable
fun AnsweredCard(a: Answered, modifier: Modifier = Modifier) {
    val t = LocalNousTheme.current
    NousCard(modifier.semantics(mergeDescendants = true) {}, quiet = true, gap = 4.dp) {
        Text(a.title.ifBlank { "Card" }, style = NousType.appRow, color = t.text, modifier = Modifier.semantics { heading() })
        val answer = a.answer.trim()
        if (answer.isNotEmpty()) Text("You answered: $answer" + if (answer.last() in ".!?…") "" else ".", style = NousType.body, color = t.text)   // typed text may bring its own end
        val time = ActivityRules.parseIsoMs(a.at)?.let { " " + Words.time(it) }.orEmpty()
        Text("Nous has your answer.$time", style = NousType.small, color = t.muted)
    }
}
