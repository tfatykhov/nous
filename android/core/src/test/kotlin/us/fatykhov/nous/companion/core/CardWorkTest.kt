package us.fatykhov.nous.companion.core

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.jsonObject
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

/** What a card's bar shows while Nous works and when it ends. */
class CardWorkTest {
    private val start = ActivityRules.parseIsoMs("2026-12-24T10:00:00Z")!!
    private var now = start
    private val s = SurfaceStore { now }

    private fun j(text: String) = Json.parseToJsonElement(text).jsonObject
    private fun card(id: String = "a", meta: String = "{}") = s.apply(null, j("""{"createSurface":{"surfaceId":"$id","catalogId":"c","components":[],"dataModel":{"meta":$meta}}}"""))
    private fun meta(key: String, value: String, id: String = "a") = s.apply(null, j("""{"updateDataModel":{"surfaceId":"$id","path":"/meta/$key","value":$value}}"""))
    private fun stamp(task: String = "t1", label: String = "Check the weather", id: String = "a") =
        meta("pendingAction", """{"id":"weather","label":"$label","at":"2026-12-24T10:00:00Z","timeout_s":300,"subtask_id":"$task"}""", id)
    private fun step(task: String = "t1", step: String = """{"kind":"search","label":"Searching the web"}""", id: String = "a") = s.cardStep(j("""{"surfaceId":"$id","taskId":"$task","step":$step}"""))
    private fun shown(id: String = "a") = s.work(id, now)
    private fun lineAndKind(id: String = "a") = shown(id)!!.let { it.line to it.kind }
    private val between = "Nous is working" to null

    @Test fun aCardAtRestShowsNothing() { card(); assertNull(shown()); assertNull(s.work("unknown", now)) }

    @Test fun theStepStandsOnlyWithItsOwnTask() {
        card(); card("b")
        step()   // no action runs
        stamp(); stamp("t2", "Prune the list", "b")
        assertEquals(between, lineAndKind())
        step("t2")
        assertEquals(between, lineAndKind())
        step()
        assertEquals("Searching the web" to "search", lineAndKind())
        assertEquals(between, lineAndKind("b"))
        assertEquals(CardWork("Check the weather", "Searching the web", "Check the weather. Nous is working", start, "search"), shown())
        step(step = "null")
        assertEquals(between, lineAndKind())
    }

    @Test fun aStepThatCannotBeReadIsIgnored() {
        card(); stamp()
        for (event in listOf("{}", """{"surfaceId":"a"}""", """{"surfaceId":7,"taskId":"t1"}""", """{"surfaceId":"gone","taskId":"t1","step":{"kind":"search","label":"x"}}""")) s.cardStep(j(event))
        for (odd in listOf("7", "[]", """{"kind":"search"}""", """{"kind":3,"label":"x"}""", """{"kind":"search","label":" "}""")) { step(); step(step = odd); assertEquals(between, lineAndKind(), odd) }
    }

    @Test fun aStepNeverCountsAsAnUpdate() {
        card(); stamp(); s.apply(7, j("""{"updateDataModel":{"surfaceId":"a","path":"/x","value":1}}"""))
        val before = Triple(s.lastSeq, s.surfaces["a"], s.updatedAt["a"])
        now += 5_000; step()
        assertEquals(before, Triple(s.lastSeq, s.surfaces["a"], s.updatedAt["a"])); assertNull(s.done["a"])
    }

    @Test fun theStepGoesWithWhatItBelongsTo() {
        fun gone(what: String, how: () -> Unit) {
            card(); stamp(); s.connection = Connection.LIVE; step(); assertEquals("search", lineAndKind().second, what)
            how(); card(); stamp(); assertEquals(between, lineAndKind(), what)
        }
        gone("another task") { stamp("t9") }
        gone("the end of the task") { meta("pendingAction", "null") }
        gone("the card") { s.apply(null, j("""{"deleteSurface":{"surfaceId":"a"}}""")) }
        gone("a list without the card") { s.pruneAbsent(emptySet()) }
        gone("the connection") { s.connection = Connection.ERROR }
        gone("a new start of the stream") { s.resync() }
    }

    @Test fun anActionEndsWithItsNameAndItsTime() {
        card(meta = """{"composedAt":"2026-12-24T09:00:00Z"}"""); stamp(); now += 48_000
        s.apply(null, j("""{"deleteSurface":{"surfaceId":"a"}}""")); card(meta = """{"composedAt":"2026-12-24T10:00:40Z"}""")
        assertEquals(CardWork("Updated", "Check the weather, 48s", "Updated"), shown())
        now += 3_999; assertTrue(s.counts("a", now)); assertNotNull(shown())
        now += 1; assertNull(shown())
    }

    @Test fun aFailureStaysUntilItIsClosedOrTheNextAction() {
        card(); stamp(); meta("pendingAction", "null"); meta("actionError", "\"The forecast was unavailable.\"")
        val failed = CardWork("Update failed", "The forecast was unavailable.", "Update failed. The forecast was unavailable.", failed = true)
        now += 3_600_000; assertEquals(failed, shown())
        s.dismissProblem("a"); assertNull(shown())
        stamp("t2"); meta("pendingAction", "null")   // the same words for the next one are news again
        assertEquals(failed, shown())
        s.beginActivity("a", ActivityKind.REFRESH, "refresh"); s.endActivity("a", false)
        assertNull(shown())
    }

    @Test fun anActionThatBringsNothingSaysSo() {
        card(); stamp(); now += 300_000
        assertEquals(CardWork("No update came", "Check the weather", "No update came. Check the weather", failed = true), shown())
        s.dismissProblem("a"); assertNull(shown())
    }

    @Test fun aPressDuringAnActionDoesNotHideThatItBringsNothing() {
        card(); stamp()
        s.endActivityIf("a", s.beginActivity("a", ActivityKind.SEND, "button"), false)
        now += 300_000
        assertEquals("No update came", shown()?.title)
    }

    @Test fun aRefusedActionSaysWhyAndAnOldReplyChangesNothing() {
        card()
        val old = s.beginActivity("a", ActivityKind.ACT, "weather", "Check the weather"); val token = s.beginActivity("a", ActivityKind.ACT, "weather", "Check the weather")
        s.failActivity("a", old, "too late"); s.giveUp("a", old)
        assertEquals("Check the weather", shown()?.title)
        s.failActivity("a", token, "HTTP 500")
        assertEquals("Update failed" to "HTTP 500", shown()?.let { it.title to it.line })
    }

    @Test fun aRefreshThatBringsNothingGivesUp() {
        card()
        val token = s.beginActivity("a", ActivityKind.REFRESH, "refresh"); s.holdForModel("a", token, 5)
        assertEquals("Refreshing", shown()?.title)
        s.giveUp("a", token)
        assertEquals("No update came" to "Refreshing", shown()?.let { it.title to it.line })
        stamp(); assertEquals("Check the weather", shown()?.title)
    }

    @Test fun aPlainButtonShowsOnlyWhenItTakesLongAndEndsWithTheAnswer() {
        card()
        val quick = s.beginActivity("a", ActivityKind.SEND, "b", "Approve"); now += 999
        assertNull(shown()); s.endSend("a", quick, "Sent to Nous"); assertNull(shown())
        val slow = s.beginActivity("a", ActivityKind.SEND, "b", "Approve"); now += 1_000
        assertEquals("Approve", shown()?.title); now += 2_000
        s.endSend("a", slow, "Sent to Nous")
        assertEquals(CardWork("Sent to Nous", "Approve, 3s", ""), shown())
        now += 4_000; assertNull(shown())
    }

    @Test fun aLateAnswerDoesNotStandOnTheCardThatCameInItsPlace() {
        fun ask(nonce: String) = s.apply(null, j("""{"createSurface":{"surfaceId":"a","catalogId":"c","components":[],"metadata":{"extensions":{"com_nous_nonce":"$nonce"}}}}"""))
        for (next in listOf("n1", "n2")) {
            ask("n1"); s.awaitReply("a"); val token = s.beginActivity("a", ActivityKind.SEND, "b", "Approve"); now += 5_000
            ask(next)
            s.replied("a"); s.endSend("a", token, "Sent to Nous")
            assertEquals(if (next == "n1") "Sent to Nous" else null, shown()?.title, next)
        }
    }

    @Test fun closingAFailureClosesAllOfIt() {
        card(); stamp(); meta("actionError", "\"It took too long.\""); now += 300_000
        assertEquals("It took too long.", shown()?.line)
        s.dismissProblem("a"); assertNull(shown())
    }

    @Test fun theReasonOfTheServerIsShownAlsoWhenTheWaitWasOverBefore() {
        card(); val token = s.beginActivity("a", ActivityKind.ACT, "weather", "Check the weather"); s.holdForStamp("a", token); s.giveUp("a", token)
        assertEquals("No update came", shown()?.title)
        meta("actionError", "\"The forecast was unavailable.\"")
        assertEquals("The forecast was unavailable.", shown()?.line)
        s.dismissProblem("a"); assertNull(shown())
    }

    @Test fun anotherUpdateLongAfterAnActionIsNotItsOwn() {
        card(); stamp(); now += 7_200_000
        meta("composedAt", "\"2026-12-24T12:00:00Z\""); meta("pendingAction", "null")
        assertNull(shown())
    }

    @Test fun aQuickPressLeavesTheRunningActionInView() {
        card(); stamp(); s.beginActivity("a", ActivityKind.SEND, "b", "Approve")
        assertEquals("Check the weather", shown()?.title)
    }
}
