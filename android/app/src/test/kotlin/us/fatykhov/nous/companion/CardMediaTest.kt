package us.fatykhov.nous.companion

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import us.fatykhov.nous.companion.data.CardMedia

/** What a card's address may become. The cases of the web's `video.test.ts`, and the pictures. */
class CardMediaTest {
    private val base = "https://nous.example:8443"
    private fun video(raw: String) = CardMedia.video(raw, base)
    private fun picture(raw: String) = CardMedia.picture(raw, base)
    private fun file(raw: String): Pair<String, String?>? = (video(raw) as? CardMedia.File)?.let { it.url.toString() to it.host }

    @Test fun a_file_of_nous_needs_no_press() {
        assertEquals("$base/dashboard/v2/trip/a.mp4" to null, file("/dashboard/v2/trip/a.mp4"))
        assertEquals("$base/dashboard/v2/trip/a.webm?x=1" to null, file("/dashboard/v2/trip/a.webm?x=1"))
        assertEquals("$base/dashboard/v2/trip/my%20clip.mp4" to null, file("/dashboard/v2/trip/my clip.mp4"))
        assertEquals("$base/dashboard/v2/a.mp4" to null, file("$base/dashboard/v2/a.mp4"))
        assertEquals("$base/dashboard/v2/p.png", picture("/dashboard/v2/p.png")?.url.toString())
    }

    @Test fun a_file_elsewhere_names_its_host() {
        assertEquals("https://cdn.example.com/v/clip.MP4" to "cdn.example.com", file("https://cdn.example.com/v/clip.MP4"))
        assertEquals("nous.example", picture("https://nous.example/dashboard/v2/p.png")?.host)   // another port is another server
        assertEquals("cdn.example.com", picture("https://cdn.example.com/picture?id=4")?.host)
    }

    @Test fun a_page_is_built_from_its_id_alone() {
        for (raw in listOf("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10s", "https://youtube.com/watch?v=dQw4w9WgXcQ", "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://youtu.be/dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ?si=abc", "https://www.youtube.com/shorts/dQw4w9WgXcQ"))
            assertEquals(raw, CardMedia.Page("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "YouTube", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"), video(raw))
        for (raw in listOf("https://vimeo.com/76979871", "https://www.vimeo.com/76979871/")) assertEquals(raw, CardMedia.Page("https://vimeo.com/76979871", "Vimeo", "https://player.vimeo.com/video/76979871?dnt=1"), video(raw))
    }

    @Test fun nous_calls_its_picture_of_a_video_by_the_site_and_the_id() {
        assertEquals("youtube-Abcd1234_-f", (video("https://youtu.be/Abcd1234_-f?t=7") as CardMedia.Page).preview)
        assertEquals("vimeo-76979871", (video("https://www.vimeo.com/76979871/") as CardMedia.Page).preview)
    }

    @Test fun anything_else_is_nothing() {
        for (raw in listOf("http://youtu.be/dQw4w9WgXcQ", "javascript:alert(1)", "data:video/mp4;base64,AAAA", "blob:https://x/1", "//youtu.be/dQw4w9WgXcQ",
            "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ", "https://evil.com/watch?v=dQw4w9WgXcQ", "https://user:pw@youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=short", "https://www.youtube.com/watch?v=dQw4w9WgXcQ%22%3E", "https://www.youtube.com/watch?v=dQw4w9WgXcQ\"onload=\"x",
            "https://www.youtube.com/embed/dQw4w9WgXcQ", "https://vimeo.com/76979871/abcdef1234", "https://vimeo.com/channels/staffpicks", "https://example.com/page",
            "https://example.com/clip.mov", "/dashboard/v2/../a2ui/x.mp4", "/dashboard/v2/%2e%2e/x.mp4", "/a2ui/x.mp4", "/dashboard/v2/trip/a.html", "",
            "https://cdn.example.com/${"a".repeat(3000)}.mp4", "/dashboard/v2/.\t./a2ui/x.mp4", "/dashboard/v2/trip/a\n.mp4", "/dashboard/v2/%zz/x.mp4",
            "/dashboard/v2/a%2F..%2F..%2Fa2ui%2Fx.mp4", "/dashboard/v2/..\\..\\a2ui\\x.mp4", "/dashboard/v2/a%5C..%5C..%5Cx.mp4", "/dashboard/v2/trip//a.mp4",
            // An address written out in full gets no further than one that begins with a stroke.
            "$base/conversation/messages?x=.mp4", "$base/dashboard/v2/../../a2ui/x.mp4")) assertNull(raw, video(raw))
        for (raw in listOf("http://a.example/b.jpg", "data:image/png;base64,AA", "/dashboard/v2/../x.png", "/conversation/files/1.png", "$base/conversation/files/1.png",
            "/dashboard/v2/drawing.svg", "https://cdn.example.com/drawing.SVG", "not an address")) assertNull(raw, picture(raw))
    }
}
