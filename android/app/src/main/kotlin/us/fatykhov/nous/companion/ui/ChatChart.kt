package us.fatykhov.nous.companion.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.clearAndSetSemantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.unit.dp
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import us.fatykhov.nous.companion.core.Chart
import us.fatykhov.nous.companion.core.ChatChart
import us.fatykhov.nous.companion.core.Figure
import us.fatykhov.nous.companion.core.IV
import us.fatykhov.nous.companion.ui.catalog.BarPlot
import us.fatykhov.nous.companion.ui.catalog.EqualParts
import us.fatykhov.nous.companion.ui.catalog.LinePlot
import us.fatykhov.nous.companion.ui.catalog.ReplyTable
import us.fatykhov.nous.companion.ui.catalog.StatTile

/** A chart in a reply. For a screen reader the drawing is one sentence, and the numbers are a table. */
@Composable
internal fun ReplyChart(chart: ChatChart) {
    var open by rememberSaveable { mutableStateOf(false) }
    val list = LocalCardList.current
    Column(Modifier.widthIn(max = 560.dp).fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Column(Modifier.fillMaxWidth().clearAndSetSemantics { contentDescription = chart.sentence; role = Role.Image }, verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(chart.title, style = NousType.rowValue, color = LocalNousTheme.current.text)
            when (chart) {
                is ChatChart.Figures -> EqualParts(4) { for (item in chart.items) StatTile(item.label, item.value, item.delta, item.tone) }
                is ChatChart.Plot -> if (chart.drawable) PlotView(chart)
            }
        }
        if (chart.drawable) NousButton({ list?.opens?.invoke(); open = !open }, Modifier.offset(x = (-12).dp), kind = ButtonKind.Borderless, contentPadding = PaddingValues(12.dp)) {
            Text(if (open) "Hide numbers" else "Show numbers")
        }
        if (open || !chart.drawable) ReplyTable(chart.numbers) {}
    }
}

@Composable
private fun PlotView(chart: ChatChart.Plot) = BoxWithConstraints(Modifier.fillMaxWidth()) {
    val t = LocalNousTheme.current
    val high = if (maxWidth < 400.dp) 120 else 160
    val days = remember(chart) { chart.labels.map(ChatChart::day) }
    fun words(v: Double?) = if (v == null) "–" else Figure.withUnit(ChatChart.number(v), chart.unit)
    if (chart.bars) {
        val values = chart.series[0].values
        BarPlot(days, days, values, values.map(::words), t.token("series-1"), maxWidth, signed = true, least = 60.dp, high = high.dp)
    } else Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        val alone = chart.series.size == 1
        val points = remember(chart) { chart.labels.map { JsonObject(mapOf("t" to JsonPrimitive(it))) } }
        val lines = remember(chart) { chart.series.map { line -> (if (alone) "" else line.name.replace('\n', ' ')) to line.values.mapIndexedNotNull { i, v -> v?.let { IV(i, it) } } } }
        val tight = ' ' !in Figure.withUnit("0", chart.unit)
        var picked by rememberSaveable { mutableStateOf<Int?>(null) }
        if (!tight) Text(chart.unit, style = NousType.small, color = t.chartAxis)
        LinePlot(points, lines, if (tight) chart.unit else "", high, picked?.takeIf { it < points.size }, { picked = it }) { t.token("series-${Chart.seriesSlot(it)}") }
        picked?.takeIf { it < points.size }?.let { i ->
            Text("${days[i]}: " + chart.series.joinToString(", ") { (if (alone) "" else "${it.name} ") + if (it.values[i] == null) "no reading" else words(it.values[i]) }, style = NousType.rowValue, color = t.text)
        }
    }
}
