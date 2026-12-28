package us.fatykhov.nous.companion.core

/** What a pressed link or a QR code brings: where Nous is, the code of the pairing and whom it is for. All of it can come from any page, so nothing happens before the person says yes. */
data class PairingLink(val address: String, val code: String, val name: String?) {
    override fun toString() = "PairingLink($address)"

    companion object {
        /** Null when it is no code, or no address that a pairing may go to. [address] is scheme, host and port alone, [endpoint] the same as the HTTP client reads it. */
        fun of(address: String, endpoint: Endpoint?, code: String?, name: String?, debuggable: Boolean): PairingLink? {
            if (endpoint == null || !TokenPolicy.mayCarry(endpoint.scheme, endpoint.host, debuggable)) return null
            return PairingLink(address, PairingCode.normalise(code.orEmpty()) ?: return null, PersonName.of(name))
        }
    }
}

/** The name of a person, from Nous, from a link or as typed: one short line, or null. */
object PersonName {
    const val MOST = 40
    fun of(name: String?): String? = name?.map { if (it.isWhitespace()) ' ' else it }?.filterNot { it.isISOControl() || it.category == CharCategory.FORMAT }?.joinToString("")
        ?.trim()?.take(MOST)?.trim()?.ifEmpty { null }

    /** For the round sign: the first letters of the first and the last word. */
    fun initials(name: String): String {
        val words = name.split(' ').filter { it.any(Char::isLetterOrDigit) }
        return listOfNotNull(words.firstOrNull(), words.lastOrNull().takeIf { words.size > 1 })
            .joinToString("") { word -> word.substring(word.indexOfFirst(Char::isLetterOrDigit)).let { String(Character.toChars(it.codePointAt(0))) } }.uppercase()
    }
}
