package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNull

/** The shared cases of the server and the web, and what this app does with a part that it cannot read. */
class ChatFileTest {
    private val cases = Json.parseToJsonElement(java.io.File(RepoFiles.chatCases, "files.json").readText()).jsonArray.map { it.jsonObject }

    @Test fun every_shared_case_is_read_and_named_as_on_the_web() {
        for (case in cases) {
            val part = case.getValue("part").jsonObject; val name = part.getValue("name").jsonPrimitive.content
            val file = ChatFile.of(part.getValue("type").jsonPrimitive.content, part)!!
            assertEquals(case.getValue("meta").jsonPrimitive.content, file.info, name)
            assertEquals(case.getValue("description").jsonPrimitive.content, file.description, name)
            assertEquals(case["seconds"]?.jsonPrimitive?.int, file.seconds, name)
        }
    }

    private fun of(type: String, json: String) = ChatFile.of(type, Json.parseToJsonElement(json) as JsonObject)
    private val id = "00000000-0000-4000-8000-000000000001"

    @Test fun what_cannot_be_read_is_no_file() {
        assertNull(of("audio", """{"id":"$id","name":"a","size":1}"""), "a kind of tomorrow")
        for (bad in listOf("../../x", "", "$id/..", id.uppercase().replace('0', 'G'))) assertNull(of("file", """{"id":"$bad","name":"a","size":1}"""), bad)
        assertNull(of("file", """{"id":"$id","size":1}""")); assertNull(of("file", """{"id":"$id","name":"a","size":-1}""")); assertNull(of("file", """{"id":"$id","name":"a"}"""))
    }

    @Test fun a_picture_without_its_measures_is_a_file() {
        for (size in listOf("null", "0", "-4")) {
            val file = of("image", """{"id":"$id","name":"a.png","media_type":"image/png","size":5,"width":$size,"height":10,"caption":""}""")
            assertEquals(ChatFile(ChatFile.Kind.FILE, id, "a.png", "image/png", 5, null, null, ""), file, size)
            assertEquals("a.png", file?.description)
        }
    }

    @Test fun a_video_has_a_still_only_with_its_measures_and_keeps_it() {
        fun video(more: String) = of("video", """{"id":"$id","name":"a.mp4","media_type":"video/mp4","size":5,"caption":null$more}""")!!
        val file = video(""","width":1280,"height":720,"seconds":84,"preview":true""")
        assertEquals(listOf<Any?>(true, 84, 1280), listOf(file.preview, file.seconds, file.width))
        assertEquals(file, ChatFile.of("video", file.toJson()))
        for (none in listOf("", ""","width":null,"height":null,"preview":true""", ""","width":1280,"height":720""")) assertEquals(false, video(none).preview, none)
        assertEquals(false, of("image", """{"id":"$id","name":"a.png","size":5,"width":2,"height":2,"preview":true}""")!!.preview)
    }

    @Test fun only_known_kinds_are_opened_in_another_app() {
        fun opened(name: String, type: String = "application/octet-stream") = ChatFile(ChatFile.Kind.FILE, id, name, type, 1, null, null, null).openAs
        assertEquals("application/pdf", opened("report", "application/pdf")); assertEquals("image/png", opened("page.html", "image/png"), "the server has looked into it")
        assertEquals("text/csv", opened("Plan.CSV")); assertEquals(true, opened("a.docx")?.endsWith("wordprocessingml.document"))
        for (name in listOf("app.apk", "page.html", "drawing.svg", "x.zip", "noending", "", "report.pdf")) assertNull(opened(name), name)
    }

    @Test fun a_sound_is_known_by_its_type_or_as_an_old_file_by_its_ending() {
        fun sound(name: String, type: String = "application/octet-stream", kind: ChatFile.Kind = ChatFile.Kind.FILE) = ChatFile(kind, id, name, type, 1, null, null, null).isSound
        for (type in listOf("mpeg", "mp4", "wav", "ogg", "flac")) assertEquals(true, sound("noending", "audio/$type"), type)
        for (name in listOf("a.mp3", "a.M4A", "a.wav", "a.ogg", "a.flac")) assertEquals(true, sound(name), name)
        for (name in listOf("a.txt", "a.apk", "mp3", "a.mp3.exe", "")) assertEquals(false, sound(name), name)
        for (type in listOf("application/pdf", "text/plain")) assertEquals(false, sound("a.mp3", type), "the server has looked into it")
        assertEquals(false, sound("a.mp3", "video/mp4", ChatFile.Kind.VIDEO))
    }

    @Test fun a_size_reads_as_on_the_web() {
        assertEquals(listOf("0 bytes", "1 byte", "999 bytes", "1 KB", "1.5 KB", "1000 KB", "1 MB", "52.4 MB"),
            listOf(0L, 1L, 999L, 1_000L, 1_549L, 999_999L, 1_000_000L, 52_428_800L).map(ChatFile::size))
    }
}
