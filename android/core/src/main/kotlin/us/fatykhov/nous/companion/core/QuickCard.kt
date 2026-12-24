package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.intOrNull
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import java.time.LocalDate

/**
 * A small question in a reply ("Quick questions" in docs/reference/companion-chat.md). Its answer is a message in the chat:
 * the question stands nowhere else, raises no alert and approves nothing.
 */
data class QuickCard(
    val id: String,
    val title: String,
    val text: String?,
    val fields: List<Field>,
    val buttons: List<Button>,
    /** In ms since 1970: from then on no answer is taken. */
    val openUntil: Long,
    /** `open`, `answered` or `closed`. */
    val state: String,
    /** The button it was answered with. */
    val answer: String?,
) {
    enum class Kind { TEXT, DATE, CHOICE, TICKS }

    /** [start] is what stands there at first, in the form in which it is sent. */
    data class Field(val id: String, val kind: Kind, val label: String, val options: List<String>, val start: JsonElement)

    data class Button(val id: String, val label: String)

    fun open(nowMs: Long): Boolean = state == "open" && nowMs < openUntil

    /** What a form begins with, by field. */
    val start: Map<String, JsonElement> get() = fields.associate { it.id to it.start }

    /** The fields that still need something, by the server's own rules. */
    fun missing(values: Map<String, JsonElement>): Set<String> = fields.filterNot { valid(it.kind, it.options.size, values[it.id]) }.map { it.id }.toSet()

    companion object {
        private const val MOST_CHARACTERS = 200

        /** Null when anything in it cannot be read, a kind of field that this app does not know among it. */
        fun of(o: JsonObject): QuickCard? = try {
            QuickCard(
                o.text("id"), o.text("title"), o["text"]?.stringOrNull, o.getValue("fields").jsonArray.map { field(it.jsonObject) },
                o.getValue("buttons").jsonArray.map { it.jsonObject }.map { Button(it.text("id"), it.text("label")) }.also { require(it.isNotEmpty()) },
                requireNotNull(ActivityRules.parseIsoMs(o.text("open_until"))), o.text("state"), o["answer"]?.stringOrNull,
            )
        } catch (_: IllegalArgumentException) { null } catch (_: NoSuchElementException) { null }

        private fun field(o: JsonObject): Field {
            val kind = Kind.entries.first { it.name.lowercase() == o.text("kind") }
            val options = if (kind == Kind.CHOICE || kind == Kind.TICKS) o.getValue("options").jsonArray.map { requireNotNull(it.stringOrNull) } else emptyList()
            val none = when (kind) { Kind.TEXT, Kind.DATE -> JsonPrimitive(""); Kind.CHOICE -> JsonNull; Kind.TICKS -> JsonArray(emptyList()) }
            return Field(o.text("id"), kind, o.text("label"), options, o["start"]?.takeIf { valid(kind, options.size, it) } ?: none)
        }

        private fun valid(kind: Kind, options: Int, value: JsonElement?): Boolean = when (kind) {
            Kind.TEXT -> value?.stringOrNull.let { it != null && it.isNotBlank() && it == line(it) }
            Kind.DATE -> value?.stringOrNull.let { it != null && try { LocalDate.parse(it).toString() == it } catch (_: java.time.DateTimeException) { false } }
            Kind.CHOICE -> (value as? JsonPrimitive)?.takeIf { !it.isString }?.intOrNull in 0 until options
            Kind.TICKS -> value is JsonArray && ticks(value).let { it.size == value.size && it.distinct() == it && it.all { i -> i in 0 until options } }
        }

        /** The options that are ticked, by their place. */
        fun ticks(value: JsonElement?): List<Int> = (value as? JsonArray).orEmpty().mapNotNull { (it as? JsonPrimitive)?.takeIf { p -> !p.isString }?.intOrNull }

        /** What was typed or pasted into a field that held [was], as the one line that it takes. What is too much goes from the new words, never from those that were there. */
        fun line(typed: String, was: String = ""): String {
            val plain = typed.map { if (it.isISOControl() || it == '\u2028' || it == '\u2029') ' ' else it }.joinToString("")
            val over = plain.length() - MOST_CHARACTERS
            if (over <= 0) return plain
            val before = plain.commonPrefixWith(was)
            val after = plain.drop(before.length).commonSuffixWith(was.drop(before.length))
            val new = plain.substring(before.length, plain.length - after.length)
            return before + new.substring(0, new.offsetByCodePoints(0, (new.length() - over).coerceAtLeast(0))) + after
        }

        private fun String.length() = codePointCount(0, length)
    }
}

/** An open card as the owner has filled it in. */
data class CardForm(
    /** By field, in the form in which it is sent. */
    val values: Map<String, JsonElement>,
    /** The fields that the last press found empty. */
    val missing: Set<String> = emptySet(),
    /** The button whose answer is on its way. */
    val sending: String? = null,
    /** Why the last press was not taken. */
    val note: String? = null,
)
