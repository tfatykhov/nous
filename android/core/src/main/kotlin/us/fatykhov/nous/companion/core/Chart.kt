package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.doubleOrNull
import java.math.BigDecimal
import java.math.RoundingMode
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneOffset
import java.time.format.DateTimeFormatter
import java.util.Locale

/** Port of `chart.ts` — pure geometry, DOM-free (F094 §2, spec §8.5). */
data class ReadSeries(
    val ok: Boolean,
    val points: List<JsonObject>,
    val unit: String,
    val reason: String? = null,
    val downsampledFrom: Int? = null,
    val focusFrom: String? = null,
    val shape: String? = null,
)

enum class Tone(val key: String) { NEUTRAL("neutral"), OK("ok"), WARN("warn"), CRIT("crit") }
enum class Degenerate { EMPTY, SINGLE, FLAT, OK }
data class Domain(val min: Double, val max: Double, val zeroBreak: Boolean)
data class IV(val i: Int, val v: Double)

object Chart {
    fun readSeries(value: JsonElement?): ReadSeries {
        val o = value as? JsonObject
        if (o != null && o["kind"]?.stringOrNull == "series" && o["points"] is JsonArray) {
            val meta = o["meta"] as? JsonObject
            val points = (o["points"] as JsonArray).map { (it as? JsonObject) ?: JsonObject(emptyMap()) }
            return ReadSeries(
                ok = true, points = points,
                unit = o["unit"]?.stringOrNull ?: "",
                reason = meta?.get("reason")?.stringOrNull,
                downsampledFrom = (meta?.get("downsampled_from") as? JsonPrimitive)?.takeIf { !it.isString }?.doubleOrNull?.toInt(),
                focusFrom = meta?.get("focus_from")?.stringOrNull,
            )
        }
        val shape = when {
            value is JsonArray -> "array"
            value == null || value is kotlinx.serialization.json.JsonNull -> "nothing"
            value is JsonObject -> "object"
            value is JsonPrimitive && value.isString -> "string"
            value is JsonPrimitive && value.booleanOrNull != null -> "boolean"
            else -> "number"
        }
        return ReadSeries(false, emptyList(), "", shape = shape)
    }

    fun normalizeTone(raw: JsonElement?): Tone = Tone.entries.firstOrNull { it.key == raw?.stringOrNull } ?: Tone.NEUTRAL

    /** Nth series slot from the renderer-owned ramp (1-based clamp to 4). */
    fun seriesSlot(index: Int): Int = minOf(4, maxOf(1, index + 1))

    private fun finiteAt(p: JsonObject, key: String): Double? =
        (p[key] as? JsonPrimitive)?.takeIf { !it.isString }?.doubleOrNull?.takeIf { Math.abs(it) < 1e300 }   // beyond that a span of two values has no end

    fun seriesValues(points: List<JsonObject>, key: String = "v"): List<IV> =
        points.mapIndexedNotNull { i, p -> finiteAt(p, key)?.let { IV(i, it) } }

    fun countDropped(points: List<JsonObject>, keys: List<String>): Int =
        points.count { p -> keys.all { finiteAt(p, it) == null } }

    fun classify(values: List<Double>): Degenerate = when {
        values.isEmpty() -> Degenerate.EMPTY
        values.size == 1 -> Degenerate.SINGLE
        values.all { it == values[0] } -> Degenerate.FLAT
        else -> Degenerate.OK
    }

    fun yDomain(values: List<Double>, zeroBase: Boolean): Domain {
        if (values.isEmpty()) return Domain(0.0, 1.0, false)
        val min = values.min(); val max = values.max()
        if (zeroBase) return Domain(minOf(0.0, min), maxOf(0.0, max), false)
        if (min == max) { val pad = if (Math.abs(min) > 0) Math.abs(min) * 0.1 else 1.0; return Domain(min - pad, max + pad, false) }
        val span = max - min; val pad = span * 0.08
        val pMin = min - pad; val pMax = max + pad
        return Domain(pMin, pMax, pMin > 0 || pMax < 0)
    }

    fun yScale(domain: Domain, height: Double, pad: Double): (Double) -> Double {
        val span = (domain.max - domain.min).let { if (it == 0.0) 1.0 else it }
        val usable = height - 2 * pad
        return { v -> pad + usable * (1 - (v - domain.min) / span) }
    }

    fun xScale(count: Int, width: Double, pad: Double): (Int) -> Double {
        val usable = width - 2 * pad
        return { i -> if (count <= 1) width / 2 else pad + (usable * i) / (count - 1) }
    }

    /** Gap-aware polyline segments; a dropped reading breaks the line. */
    fun lineSegments(finite: List<IV>, x: (Int) -> Double, y: (Double) -> Double): List<String> {
        val segs = mutableListOf<String>(); var cur = mutableListOf<String>(); var prev = -2
        for ((i, v) in finite) {
            if (i != prev + 1 && cur.isNotEmpty()) { segs.add(cur.joinToString(" ")); cur = mutableListOf() }
            cur.add("${Functions.toFixed(x(i), 1)},${Functions.toFixed(y(v), 1)}"); prev = i
        }
        if (cur.isNotEmpty()) segs.add(cur.joinToString(" "))
        return segs
    }

    /** Compact numeric tick label (renderer-owned; JS toFixed semantics). */
    fun formatTick(v: Double): String {
        val abs = Math.abs(v)
        if (abs >= 1e6) return Functions.toFixed(v / 1e6, 1).removeSuffix(".0") + "M"
        if (abs >= 1e3) return Functions.toFixed(v / 1e3, 1).removeSuffix(".0") + "k"
        if (abs >= 100 || v == Math.floor(v)) return Functions.jsNumber(Math.round(v).toDouble())
        return Functions.toFixed(v, if (abs >= 10) 1 else 2)
    }

    fun ticks(domain: Domain, count: Int = 3): List<Double> {
        val span = domain.max - domain.min
        return (0 until count).map { k -> domain.min + (span * k) / (count - 1) }
    }

    private val STEPS = listOf("1", "2", "2.5", "5").map(::BigDecimal)

    /**
     * The values at the three lines of an axis, with the smallest round step (1, 2, 2.5 or 5 times a power of ten) that
     * holds the data: 8 to 14 stands on 5, 10, 15. In decimals, so that each is exact and can be written as it is.
     */
    fun axis(values: List<Double>): List<BigDecimal> {
        val min = values.min(); val max = values.max()
        val pad = if (min == max) Math.abs(min) * 0.1 else 0.0   // equal values stand in the middle, zeros at the bottom
        val low = BigDecimal.valueOf(min - pad); val high = BigDecimal.valueOf(if (min == 0.0 && max == 0.0) 1.0 else max + pad)
        val power = Math.floor(Math.log10((high - low).toDouble() / 2)).coerceAtLeast(-320.0).toInt()   // of the smallest numbers the logarithm has no end
        return generateSequence(power) { it + 1 }.flatMap { p -> STEPS.asSequence().map { it.scaleByPowerOfTen(p) } }.firstNotNullOf { step ->
            val first = low.divide(step, 0, RoundingMode.FLOOR) * step
            listOf(first, first + step, first + step + step).takeIf { it.last() >= high }
        }
    }

    /** The values of an axis as texts, all in full, in thousands or in millions, whichever is shortest. Each is exact: with [formatTick] 1003 to 1047 would stand on 1k, 1k, 1.1k. */
    fun axisTexts(axis: List<BigDecimal>): List<String> {
        fun texts(write: (BigDecimal) -> String) = axis.map { if (it.signum() == 0) "0" else write(it.stripTrailingZeros()) }
        val best = listOf(6 to "M", 3 to "k", 0 to "").map { (places, mark) -> texts { it.movePointLeft(places).toPlainString() + mark } }.minBy { all -> all.maxOf { it.length } }
        return if (best.all { it.length < 10 }) best else texts { it.toString() }   // "5E+17"
    }

    /** The labels below a line: of its first, its middle and its last point, each with the place of its point. */
    fun xLabels(points: List<JsonObject>): List<Pair<Int, String>> = labels(points, listOf(0, (points.size - 1) / 2, points.size - 1).distinct())

    /** An ISO date becomes "Dec 1", with its year when the labels span a year or more; times of one day become times. Any other text stays as it was sent. */
    private fun labels(points: List<JsonObject>, at: List<Int>): List<Pair<Int, String>> {
        val sent = at.map { it to Functions.toDisplayString(points.getOrNull(it)?.get("t")).trim().replace('\n', ' ') }.filter { it.second.isNotEmpty() }
        // The date that was sent, not the one it has in the zone of the phone: a day's sum belongs to its day.
        val days = sent.map { (_, t) -> if (parseInstant(t) == null) null else try { LocalDate.parse(t.take(10)) } catch (_: Exception) { null } }
        val known = days.filterNotNull(); val years = known.isNotEmpty() && known.min().plusYears(1) <= known.max()
        val form = DateTimeFormatter.ofPattern(if (years) "MMM d, yyyy" else "MMM d", Locale.US)
        val texts = sent.zip(days) { (_, t), day -> day?.format(form) ?: t }
        val alike = texts.distinct().size < texts.size
        return sent.zip(texts) { (i, t), text -> i to (parseInstant(t)?.takeIf { alike && t.length > 10 }?.let { Words.time(it) } ?: text) }
    }

    /** From the first label to the last: "Dec 1 to Dec 20". */
    fun span(labels: List<Pair<Int, String>>): String = setOfNotNull(labels.firstOrNull()?.second, labels.lastOrNull()?.second).joinToString(" to ")

    /** Where the labels below start: each under its point and inside [from]..[to]. Without the middle one when it is tight, null when not even the outer two stand beside each other. */
    fun xPlaces(centres: List<Double>, widths: List<Double>, from: Double, to: Double): Map<Int, Double>? =
        listOf(centres.indices.toList(), listOf(0, centres.lastIndex).distinct()).firstNotNullOfOrNull { shown ->
            val places = shown.associateWith { (centres[it] - widths[it] / 2).coerceAtMost(to - widths[it]).coerceAtLeast(from) }
            places.takeIf { shown.all { widths[it] <= to - from } && shown.zipWithNext().all { (a, b) -> places.getValue(a) + widths[a] + 8 <= places.getValue(b) } }
        }

    /** Whether names at these heights have a [line] of text each. */
    fun namesFit(ys: List<Double>, line: Double): Boolean = ys.sorted().zipWithNext().all { (a, b) -> b - a >= line }

    /** What a screen reader says for a line chart: "kWh a day, Dec 1 to Dec 20. December ends at 10, November at 13." A line that stops before the last point says where. */
    fun lineWords(label: String, points: List<JsonObject>, lines: List<Pair<String, List<IV>>>, unit: String): String {
        val ends = lines.mapIndexed { k, (name, line) ->
            val end = line.lastOrNull() ?: return@mapIndexed "$name has no data"
            val where = if (end.i == points.lastIndex) "" else span(labels(points, listOf(end.i))).let { if (it.isEmpty()) "" else " ($it)" }
            "$name ${if (k == 0) "ends " else ""}at ${Figure.withUnit(formatTick(end.v), unit)}$where"
        }
        return listOf(label.ifEmpty { "Line chart" }, span(xLabels(points))).filter { it.isNotEmpty() }.joinToString(", ") + ". " + ends.joinToString(", ") + "."
    }

    fun trendWindow(n: Int): Int = maxOf(3, Math.round(n / 8.0).toInt())

    /** Trailing rolling mean PER RUN of consecutive indices — a gap resets the window. */
    fun rollingMean(finite: List<IV>, window: Int): List<IV> {
        val w = maxOf(1, window)
        val out = mutableListOf<IV>(); var run = mutableListOf<IV>()
        fun flush() {
            for (k in run.indices) {
                val lo = maxOf(0, k - w + 1)
                var sum = 0.0; for (j in lo..k) sum += run[j].v
                out.add(IV(run[k].i, sum / (k - lo + 1)))
            }
            run = mutableListOf()
        }
        var prev = -2
        for (p in finite) { if (p.i != prev + 1 && run.isNotEmpty()) flush(); run.add(p); prev = p.i }
        flush()
        return out
    }

    private val NAIVE = JsRegex.compile("""^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$""")

    /** `Date.parse` with the producer's convention: a naive datetime is UTC. Null = NaN. */
    fun parseInstant(t: String): Long? {
        val s = t.trim()
        val iso = if (NAIVE.matches(s)) s.replace(' ', 'T') + "Z" else s
        try { return OffsetDateTime.parse(iso).toInstant().toEpochMilli() } catch (_: Exception) {}
        try { return LocalDate.parse(iso).atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli() } catch (_: Exception) {}
        return null
    }

    fun focusStartIndex(points: List<JsonObject>, focusFrom: String?): Int? {
        if (focusFrom.isNullOrEmpty()) return null
        val target = parseInstant(focusFrom)
        val idx = points.indexOfFirst { p ->
            val t = p["t"]?.stringOrNull ?: return@indexOfFirst false
            val ts = parseInstant(t)
            if (target != null && ts != null) ts >= target else t >= focusFrom
        }
        return if (idx == -1) null else idx
    }
}
