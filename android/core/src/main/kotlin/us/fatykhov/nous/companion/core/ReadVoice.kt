package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive

/** The voice for Read aloud, as it is chosen on the web for all devices. [name] is null for the voice of the device. */
class ReadVoice(val name: String?, val usable: Boolean) {
    companion object {
        fun of(body: String): ReadVoice? {
            val o = parsed(body) ?: return null
            if ((o["provider"]?.stringOrNull ?: return null) != "deepgram") return ReadVoice(null, false)
            val voice = (o["voices"] as? JsonArray).orEmpty().firstOrNull { (it as? JsonObject)?.get("id") == o["voice"] } as? JsonObject
            return ReadVoice(voice?.get("name")?.stringOrNull ?: "Deepgram", (o["usable"] as? JsonPrimitive)?.content == "true")
        }
    }
}

/** What each piece of a reply says, for going on with the voice of the device. [running]: Nous still writes it, and more can follow. */
class SpokenPieces(val words: List<String>, val running: Boolean) {
    companion object {
        fun of(body: String): SpokenPieces? {
            val o = parsed(body) ?: return null
            return SpokenPieces((o["pieces"] as? JsonArray ?: return null).map { it.stringOrNull.orEmpty() }, (o["running"] as? JsonPrimitive)?.content == "true")
        }
    }
}

/** An answer that brought no sound. */
class NoSpeech(res: Http.Response) {
    private val error = parsed(res.body)?.get("error") as? JsonObject
    private val code = error?.get("code")?.stringOrNull
    /** The voice of the device was chosen meanwhile. */
    val device = code == "DEVICE_VOICE"
    /** The server's sentence, when it says something about the voice. The one for a missing key sends to a setting that only the web has. */
    val why = if (code?.startsWith("VOICE_") == true && code != "VOICE_KEY_MISSING") error?.get("message")?.stringOrNull else null
}

private fun parsed(body: String) = try { Json.parseToJsonElement(body) as? JsonObject } catch (_: Exception) { null }
