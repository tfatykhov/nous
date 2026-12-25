@file:OptIn(kotlinx.coroutines.ExperimentalCoroutinesApi::class)

package us.fatykhov.nous.companion.core

import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.test.StandardTestDispatcher
import kotlinx.coroutines.test.TestScope
import kotlinx.coroutines.test.advanceTimeBy
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runCurrent
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import org.junit.Rule
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException
import kotlin.random.Random
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

/** Which reply is read aloud by itself, with the app's own chat and a stand-in for Nous that keeps a list like the real one. */
class ReadRepliesTest {
    @get:Rule val folder = TemporaryFolder()

    private class Row(val id: Long, val role: String, val replyTo: Long?, val clientId: String?, var status: String, var ready: Boolean = false, val card: JsonObject? = null, /** When it could be read first. */ var readyAt: Long? = null)

    private inner class Nous(val time: () -> Long, val chance: Random? = null) : Http {
        val rows = mutableListOf<Row>()
        private val rev = MutableStateFlow(0)
        private var last = 0L
        /** The replies that were asked for from here, each with the number of its press. */
        val ours = HashMap<Long, Int>()
        var press = 0
        /** How the next requests to send end, instead of being taken. */
        val refusals = ArrayDeque<Http.Response?>()
        val sent = mutableListOf<JsonObject>()
        /** How long the answer to a next step takes. */
        var slow = 0L
        /** Nothing gets through. */
        var lost = false
        var onSent = {}
        var start = 0L

        fun changed() { rev.value++ }
        fun ask(clientId: String?): Row {
            val question = Row(++last, "user", null, clientId, "done").also { rows += it }
            return Row(++last, "assistant", question.id, null, "running").also { rows += it; changed() }
        }
        fun card(part: JsonObject): Row = ask(null).also { rows.remove(it); rows += Row(it.id, "assistant", it.replyTo, null, "done", card = part); changed() }
        fun ready(row: Row) { row.ready = true; row.readyAt = row.readyAt ?: time(); changed() }
        fun end(row: Row, status: String = "done") { row.status = status; row.ready = false; row.readyAt = row.readyAt ?: time(); changed() }
        val writes get() = rows.lastOrNull { it.status == "running" }

        private suspend fun way() {
            if (lost) throw IOException("lost")
            chance?.let { delay(it.nextLong(400)); if (it.nextInt(12) == 0) throw IOException("lost") } }
        private fun res(status: Int, body: String) = Http.Response(status, body, emptyMap())

        override suspend fun get(path: String): Http.Response {
            way()
            fun of(name: String) = Regex("[?&]$name=([^&]*)").find(path)?.groupValues?.get(1)
            val seen = of("seen")?.toInt()
            val news = seen == null || withTimeoutOrNull(20_000) { rev.first { it != seen } } != null
            val list = if (!news) emptyList() else rows.filter { it.id > (of("after")?.toLong() ?: 0) }.take(of("limit")?.toInt() ?: 50)
            val body = """{"rev":"${rev.value}","start":${if (start == 0L) null else start},"reset":false,"more":false,"messages":[${list.joinToString(",", transform = ::written)}]}"""
            way()
            return res(200, body)
        }

        private fun written(m: Row): String {
            val part = m.card ?: """{"type":"text","text":"Words of ${m.id}."}"""
            return """{"id":${m.id},"role":"${m.role}","origin":"companion","status":"${m.status}","reply_to":${m.replyTo},"client_id":${m.clientId?.let { "\"$it\"" }},"session":"s",
                "at":"2030-01-02T10:00:00+00:00","activity":null,"parts":[$part]${if (m.ready) ""","voice_ready":true""" else ""}${if (m.role == "assistant" && m.status == "done") ""","next":["Go on"]""" else ""}}"""
        }

        override suspend fun postJson(path: String, body: String): Http.Response {
            val mine = press
            way()
            if (path.endsWith("/stop")) { rows.first { it.id == path.split("/")[3].toLong() }.let { if (it.status == "running") end(it, "stopped") }; way(); return res(200, "{}") }
            val o = Json.parseToJsonElement(body).jsonObject
            sent += o
            if (refusals.isNotEmpty()) return refusals.removeFirst() ?: throw IOException("lost")
            val key = o["client_id"]?.stringOrNull ?: o["card"]?.jsonObject?.let { "card:" + it["id"]!!.stringOrNull } ?: ("next:" + o["next"]!!.jsonObject["message"])
            val before = rows.firstOrNull { it.clientId == key }
            val reply = if (before != null) rows.first { it.replyTo == before.id } else ask(key)
            ours[reply.id] = mine
            onSent()
            if ("next" in o) delay(slow)
            way()
            return res(202, """{"id":${reply.id}}""")
        }
        override suspend fun putJson(path: String, body: String) = error("not asked for")
        override suspend fun delete(path: String) = error("not asked for")
        override suspend fun stream(path: String, onOpen: () -> Unit, onChunk: (String) -> Unit) {}
    }

    private class Voice : ReplyReader {
        override var reading: Long? = null
        override var byItself = false
        override var readsRunning: Boolean? = true
        val begun = mutableListOf<Pair<Long, Boolean>>()
        var hushed = 0
        var onBegin: (Long, List<String>, Boolean) -> Unit = { _, _, _ -> }
        override fun begin(reply: Long, texts: List<String>, running: Boolean) {
            onBegin(reply, texts, running)
            begun += reply to running
            if (reading == null) { reading = reply; byItself = true }
        }
        override fun hush() { if (reading != null) hushed++; reading = null; byItself = false }
        fun byHand(reply: Long) { reading = reply; byItself = false }
    }

    private inner class Device(private val test: TestScope, chance: Random? = null, name: String = "chat.json") {
        val nous = Nous({ test.currentTime }, chance)
        val voice = Voice()
        var on = true
        var waits = false
        private val file = File(folder.root, name)
        lateinit var replies: ReadReplies
        var chat: Chat = start()
        fun start(): Chat {
            lateinit var chat: Chat
            chat = Chat(nous, file, test.backgroundScope, StandardTestDispatcher(test.testScheduler), { test.currentTime }, { true }, onPressed = { replies.pressed(it) })
            replies = ReadReplies({ chat }, test.backgroundScope, voice, { on }) { waits = it }
            chat.onChange { replies.look() }
            return chat
        }
        fun open() { replies.back(); chat.onScreen(true); settle() }
        fun leave() { chat.onScreen(false); replies.left(); voice.hush(); settle() }
        fun send(text: String = "What is open?") { nous.press++; chat.draft = text; chat.send(); settle() }
        fun switch(to: Boolean) { on = to; if (!to) replies.off() }
        fun settle(ms: Long = 400) { test.advanceTimeBy(ms); test.runCurrent() }
        fun ready(row: Row = nous.writes!!) { nous.ready(row); settle() }
        fun end(row: Row = nous.writes!!, status: String = "done") { nous.end(row, status); settle() }
        val begun get() = voice.begun.toList()
    }

    private fun on(work: Device.() -> Unit) = runTest { Device(this).apply { open(); work() } }

    @Test fun switched_off_nothing_is_read() = on { on = false; send(); assertFalse(waits); ready(); end(); assertEquals(emptyList(), begun) }

    @Test fun the_reply_to_ones_own_message_is_read_once_and_before_its_end() = on {
        send(); val reply = nous.writes!!
        assertTrue(waits); assertEquals(emptyList(), begun)
        ready(); assertEquals(listOf(reply.id to true), begun); assertFalse(waits, "the reading itself keeps the screen on")
        end(); voice.hush(); settle(30_000)
        assertEquals(listOf(reply.id to true), begun, "Stop does not let it begin anew")
        send(); end(); assertEquals(2, begun.size, "the switch stays on")
    }

    @Test fun with_the_voice_of_the_device_it_is_read_at_its_end() = on {
        voice.readsRunning = false
        var said = emptyList<String>(); voice.onBegin = { _, texts, _ -> said = texts }
        send(); val reply = nous.writes!!; ready(); assertEquals(emptyList(), begun)
        end(); assertEquals(listOf(reply.id to false), begun); assertEquals(listOf("Words of ${reply.id}."), said)
    }

    @Test fun replies_to_others_and_replies_that_did_not_end_well_are_silent() = on {
        nous.ask("another-device"); settle(); ready(); end()
        for (status in listOf("failed", "stopped", "interrupted")) { send(); end(status = status); assertFalse(waits, status) }
        assertEquals(emptyList(), begun)
    }

    @Test fun after_a_new_start_of_the_app_nothing_speaks() = on {
        send(); chat.onScreen(false)
        chat = start(); open()
        ready(); end(); assertEquals(emptyList(), begun)
        send(); ready(); assertEquals(1, begun.size)
    }

    @Test fun only_the_last_of_two_messages_is_read() = on {
        send("One"); val first = nous.writes!!; send("Two"); val second = nous.writes!!
        ready(first); end(first); assertEquals(emptyList(), begun)
        ready(second); assertEquals(listOf(second.id to true), begun)
    }

    @Test fun a_message_ends_what_is_read_but_not_with_the_switch_off() = on {
        send(); ready(); val first = voice.reading; send(); assertEquals(null, voice.reading, "$first")
        voice.byHand(1); switch(false); assertEquals(1, voice.reading, "begun by a press")
        send(); assertEquals(1, voice.reading)
        voice.hush(); switch(true); send(); ready(); assertTrue(voice.byItself); switch(false); assertEquals(null, voice.reading)
    }

    @Test fun switching_off_or_a_new_chat_forgets_what_was_waited_for() = on {
        send(); switch(false); switch(true); assertFalse(waits); end()
        send(); val reply = nous.writes!!; chat.draft = "/new"; nous.refusals += null; chat.send(); settle(0); assertFalse(waits); end(reply)
        assertEquals(emptyList(), begun)
    }

    @Test fun send_again_reads_it_once() = on {
        repeat(20) { nous.refusals += null }
        send(); settle(70_000)
        assertTrue(chat.entries.single().setAside); assertFalse(waits)
        nous.refusals.clear(); chat.retry(chat.entries.single().clientId); settle(); assertTrue(waits)
        ready(); end(); assertEquals(1, begun.size)
    }

    @Test fun a_question_whose_reply_failed_is_read_when_it_is_sent_again() = on {
        send(); end(status = "failed"); nous.press++; chat.sendAgain("What is open?"); settle()
        ready(); assertEquals(listOf(nous.writes!!.id to true), begun)
    }

    @Test fun a_refused_message_is_not_waited_for() = on {
        nous.refusals += Http.Response(413, """{"error":{"code":"TOO_LONG","message":"Too long."}}""", emptyMap())
        send(); assertNotNull(chat.entries.single().refusal); assertFalse(waits)
    }

    @Test fun a_next_step_and_an_answer_to_a_card_are_read_when_nous_has_taken_them() = on {
        send(); end(); voice.hush(); val offer = nous.rows.last().id
        chat.takeStep(offer, "Go on") {}; settle(); val step = nous.writes!!
        ready(); assertEquals(step.id to true, begun.last()); end(); voice.hush()

        val part = Json.parseToJsonElement(File(RepoFiles.chatCases, "cards.json").readText()).jsonArray.first().jsonObject.getValue("part").jsonObject
        val row = nous.card(part); settle()
        val card = chat.messages.last().parts.filterIsInstance<ChatPart.Card>().single().card
        chat.answer(row.id, card, card.buttons[0]); settle(); val answer = nous.writes!!
        ready(); assertEquals(answer.id to true, begun.last()); assertEquals(3, begun.size)
    }

    @Test fun a_step_that_was_pressed_elsewhere_is_not_read_here() = on {
        send(); end(); voice.hush(); val offer = nous.rows.last().id; val before = begun
        nous.refusals += Http.Response(409, """{"error":{"code":"STEP_TAKEN","message":"Taken."}}""", emptyMap())
        chat.takeStep(offer, "Go on") {}; nous.ask("next:$offer"); settle(); ready(); end()
        assertEquals(before, begun)
    }

    @Test fun the_late_answer_to_a_step_does_not_push_aside_what_came_after_it() = on {
        send(); end(); voice.hush(); val offer = nous.rows.last().id
        nous.slow = 2_000
        chat.takeStep(offer, "Go on") {}; settle(); val step = nous.writes!!
        send("Something else"); val last = nous.writes!!; settle(3_000)
        end(step); assertEquals(1, begun.size); ready(last); assertEquals(last.id to true, begun.last()); end(); voice.hush()
        chat.takeStep(nous.rows.last().id, "Go on") {}; settle(); switch(false); switch(true); settle(3_000); end()
        assertEquals(2, begun.size, "switched off meanwhile")
    }

    @Test fun stopping_the_reply_ends_its_reading() = on {
        send(); ready(); assertTrue(voice.byItself); chat.stop(); assertEquals(null, voice.reading)
        settle(); send(); settle(1_000); val second = nous.writes!!
        chat.stop(); settle(0); second.ready = true; nous.changed(); settle(1_000)
        assertEquals("stopped", second.status); assertEquals(1, begun.size)
    }

    @Test fun what_got_ready_while_the_chat_was_left_is_silent_and_what_did_not_is_read() = on {
        send(); leave(); nous.ready(nous.writes!!); settle(5_000); open(); assertFalse(waits); end(); assertEquals(emptyList(), begun)
        send(); leave(); nous.end(nous.writes!!); open(); assertEquals(emptyList(), begun)
        send(); leave(); settle(30_000); open(); assertTrue(waits); assertEquals(emptyList(), begun)
        ready(); assertEquals(1, begun.size, "the first answer after coming back does not wait for news")
    }

    @Test fun nothing_is_said_behind_another_screen_that_reads_the_list_too() = on {
        send(); leave(); chat.onScreen(true); settle(2_000); ready(); assertEquals(emptyList(), begun)
        chat.onScreen(false); open(); end(); assertEquals(emptyList(), begun, "it was ready before")
    }

    @Test fun a_step_whose_answer_comes_after_the_return_is_silent_when_its_reply_was_ready_by_then() = on {
        send(); end(); voice.hush(); nous.slow = 20_000
        chat.takeStep(nous.rows.last().id, "Go on") {}; settle(); leave(); nous.end(nous.writes!!); settle(1_000); open()
        settle(30_000); assertEquals(1, begun.size); assertFalse(waits)
    }

    @Test fun a_step_whose_answer_comes_after_its_reply_is_silent() = on {
        send(); end(); voice.hush(); nous.slow = 5_000
        chat.takeStep(nous.rows.last().id, "Go on") {}; settle(); ready()
        voice.byHand(nous.writes!!.id); settle(); voice.hush()
        settle(10_000); end(); assertEquals(1, begun.size, "it was read by hand and stopped"); assertFalse(waits)
    }

    @Test fun what_is_sent_after_coming_back_is_read_also_when_the_first_list_brings_its_reply() = on {
        send(); end(); voice.hush(); leave(); nous.lost = true; open()
        nous.press++; chat.draft = "And now?"; chat.send(); settle(0)
        nous.onSent = { nous.end(nous.writes!!) }; nous.lost = false; settle(60_000)
        assertEquals(2, begun.size)
    }

    @Test fun another_conversation_ends_the_waiting() = on {
        send(); assertTrue(waits); nous.start = nous.writes!!.id + 1; nous.changed(); settle(); assertFalse(waits)
    }

    @Test fun while_the_voice_is_not_known_it_stays_silent_for_good() = on {
        voice.readsRunning = null; send(); ready(); voice.readsRunning = true; end(); assertEquals(emptyList(), begun)
    }

    @Test fun a_switch_that_went_off_unseen_counts() = on { send(); on = false; ready(); assertEquals(emptyList(), begun); assertFalse(waits) }

    @Test fun the_screen_waits_five_minutes_and_the_reply_longer() = on {
        send(); settle(299_000); assertTrue(waits); settle(2_000); assertFalse(waits)
        ready(); assertEquals(1, begun.size)
    }

    /** Any order of what the owner, Nous and the network do. */
    @Test fun in_any_order_only_the_last_own_message_speaks_and_at_most_once() {
        for (seed in 1..300) runTest {
            val chance = Random(seed)
            val d = Device(this, chance, "chat-$seed.json")
            var wanted = false; var left: Long? = null; val away = mutableListOf<LongRange>(); val steps = mutableListOf<String>()
            fun note() = "seed $seed: $steps"
            d.voice.onBegin = { reply, texts, running ->
                val row = d.nous.rows.first { it.id == reply }
                assertEquals(d.nous.press, d.nous.ours[reply], "not the last own message, ${note()}")
                assertTrue(wanted && d.on, "sent with the switch off, ${note()}")
                assertTrue(left == null, "the chat is not there, ${note()}")
                assertTrue(d.begun.none { it.first == reply }, "a second time, ${note()}")
                assertTrue(row.readyAt != null && row.status in setOf("running", "done") && (d.voice.readsRunning == true || !running) && (running || texts.isNotEmpty()), "not ready, ${note()}")
                assertTrue(away.none { row.readyAt!! in it }, "it got ready while away, ${note()}")
            }
            d.voice.readsRunning = chance.nextInt(4) > 0
            d.open()
            fun come() { left?.let { away += it..currentTime }; left = null; d.open() }
            repeat(40) {
                val writes = d.nous.rows.filter { it.status == "running" }.randomOrNull(chance)
                val what = chance.nextInt(14)
                steps += "$what@$currentTime"
                when (what) {
                    0, 1, 2 -> if (left == null) { wanted = d.on; d.send("Message $it") }
                    3 -> d.chat.messages.lastOrNull()?.let { m -> if (left == null && d.chat.offers(m.id) { false }) {
                        val was = d.chat.step; d.chat.takeStep(m.id, "Go on") {}
                        if (d.chat.step !== was) { d.nous.press++; wanted = d.on }   // not while one is on its way
                    } }
                    4, 5 -> writes?.let(d.nous::ready)
                    6, 7 -> writes?.let { d.nous.end(it, if (chance.nextInt(4) == 0) "failed" else "done") }
                    8 -> { d.switch(!d.on); wanted = false }
                    9 -> if (left == null) { d.leave(); left = currentTime - 400 } else come()
                    10 -> d.voice.hush()
                    11 -> d.nous.ask("elsewhere-$it")
                    12 -> if (left == null) d.chat.stop()
                    13 -> if (left == null) d.nous.rows.firstOrNull { it.status == "done" && it.role == "assistant" }?.let { d.voice.byHand(it.id) }
                }
                d.settle(chance.nextLong(3_000))
            }
            // And in the end it is not silent for good.
            if (left != null) come()
            if (!d.on) d.switch(true)
            d.nous.rows.filter { it.status == "running" }.forEach { d.nous.end(it) }
            d.settle(180_000); d.voice.hush()
            val before = d.begun.size
            wanted = true; d.send("The last"); d.settle(120_000)
            d.nous.ready(d.nous.writes!!); d.settle(60_000); d.nous.end(d.nous.writes!!); d.settle(120_000)
            assertEquals(before + 1, d.begun.size, "the last one was not read, ${note()}")
        }
    }
}
