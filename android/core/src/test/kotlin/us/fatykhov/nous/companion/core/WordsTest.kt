package us.fatykhov.nous.companion.core

import java.time.Instant
import java.time.ZoneId
import java.util.Locale
import java.util.TimeZone
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull

/** A test that names no zone reads the one of the test JVM: UTC, set in `build.gradle.kts`. */
class WordsTest {
    private val newYork = ZoneId.of("America/New_York")
    private fun ms(iso: String) = Instant.parse(iso).toEpochMilli()

    @Test fun englishWhateverLanguageThePhoneUses() {
        val locale = Locale.getDefault()
        try {
            Locale.setDefault(Locale.forLanguageTag("ar-EG"))   // other month names and other digits
            assertEquals("Dec 22 14:05", Words.time(ms("2026-12-22T14:05:59Z")))
            assertEquals("14:05", Words.clock(ms("2026-12-22T14:05:59Z")))
        } finally {
            Locale.setDefault(locale)
        }
    }

    @Test fun westOfUtcItMayStillBeTheDayBefore() {
        assertEquals("Dec 21 21:05", Words.time(ms("2026-12-22T02:05:00Z"), newYork))
        assertEquals("21:05", Words.clock(ms("2026-12-22T02:05:00Z"), newYork))
        assertEquals("Updated Dec 21 21:05", Words.updated("2026-12-22T02:05:00+00:00", newYork))
    }

    @Test fun aZoneWithHalfAnHour() {
        assertEquals("Dec 23 00:05", Words.time(ms("2026-12-22T18:35:00Z"), ZoneId.of("Asia/Kolkata")))
        assertEquals("00:05", Words.clock(ms("2026-12-22T18:35:00Z"), ZoneId.of("Asia/Kolkata")))
    }

    @Test fun bothSidesOfAChangeToSummerTime() {
        assertEquals("Mar 8 01:59", Words.time(ms("2026-03-08T06:59:00Z"), newYork))
        assertEquals("Mar 8 03:00", Words.time(ms("2026-03-08T07:00:00Z"), newYork))
    }

    @Test fun aPhoneThatTravelsIsFollowed() {
        val zone = TimeZone.getDefault()
        try {
            for ((id, time) in listOf("America/New_York" to "Dec 22 09:05", "Asia/Tokyo" to "Dec 22 23:05")) {
                TimeZone.setDefault(TimeZone.getTimeZone(id))
                assertEquals(time, Words.time(ms("2026-12-22T14:05:59Z")))
                assertEquals(time.takeLast(5), Words.clock(ms("2026-12-22T14:05:59Z")))
                assertEquals("Updated $time", Words.updated("2026-12-22T14:05:59Z"))
                assertEquals("Waiting since $time", Words.waitingSince("2026-12-22T14:05:59Z"))
            }
        } finally {
            TimeZone.setDefault(zone)
        }
    }

    @Test fun aListRowSaysNoAge() {
        assertEquals("Updated Dec 1 08:00", Words.updated("2020-12-01T08:00:00Z"))
        assertEquals("Updated Dec 20 23:30", Words.updated("2026-12-21T01:30:00+02:00"))
    }

    @Test fun waitingSinceAsTheListSendsIt() {
        assertEquals("Waiting since Dec 22 13:40", Words.waitingSince("2026-12-22T13:40:11.123456+00:00"))
    }

    @Test fun noTimeIsMadeUp() {
        for (iso in listOf(null, "", "garbage", "+999999999-12-31T23:59:59Z")) {
            assertEquals("Updated at an unknown time", Words.updated(iso))
            assertNull(Words.waitingSince(iso))
        }
    }
}
