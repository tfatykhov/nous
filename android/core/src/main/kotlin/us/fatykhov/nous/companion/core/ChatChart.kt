package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.time.LocalDate
import java.time.format.DateTimeFormatter
import java.util.Locale

/** A chart in a reply ("Charts" in docs/reference/companion-chat.md). Its labels and values are plain text, never Markdown. */
sealed interface ChatChart {
    val title: String
    /** False when nothing can be drawn: the numbers stand in its place then. */
    val drawable: Boolean
    /** What a screen reader says in place of the drawing. */
    val sentence: String
    val numbers: Block.Table

    data class Plot(override val title: String, val bars: Boolean, val unit: String, val labels: List<String>, val series: List<Series>) : ChatChart {
        private val values get() = series.flatMap { it.values }.filterNotNull()
        // Further apart than this, two values have no distance that a number can hold.
        override val drawable get() = values.isNotEmpty() && values.all { Math.abs(it) < 1e300 }

        override val sentence: String get() {
            val words = mutableListOf(title)
            if (bars) labels.forEachIndexed { i, label -> words += "${day(label)} ${reading(series[0].values[i])}" }
            else {
                val read = labels.indices.filter { i -> series.any { it.values[i] != null } }
                if (read.isEmpty()) return "$title, no readings."
                words += setOf(day(labels[read.first()]), day(labels[read.last()])).joinToString(" to ")
                for (line in series) {
                    val v = line.values.filterNotNull(); val name = if (series.size > 1) "${line.name} " else ""
                    if (v.size < 2) words += name + reading(v.firstOrNull())
                    else words += listOf("${name}from ${number(v.first())} to ${reading(v.last())}", "lowest ${number(v.min())}", "highest ${number(v.max())}")
                }
            }
            return words.joinToString(", ") + "."
        }

        override val numbers get() = table(
            listOf("Label") + series.map { it.name + if (unit.isEmpty()) "" else " ($unit)" },
            labels.mapIndexed { i, label -> listOf(label) + series.map { number(it.values[i]) } },
        )

        private fun reading(v: Double?) = if (v == null) "no reading" else number(v) + if (unit.isEmpty()) "" else " $unit"
    }

    /** [values] has as many entries as the chart has labels; null is a gap. */
    data class Series(val name: String, val values: List<Double?>)

    data class Figures(override val title: String, val items: List<Item>) : ChatChart {
        override val drawable get() = true
        override val sentence get() = (listOf(title) + items.map { "${it.label} ${it.value}" + if (it.delta.isEmpty()) "" else " (${it.delta})" }).joinToString(", ") + "."
        override val numbers get() = table(listOf("Figure", "Value", "Change"), items.map { listOf(it.label, it.value, it.delta) })
    }

    data class Item(val label: String, val value: String, val delta: String, val tone: String)

    companion object {
        private val DAY = DateTimeFormatter.ofPattern("MMM d", Locale.US)

        /** "Dec 9" for a date, which is a day of the calendar and so never moves with the zone. Any other label stays as it was sent. */
        fun day(label: String): String = if (label.length != 10) label else try { LocalDate.parse(label).format(DAY) } catch (_: Exception) { label }

        /** A value in full; a gap is a dash. */
        fun number(v: Double?): String = if (v == null) "–" else Functions.jsNumber(v)

        /** Null when this app cannot read it, as with a kind that it does not know. */
        fun of(o: JsonObject): ChatChart? = try {
            val title = o.words("title")
            when (val kind = o.words("kind")) {
                "line", "bar" -> {
                    val labels = o.getValue("labels").jsonArray.map { it.jsonPrimitive.content }
                    val series = o.getValue("series").jsonArray.map { it.jsonObject }.map { line ->
                        Series(line.words("name"), line.getValue("values").jsonArray.map { v -> (v as JsonPrimitive).takeIf { !it.isString }?.doubleOrNull?.takeIf { it.isFinite() } })
                    }
                    Plot(title, kind == "bar", o["unit"]?.stringOrNull.orEmpty(), labels, series).takeIf { series.isNotEmpty() && series.all { it.values.size == labels.size } }
                }
                "figures" -> Figures(title, o.getValue("items").jsonArray.map { it.jsonObject }.map { Item(it.words("label"), it.words("value"), it["delta"]?.stringOrNull.orEmpty(), it["tone"]?.stringOrNull.orEmpty()) })
                else -> null
            }
        } catch (_: Exception) { null }

        private fun JsonObject.words(key: String): String = requireNotNull(getValue(key).stringOrNull) { key }

        private fun table(header: List<String>, rows: List<List<String>>): Block.Table {
            fun cells(row: List<String>) = row.map { if (it.isEmpty()) emptyList() else listOf(Inline.Text(it)) }
            return Block.Table(cells(header), header.indices.map { if (it == 0) Block.Align.LEFT else Block.Align.RIGHT }, rows.map(::cells))
        }
    }
}
