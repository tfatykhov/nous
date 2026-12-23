package us.fatykhov.nous.companion.core

import java.time.Instant
import java.time.ZoneId
import java.util.TimeZone
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertTrue

class FreshnessTest {
    private val t0 = Instant.parse("2026-08-29T13:34:00Z").toEpochMilli()
    private val stamp = "2026-08-29T13:34:00Z"
    private fun label(composedAt: String, now: String, zone: String) =
        FreshnessFormatter.format(composedAt, Instant.parse(now).toEpochMilli(), zone = ZoneId.of(zone)).label

    @Test fun noAgeWhileFresh() {
        val f = FreshnessFormatter.format(stamp, t0 + 3599_000, 3600.0)
        assertEquals("Updated Aug 29 13:34", f.label)
        assertFalse(f.stale)
    }

    @Test fun theAgeFollowsInWordsOnceStale() {
        val now = Instant.parse("2026-12-22T14:05:00Z").toEpochMilli()
        for ((composedAt, label) in listOf(
            "2026-12-22T13:05:00Z" to "Updated Dec 22 13:05, 1 hour ago",
            "2026-12-21T14:06:00Z" to "Updated Dec 21 14:06, 23 hours ago",   // another date, and still hours
            "2026-12-21T14:05:00Z" to "Updated Dec 21 14:05, 1 day ago",
            "2026-12-20T18:30:00Z" to "Updated Dec 20 18:30, 2 days ago",     // not yet 48 hours: dates are counted
            "2026-12-09T18:30:00Z" to "Updated Dec 9 18:30, 13 days ago",
            "2026-12-08T18:30:00Z" to "Updated Dec 8 18:30, 2 weeks ago",
            "2026-12-02T08:00:00Z" to "Updated Dec 2 08:00, 2 weeks ago",     // 20 days: whole weeks only
            "2026-12-01T08:00:00Z" to "Updated Dec 1 08:00, 3 weeks ago",
        )) assertEquals(label, FreshnessFormatter.format(composedAt, now).label)
    }

    @Test fun minutesBelowAnHour() {
        assertEquals("Updated Aug 29 13:34, 1 minute ago", FreshnessFormatter.format(stamp, t0 + 60_000, 60.0).label)
        assertEquals("Updated Aug 29 13:34, 59 minutes ago", FreshnessFormatter.format(stamp, t0 + 3599_000, 60.0).label)
        // A layout may carry any number of seconds: never "0 minutes ago".
        assertEquals("Updated Aug 29 13:34, 1 minute ago", FreshnessFormatter.format(stamp, t0 + 45_000, 30.0).label)
    }

    @Test fun daysAreCountedAcrossTheNewYear() {
        val now = Instant.parse("2027-01-02T14:05:00Z").toEpochMilli()
        assertEquals("Updated Dec 31 18:30, 2 days ago", FreshnessFormatter.format("2026-12-31T18:30:00Z", now).label)
    }

    @Test fun daysAreCountedFromOneLocalDateToTheOther() {
        assertEquals("Updated Dec 20 21:30, 2 days ago", label("2026-12-21T02:30:00Z", "2026-12-22T14:05:00Z", "America/New_York"))   // in UTC 1
        assertEquals("Updated Dec 21 00:05, 1 day ago", label("2026-12-20T18:35:00Z", "2026-12-22T18:00:00Z", "Asia/Kolkata"))        // in UTC 2
    }

    @Test fun afterADayOf23HoursItIsTheSecondDateSooner() {   // summer time began on Mar 8
        assertEquals("Updated Mar 7 23:30, 2 days ago", label("2026-03-08T04:30:00Z", "2026-03-09T04:30:00Z", "America/New_York"))
    }

    @Test fun onADayOf25HoursItIsNever0DaysAgo() {   // summer time ended on Nov 1
        assertEquals("Updated Nov 1 00:10, 24 hours ago", label("2026-11-01T04:10:00Z", "2026-11-02T04:40:00Z", "America/New_York"))
        assertEquals("Updated Nov 1 00:10, 1 day ago", label("2026-11-01T04:10:00Z", "2026-11-02T05:00:00Z", "America/New_York"))
    }

    @Test fun aPhoneThatTravelsIsFollowed() {
        val now = Instant.parse("2026-12-22T14:05:00Z").toEpochMilli()
        val zone = TimeZone.getDefault()
        try {
            for ((id, label) in listOf("America/New_York" to "Updated Dec 20 21:30, 2 days ago", "Asia/Tokyo" to "Updated Dec 21 11:30, 1 day ago")) {
                TimeZone.setDefault(TimeZone.getTimeZone(id))
                assertEquals(label, FreshnessFormatter.format("2026-12-21T02:30:00Z", now).label)
            }
        } finally {
            TimeZone.setDefault(zone)
        }
    }

    @Test fun staleExactlyAtThreshold() {
        assertFalse(FreshnessFormatter.format(stamp, t0 + 3599_000, 3600.0).stale)
        assertTrue(FreshnessFormatter.format(stamp, t0 + 3600_000, 3600.0).stale)
    }

    @Test fun unparseableIsStale() {
        val f = FreshnessFormatter.format("garbage", t0)
        assertTrue(f.stale)
        assertEquals("Updated at an unknown time", f.label)
    }

    @Test fun futureStampClampsToZero() {
        val f = FreshnessFormatter.format(stamp, t0 - 60_000, 3600.0)
        assertEquals("Updated Aug 29 13:34", f.label)
        assertFalse(f.stale)
    }

    @Test fun acceptsProductionOffsetForm() {
        // compose.py emits +00:00, not Z (spec R10).
        val f = FreshnessFormatter.format("2026-08-29T13:34:00+00:00", t0 + 1000, 3600.0)
        assertEquals("Updated Aug 29 13:34", f.label)
    }
}
