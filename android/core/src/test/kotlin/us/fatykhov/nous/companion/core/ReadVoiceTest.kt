package us.fatykhov.nous.companion.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull
import kotlin.test.assertTrue

class ReadVoiceTest {
    private fun voice(provider: String, usable: Boolean = true, voice: String = "one") =
        ReadVoice.of("""{"provider":"$provider","voice":"$voice","usable":$usable,"daily_limit":10,"voices":[{"id":"two","name":"Second"},{"id":"one","name":"First"}]}""")!!

    @Test fun the_choice_names_the_voice_and_says_whether_it_can_be_used() {
        assertEquals("First" to true, voice("deepgram").run { name to usable })
        assertEquals("First" to false, voice("deepgram", usable = false).run { name to usable })
        assertEquals("Deepgram", voice("deepgram", voice = "three").name, "a voice that is not in the list")
        assertNull(voice("device").name)
        assertNull(voice("another").name, "one that this app does not know")
        for (other in listOf("", "[]", "{}", "<html></html>")) assertNull(ReadVoice.of(other), other)
    }

    @Test fun the_pieces_come_in_order_and_anything_else_is_none() {
        fun pieces(body: String) = SpokenPieces.of(body)?.run { words to running }
        assertEquals(listOf("One.", "Two.") to false, pieces("""{"pieces":["One.","Two."]}"""))
        assertEquals(listOf("One.") to true, pieces("""{"pieces":["One."],"running":true}"""))
        for (other in listOf("", "{}", """{"pieces":"One."}""")) assertNull(pieces(other), other)
    }

    @Test fun only_a_sentence_about_the_voice_is_shown() {
        fun no(code: String) = NoSpeech(Http.Response(409, """{"error":{"code":"$code","message":"A sentence."}}""", emptyMap()))
        assertEquals("A sentence.", no("VOICE_LIMIT").why)
        for (code in listOf("DEVICE_VOICE", "VOICE_KEY_MISSING", "BAD_VOICE_REQUEST", "REPLY_UNAVAILABLE", "CHAT_OFF")) assertNull(no(code).why, code)
        assertTrue(no("DEVICE_VOICE").device)
        assertNull(NoSpeech(Http.Response(502, "<html></html>", emptyMap())).why)
    }
}
