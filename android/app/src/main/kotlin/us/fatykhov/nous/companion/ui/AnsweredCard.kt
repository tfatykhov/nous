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

/** What stays of a card that was answered on this phone, in the list and where the open card was, until the person leaves. */
@Composable
fun AnsweredCard(a: Answered) {
    val t = LocalNousTheme.current
    NousCard(quiet = true, gap = 4.dp) {
        Text(a.title, style = NousType.appRow, color = t.text, modifier = Modifier.semantics { heading() })
        val end = if (a.answer.takeLast(1) in ".!?…") "" else "."   // typed text may bring its own
        Text("You answered: ${a.answer}$end", style = NousType.body, color = t.text)
        Text("Nous has your answer. ${ActivityRules.parseIsoMs(a.at)?.let(Words::time) ?: a.at}", style = NousType.small, color = t.muted)
    }
}
