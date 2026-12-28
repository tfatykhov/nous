package us.fatykhov.nous.companion.core

import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNull

class PairingLinkTest {
    private fun of(scheme: String = "https", code: String? = "k7qm-2xrd", name: String? = "Ada", debuggable: Boolean = false) =
        PairingLink.of("$scheme://nous.example", Endpoint(scheme, "nous.example", 443), code, name, debuggable)

    @Test fun onlyAnHttpsAddressAndAWholeCodeAreALink() {
        assertEquals(PairingLink("https://nous.example", "K7QM2XRD", "Ada"), of())
        assertNull(of(scheme = "http")); assertNull(of(scheme = "http", debuggable = true))
        assertNull(of(code = null)); assertNull(of(code = "K7QM"))
        assertNull(PairingLink.of("", null, "K7QM2XRD", null, false))
        assertFalse("K7QM" in of().toString(), "a log never gets the code")
    }

    @Test fun aNameIsOneShortLine() {
        assertEquals("Ada Lovelace", PersonName.of("  Ada\nLovelace "))
        assertEquals("Ada", PersonName.of("\u202EAda\u200B\u0007"))
        assertNull(PersonName.of(" \n")); assertNull(PersonName.of(null))
        assertEquals(PersonName.MOST, PersonName.of("x".repeat(99))?.length)
    }

    @Test fun theSignHasTheFirstLetters() {
        assertEquals(listOf("A", "AL", "AL", "P1", "", "É"), listOf("ada", "Ada Lovelace", "Ada M. (Lovelace)", "Person 1", "...", "élan").map(PersonName::initials))
    }

    @Test fun aServerCanSayWhoseItIs() {
        fun redeemed(person: String) = kotlinx.coroutines.runBlocking {
            val http = object : Http {
                override suspend fun get(path: String) = error("no")
                override suspend fun postJson(path: String, body: String) = Http.Response(200, """{"token":"nd1_${"a".repeat(43)}","device_id":"d"$person}""", emptyMap())
                override suspend fun putJson(path: String, body: String) = error("no")
                override suspend fun delete(path: String) = error("no")
                override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) = error("no")
            }
            (Pairing.redeem(http, Endpoint("https", "nous.example", 443), "K7QM2XRD", "i", "Tablet", false) as RedeemOutcome.Done).paired.person
        }
        assertEquals("Ada", redeemed(""","person":" Ada """"))
        assertNull(redeemed("")); assertNull(redeemed(""","person":7"""))
    }
}
