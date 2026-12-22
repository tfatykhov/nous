package us.fatykhov.nous.companion.core

import java.time.Instant
import java.util.Locale
import java.util.TimeZone
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull

class WordsTest {
    @Test fun englishAndUtcWhateverThePhoneUses() {
        val locale = Locale.getDefault()
        val zone = TimeZone.getDefault()
        try {
            Locale.setDefault(Locale.forLanguageTag("ar-EG"))   // other month names and other digits
            TimeZone.setDefault(TimeZone.getTimeZone("Asia/Tokyo"))
            assertEquals("Dec 22 14:05 UTC", Words.time(Instant.parse("2026-12-22T14:05:59Z").toEpochMilli()))
        } finally {
            Locale.setDefault(locale)
            TimeZone.setDefault(zone)
        }
    }

    @Test fun aListRowSaysNoAge() {
        assertEquals("Updated Dec 1 08:00 UTC", Words.updated("2020-12-01T08:00:00Z"))
        assertEquals("Updated Dec 20 23:30 UTC", Words.updated("2026-12-21T01:30:00+02:00"))
    }

    @Test fun waitingSinceAsTheListSendsIt() {
        assertEquals("Waiting since Dec 22 13:40 UTC", Words.waitingSince("2026-12-22T13:40:11.123456+00:00"))
    }

    @Test fun noTimeIsMadeUp() {
        for (iso in listOf(null, "", "garbage", "+999999999-12-31T23:59:59Z")) {
            assertEquals("Updated at an unknown time", Words.updated(iso))
            assertNull(Words.waitingSince(iso))
        }
    }
}
