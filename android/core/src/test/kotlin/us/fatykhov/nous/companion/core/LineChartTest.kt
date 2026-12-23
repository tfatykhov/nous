package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** What stands around a line chart: its axis, the labels below, the names at the ends and what a screen reader says. */
class LineChartTest {
    private fun axis(vararg values: Double) = Chart.axisTexts(Chart.axis(values.toList()))

    @Test fun the_axis_has_three_round_values_around_the_data() {
        assertEquals(listOf("5", "10", "15"), axis(8.0, 14.0), "the approved drawing")
        assertEquals(listOf("0", "50", "100"), axis(0.0, 100.0), "a share needs no line at 200")
        assertEquals(listOf("0", "25", "50"), axis(2.0, 44.0), "a count needs no line below zero")
        assertEquals(listOf("58", "60", "62"), axis(58.0, 62.0))
        assertEquals(listOf("-50", "-25", "0"), axis(-48.0, 0.0))
        assertEquals(listOf("-5", "0", "5"), axis(3.0, -2.0))
    }

    @Test fun one_value_or_equal_values_stand_in_the_middle_and_zeros_at_the_bottom() {
        assertEquals(listOf("4.5", "5", "5.5"), axis(5.0))
        assertEquals(listOf("10", "12", "14"), axis(12.0, 12.0, 12.0))
        assertEquals(listOf("-8", "-7", "-6"), axis(-7.0, -7.0))
        assertEquals(listOf("0", "0.5", "1"), axis(0.0, 0.0))
    }

    /** `formatTick` rounds: 1k, 1k, 1.1k for the first of these and 0.00 three times for the third. */
    @Test fun every_text_of_the_axis_is_exactly_its_value() {
        assertEquals(listOf("1000", "1025", "1050"), axis(1003.0, 1047.0))
        assertEquals(listOf("0", "2.5", "5"), axis(0.1, 4.9))
        assertEquals(listOf("0", "0.0002", "0.0004"), axis(0.0, 0.0003))
        assertEquals(listOf("0", "2.5k", "5k"), axis(120.0, 4_800.0))
        assertEquals(listOf("0", "2M", "4M"), axis(0.0, 3_900_000.0))
        assertEquals(listOf("1.0001M", "1.0002M", "1.0003M"), axis(1_000_100.0, 1_000_300.0))
        assertEquals(listOf("0", "5E+17", "1E+18"), axis(0.0, 9e17))
        assertEquals(listOf("0", "5E-8", "1E-7"), axis(0.0, 9e-8))
    }

    @Test fun any_two_numbers_get_an_axis_that_holds_them() {
        val sizes = listOf(4.9e-324, 1e-310, 1e-300, 3.7e-9, 0.1, 1.0, 7.3, 999.0, 1e6, 123456789.0, 1e17, 9.007199254740993e15, 8.8e299)
        for (a in sizes) for (b in sizes.flatMap { listOf(it, -it, a + it, Math.nextUp(a), 0.0) }) for (sign in listOf(1, -1)) {
            val values = listOf(a * sign, b)
            val axis = Chart.axis(values); val at = "$values gives ${Chart.axisTexts(axis)}"
            assertEquals(3, axis.size, at)
            assertTrue(axis.first().toDouble() <= values.min() && axis.last().toDouble() >= values.max(), at)
            assertTrue(axis.last().toDouble() > axis.first().toDouble() && axis.last().toDouble().isFinite(), at)
            assertEquals(axis[1] - axis[0], axis[2] - axis[1], at)
            assertEquals(3, Chart.axisTexts(axis).distinct().size, at)
        }
    }

    @Test fun a_number_without_end_is_no_reading() {
        fun p(v: Double) = JsonObject(mapOf("v" to JsonPrimitive(v)))
        assertEquals(listOf(IV(1, 5.0)), Chart.seriesValues(listOf(p(1.7e308), p(5.0), p(-1.7e308))))
    }

    // ---------------------------------------------------------- labels below

    private fun points(vararg t: String?) = t.map { JsonObject(mapOf("t" to (if (it == null) JsonNull else JsonPrimitive(it)))) }
    private fun below(vararg t: String?) = Chart.xLabels(points(*t))

    @Test fun x_labels_show_text_as_sent_and_dates_as_dec_1() {
        assertEquals(listOf(0 to "1st", 9 to "10th", 19 to "20th"), below(*Array(20) { "${it + 1}" + if (it == 0) "st" else "th" }))
        assertEquals(listOf(0 to "Dec 1", 9 to "Dec 10", 19 to "Dec 20"), below(*Array(20) { "2026-12-%02d".format(it + 1) }))
        assertEquals(listOf(0 to "Dec 1", 1 to "Dec 2"), below("2026-12-01T00:00:00+02:00", "2026-12-02 00:00:00"), "the date that was sent, not the one in UTC")
        assertEquals(listOf(0 to "Week 50", 1 to "2026-12", 2 to "7"), Chart.xLabels(points("Week 50", "2026-12") + JsonObject(mapOf("t" to JsonPrimitive(7)))))
    }

    @Test fun dates_that_would_read_the_same_say_more() {
        assertEquals(listOf("Jan 1, 2024", "Mar 1, 2025", "Dec 1, 2026"), below("2024-01-01", "2025-03-01", "2026-12-01").map { it.second })
        assertEquals(listOf("Dec 15", "Jan 1", "Jan 15"), below("2025-12-15", "2026-01-01", "2026-01-15").map { it.second })
        val hours = listOf("2026-12-21T13:00:00Z", "2026-12-22T01:00:00Z", "2026-12-22T12:00:00Z")
        assertEquals(hours.map { Words.time(Chart.parseInstant(it)!!) }, below(*hours.toTypedArray()).map { it.second })
        assertEquals(listOf("Mon", "Tue", "Mon"), below("Mon", "Tue", "Mon").map { it.second })
        assertEquals(listOf("Dec 1", "Dec 1"), below("2026-12-01", "2026-12-01").map { it.second })
    }

    @Test fun missing_labels_are_left_out() {
        assertEquals(emptyList(), below())
        assertEquals(emptyList(), below(null, "", null))
        assertEquals(listOf(1 to "b", 2 to "c"), below(null, "b", "c"))
        assertEquals(listOf(0 to "a"), below("a"))
        assertEquals(listOf(0 to "a", 1 to "b"), below("a", "b"))
        assertEquals(listOf(0 to "+99999-12-31"), below("+99999-12-31"))
    }

    @Test fun labels_stand_under_their_points_or_there_are_fewer() {
        assertEquals(mapOf(0 to 24.0, 1 to 116.0, 2 to 232.0), Chart.xPlaces(listOf(24.0, 129.0, 246.0), listOf(17.0, 26.0, 28.0), 24.0, 326.0), "as drawn")
        assertEquals(222.0, Chart.xPlaces(listOf(24.0, 129.0, 246.0), listOf(17.0, 26.0, 28.0), 24.0, 250.0)!![2], "the last one ends at the edge")
        assertEquals(mapOf(0 to 24.0, 2 to 150.0), Chart.xPlaces(listOf(24.0, 129.0, 246.0), listOf(100.0, 100.0, 100.0), 24.0, 250.0), "the middle one goes first")
        assertNull(Chart.xPlaces(listOf(24.0, 246.0), listOf(120.0, 120.0), 24.0, 250.0), "two that touch")
        assertNull(Chart.xPlaces(listOf(135.0), listOf(300.0), 24.0, 250.0), "one that is wider than the chart")
    }

    // ------------------------------------------------------------- the names

    @Test fun line_names_need_a_line_of_room() {
        assertTrue(Chart.namesFit(listOf(72.0, 36.0), 20.0))
        assertFalse(Chart.namesFit(listOf(36.0, 50.0), 20.0))
        assertFalse(Chart.namesFit(listOf(10.0, 90.0, 95.0), 20.0))
        assertTrue(Chart.namesFit(listOf(36.0), 20.0))
    }

    @Test fun a_screen_reader_hears_the_span_and_the_ends() {
        val days = points("2026-12-01", "2026-12-02", "2026-12-20")
        fun words(label: String, unit: String, vararg lines: Pair<String, List<IV>>) = Chart.lineWords(label, days, lines.toList(), unit)
        val december = "December" to listOf(IV(0, 12.0), IV(2, 10.0))
        assertEquals("kWh a day, Dec 1 to Dec 20. December ends at 10, November at 13.", words("kWh a day", "", december, "November" to listOf(IV(2, 13.0))))
        assertEquals("Line chart, Dec 1 to Dec 20. December ends at 10 kWh.", words("", "kWh", december))
        assertEquals("Costs, Dec 1 to Dec 20. December ends at €10.", words("Costs", "€", december))
        assertEquals("Share, Dec 1 to Dec 20. December ends at 10%, November has no data.", words("Share", "%", december, "November" to emptyList()))
        assertEquals("Share, Dec 1 to Dec 20. December ends at 12 (Dec 2).", words("Share", "", "December" to listOf(IV(1, 12.0))), "a line that stops says where")
        assertEquals("One, a. x ends at 1.", Chart.lineWords("One", points("a"), listOf("x" to listOf(IV(0, 1.0))), ""))
        assertEquals("None. x ends at 1.", Chart.lineWords("None", points(null, null), listOf("x" to listOf(IV(1, 1.0))), ""))
    }
}
