"""F127: the owner's chat outlives a restart of the server (nous/heart/chat_transcript.py).

A ``Process`` is what one run of the server holds: real brain, heart, cognitive layer, runner, chat, event bus, session
monitor and summarizer on the shared database; only the model is faked. A second one with the same agent is a restart.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import groupby
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update

from nous.api.anthropic_client import StreamEvent
from nous.api.attachment_store import persist_attachment
from nous.api.models import ApiResponse, Attachment, Conversation, Message
from nous.api.owner_chat import OwnerChat
from nous.api.runner import AgentRunner
from nous.brain import Brain
from nous.cognitive import CognitiveLayer
from nous.cognitive.action_gate import ActionGate
from nous.cognitive.ledger_store import detail_text
from nous.config import Settings
from nous.events import EventBus
from nous.handlers.chat_repair import _missing, repair
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.handlers.session_monitor import SessionTimeoutMonitor
from nous.handlers.sleep_handler import SleepHandler
from nous.heart import Heart
from nous.heart.chat_transcript import (
    FAILED_REPLY,
    PRESSED_STEP,
    PRESSED_STEP_GATE,
    STOPPED_REPLY,
    ChatTurn,
    pressed_step,
    transcript_lines,
)
from nous.main import _resume_owner_chat
from nous.observability.tool_calls import REPLY_TEXT_MAX_CHARS, TRIGGER_TEXT_MAX_CHARS
from nous.storage.models import A2uiSurface, AgentTurnLog, ChatMessage, Episode, Fact

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_only]

SUMMARY = {"title": "Garden plan", "summary": "They planned a garden.", "key_points": [], "candidate_facts": []}

RUNNING = {
    "seconds": 3.0,
    "items": [
        {"kind": "search", "label": "Searching the web", "detail": None, "state": "running", "seconds": 3.0, "count": 1}
    ],
}


class Model:
    """Answers a chat turn with the next round of ``script`` or "re: <message>", any other call with the summary."""

    def __init__(self) -> None:
        self.chats: list[list[tuple[str, str]]] = []
        self.prompts: list[str] = []
        self.script: list[list[Any]] = []
        self.waits = asyncio.Event()

    async def stream(self, payload: dict[str, Any], **_kw: Any):
        seen = [(m["role"], _flat(m["content"])) for m in payload["messages"]]
        self.chats.append(seen)
        if self.script:
            for event in self.script.pop(0):
                if event == "wait":  # until the turn is stopped
                    self.waits.set()
                    await asyncio.Event().wait()
                if isinstance(event, Exception):
                    raise event
                yield event
            return
        yield StreamEvent(type="text_delta", text=f"re: {seen[-1][1]}")
        yield StreamEvent(type="done", stop_reason="end_turn")

    async def call(self, payload: dict[str, Any], **_kw: Any) -> ApiResponse:
        self.prompts.append(_flat(payload["messages"][-1]["content"]))
        return ApiResponse(content=[{"type": "text", "text": json.dumps(SUMMARY)}], stop_reason="end_turn", usage={})

    async def close(self) -> None: ...


def _flat(content: Any) -> str:
    return content if isinstance(content, str) else "".join(b.get("text", "") for b in content)


class Process:
    def __init__(self, db: Any, embeddings: Any, agent: str) -> None:
        self.db = db
        self.settings = Settings(
            _env_file=None,
            ANTHROPIC_API_KEY="test-key",
            agent_id=agent,
            telegram_chat_id="42",
            companion_chat_enabled=True,
            session_idle_timeout=1800,
            episode_chunks_enabled=False,
        )
        self.model, self.bus = Model(), EventBus()
        self.brain = Brain(db, self.settings, embeddings)
        self.heart = Heart(db, self.settings, embeddings, owns_embeddings=False)
        self.cognitive = CognitiveLayer(self.brain, self.heart, self.settings, "", bus=self.bus)
        self.summarizer = EpisodeSummarizer(self.heart, self.brain, self.settings, self.bus, self.model)
        self.monitor = SessionTimeoutMonitor(self.bus, self.settings, cognitive=self.cognitive, heart=self.heart)
        self.runner = AgentRunner(self.cognitive, self.brain, self.heart, self.settings)
        dispatcher = MagicMock()
        dispatcher.available_tools.return_value = []
        self.runner.set_dispatcher(dispatcher)
        self.runner._api = self.model
        self.runner._session_monitor = self.monitor
        self.monitor._runner = self.runner
        self.chat = OwnerChat(database=db, settings=self.settings, runner=self.runner, guard=MagicMock())

    async def start(self) -> Process:
        await self.bus.start()
        await _resume_owner_chat(self.heart, self.monitor)
        return self

    async def say(self, message: str) -> str:
        """One turn of the chat, to its end. The session it ran in."""
        reply = await self.chat.send(message, None)
        turn = self.chat._turns[reply]
        await turn.task
        return turn.session_id

    async def episode(self, session_id: str) -> Episode:
        async with self.db.session() as s:
            found = await s.scalars(
                select(Episode).where(Episode.agent_id == self.settings.agent_id, Episode.session_id == session_id)
            )
            return found.one()


@pytest.fixture
async def world(db, mock_embeddings):
    """Makes processes of one agent."""
    agent = f"restart-{uuid4().hex}"
    made: list[Process] = []

    async def process() -> Process:
        made.append(Process(db, mock_embeddings, agent))
        return await made[-1].start()

    yield process
    for p in made:
        await p.bus.stop()


async def put(
    p: Process,
    session_id: str,
    question: list | str,
    answer: list | str,
    *,
    status: str = "done",
    ago: float = 0,
    steps: dict | None = None,
    took: float = 0,
) -> int:
    """A stored turn, ``ago`` seconds old. The id of its reply."""
    at = datetime.now(UTC) - timedelta(seconds=ago)

    def parts(said: list | str) -> list:
        return [{"type": "text", "text": said}] if isinstance(said, str) else said

    async with p.db.session() as s:
        row = {"agent_id": p.settings.agent_id, "origin": "companion", "session_id": session_id, "created_at": at}
        asked = ChatMessage(role="user", parts=parts(question), updated_at=at, **row)
        s.add(asked)
        await s.flush()
        reply = ChatMessage(
            role="assistant",
            parts=parts(answer),
            status=status,
            steps=steps,
            reply_to=asked.id,
            updated_at=at + timedelta(seconds=took),
            **row,
        )
        s.add(reply)
        await s.commit()
        return reply.id


async def open_episode(p: Process, session_id: str, *, ago_hours: float = 0) -> None:
    async with p.db.session() as s:
        s.add(
            Episode(
                agent_id=p.settings.agent_id,
                session_id=session_id,
                summary="hi",
                started_at=datetime.now(UTC) - timedelta(hours=ago_hours),
            )
        )
        await s.commit()


def said(messages: list[Message]) -> list[tuple[str, str]]:
    return [(m.role, m.content) for m in messages]


# ---- the reader ------------------------------------------------------------------------------------------------------


async def test_turns_are_read_whole_with_mentions_for_what_is_not_text(world):
    p = await world()
    chart = {"kind": "figures", "title": "Rain", "items": [{"label": "secret", "value": "1"}]}
    await put(
        p,
        "s",
        [{"type": "text", "text": "Look"}, {"type": "image", "name": "bed.png", "caption": "no"}],
        [
            {"type": "text", "text": "Here"},
            {"type": "chart", "chart": chart},
            {"type": "card", "title": "Which bed?", "fields": [], "buttons": []},
            {"type": "surface", "surface_id": "x", "title": "Planner", "kind": "app"},
            {"type": "web_media", "kind": "video", "title": "Digging", "url": "https://example.com/v"},
            {"type": "something new"},
        ],
        steps={"seconds": 1, "items": [{"kind": "think"}, {"kind": "chart"}]},
    )
    await put(p, "s", "Stop here", "Half an ans", status="stopped")
    await put(p, "s", "And now", [], status="failed")
    await put(p, "s", "hidden", "hidden", status="deleted")
    await put(p, "s", "current question", [], status="running")
    await put(p, "other", "elsewhere", "elsewhere")

    turns = await p.heart.chat_transcript.turns("s")

    assert [(t.user, t.assistant, t.used_tools) for t in turns] == [
        (
            "Look\n\n[Picture: bed.png]",
            "Here\n\n[Chart: Rain]\n\n[Card: Which bed?]\n\n[Card: Planner]\n\n[Web media: Digging]",
            True,
        ),
        ("Stop here", f"Half an ans\n\n{STOPPED_REPLY}", False),
        ("And now", FAILED_REPLY, False),
    ]
    assert transcript_lines(turns[1:2], 6) == ["User: Stop h", "Assistant: Half a"]


async def test_another_agent_and_a_session_without_rows_give_nothing(world, db, mock_embeddings):
    p = await world()
    await put(p, "s", "Hello", "Hi")
    stranger = Process(db, mock_embeddings, f"other-{uuid4().hex}")

    assert await stranger.heart.chat_transcript.turns("s") == []
    assert await p.heart.chat_transcript.turns("goal-session") == []
    assert await stranger.heart.chat_transcript.open_sessions() == []


async def test_what_a_closed_episode_holds_is_read_only_when_asked(world):
    p = await world()
    await put(p, "s", "Old", "Old reply", ago=600)
    async with p.db.session() as s:
        s.add(
            Episode(
                agent_id=p.settings.agent_id,
                session_id="s",
                summary="x",
                active=False,
                ended_at=datetime.now(UTC) - timedelta(seconds=300),
            )
        )
        await s.commit()
    await put(p, "s", "New", "New reply")

    assert [t.user for t in await p.heart.chat_transcript.turns("s")] == ["New"]
    assert [t.user for t in await p.heart.chat_transcript.turns("s", whole=True)] == ["Old", "New"]


# ---- a restart -------------------------------------------------------------------------------------------------------


async def test_after_a_restart_the_next_message_sees_the_earlier_ones_once(world):
    before = await world()
    session = await before.say("Which soil do tomatoes like?")
    await before.say("Remember this: the bed is two metres long")

    after = await world()
    assert await after.say("How many plants fit?") == session

    assert after.model.chats == [
        [
            ("user", "Which soil do tomatoes like?"),
            ("assistant", "re: Which soil do tomatoes like?"),
            ("user", "Remember this: the bed is two metres long"),
            ("assistant", "re: Remember this: the bed is two metres long"),
            ("user", "How many plants fit?"),
        ]
    ]
    meta = after.cognitive._session_metadata[session]
    untouched = before.cognitive._session_metadata[session]
    assert meta.transcript[:4] == untouched.transcript
    assert len(meta.transcript) == 6 and meta.turn_count == 3
    assert meta.has_explicit_remember
    assert meta.total_user_chars == untouched.total_user_chars + len("How many plants fit?")
    assert after.cognitive._active_episodes[session] == before.cognitive._active_episodes[session]


def round_of(*texts: str, tool: str | None = None) -> list[StreamEvent]:
    """One answer of the model: its text in pieces, then a tool call or the end."""
    events = [StreamEvent(type="text_delta", text=t) for t in texts]
    if tool:
        events += [
            StreamEvent(type="tool_start", tool_name=tool, tool_id=f"t-{uuid4().hex}", block_index=1),
            StreamEvent(type="tool_input_delta", text='{"content": "secret input"}', block_index=1),
            StreamEvent(type="block_stop", block_index=1),
        ]
    return [*events, StreamEvent(type="done", stop_reason="tool_use" if tool else "end_turn")]


ANSWER = "Twelve plants fit, in three rows."
BROKEN = StreamEvent(type="error", text="overloaded")


@pytest.mark.parametrize(
    "script, kept",
    [
        (
            [round_of("Twelve plants fit, ", "in three rows.", tool="learn_fact"), round_of("Done.")],
            f"{ANSWER}\n\nDone.",
        ),
        (
            [round_of("I look it up.", tool="learn_fact"), round_of(tool="learn_fact"), round_of(ANSWER)],
            f"I look it up.\n\n{ANSWER}",
        ),
        ([round_of("")], "[no reply: done]"),
        (
            [round_of(ANSWER, tool="learn_fact"), [StreamEvent(type="text_delta", text="And al"), "wait"]],
            f"{ANSWER}\n\nAnd al\n\n{STOPPED_REPLY}",
        ),
        ([["wait"]], "[no reply: stopped]"),
        ([round_of(ANSWER, tool="learn_fact"), [BROKEN]], f"{ANSWER}\n\n{FAILED_REPLY}"),
        ([round_of(ANSWER, tool="learn_fact"), [RuntimeError("boom")]], f"{ANSWER}\n\n{FAILED_REPLY}"),
        ([[BROKEN]], FAILED_REPLY),
    ],
    ids=["answer first", "note first", "empty", "stopped", "stopped at once", "error", "exception", "error at once"],
)
async def test_the_next_message_sees_the_reply_the_owner_saw_before_and_after_a_restart(world, script, kept):
    before = await world()
    before.runner._dispatcher.available_tools.return_value = [
        {"name": "learn_fact", "description": "Saves", "input_schema": {"type": "object"}}
    ]
    before.runner._dispatcher.dispatch = AsyncMock(return_value=("secret result", False))
    before.model.script = script
    reply = await before.chat.send("How many plants fit?", None)
    turn = before.chat._turns[reply]
    if "wait" in script[-1]:
        await asyncio.wait_for(before.model.waits.wait(), 5)
        assert before.chat.stop(reply)
    await turn.task
    after = await world()

    running = before.runner._conversations[turn.session_id].messages
    assert said(running) == [("user", "How many plants fit?"), ("assistant", kept)]
    assert await after.say("Thanks") == turn.session_id
    assert after.model.chats == [[*said(running), ("user", "Thanks")]]
    first, second = (p.cognitive._session_metadata[turn.session_id] for p in (before, after))
    assert first.transcript == second.transcript[:2] == ["User: How many plants fit?", f"Assistant: {kept}"]
    assert first.total_assistant_chars == len(kept)
    await before.say("Thanks")
    assert before.model.chats[-1] == after.model.chats[-1]


async def test_the_episode_that_ends_after_a_restart_has_the_whole_transcript(world):
    before = await world()
    session = await before.say("Which soil do tomatoes like?")
    after = await world()
    await after.say("How many plants fit?")

    await after.runner.end_conversation(session)

    episode = await after.episode(session)
    assert episode.ended_at is not None
    assert episode.transcript == "\n\n".join(
        [
            "User: Which soil do tomatoes like?",
            "Assistant: re: Which soil do tomatoes like?",
            "User: How many plants fit?",
            "Assistant: re: How many plants fit?",
        ]
    )


async def test_a_session_nobody_writes_in_again_still_ends_and_is_summarized(world):
    before = await world()
    session = await before.say("Which soil do tomatoes like?")
    await before.say("How deep?")
    cut_off = await put(before, session, "And how wide?", "About ha", status="running", steps=RUNNING)
    async with before.db.session() as s:  # yesterday's chat
        await s.execute(
            update(ChatMessage)
            .where(ChatMessage.agent_id == before.settings.agent_id)
            .values(updated_at=ChatMessage.updated_at - timedelta(days=1))
        )
        await s.commit()

    after = await world()
    async with after.db.session() as s:
        reply = await s.get(ChatMessage, cut_off)
        assert reply.status == "interrupted"
        assert reply.updated_at < datetime.now(UTC) - timedelta(hours=23)  # it does not keep the session alive
    page = await after.chat.page()
    assert page["messages"][-1]["steps"]["items"][-1]["state"] == "stopped"
    await after.monitor._check_timeouts()

    async def summarized() -> Episode:
        while not (episode := await after.episode(session)).structured_summary:
            await asyncio.sleep(0.02)
        return episode

    episode = await asyncio.wait_for(summarized(), 10)
    assert episode.ended_at is not None and not episode.active
    assert episode.title == "Garden plan"
    assert "How deep?" in episode.transcript and episode.transcript.endswith(f"Assistant: About ha\n\n{STOPPED_REPLY}")
    reflection = after.model.prompts[0]
    assert "Which soil do tomatoes like?" in reflection and "About ha" in reflection
    assert session not in after.monitor._last_activity
    assert await after.heart.chat_transcript.open_sessions() == []


async def test_an_open_session_is_left_until_its_idle_time_has_passed(world):
    before = await world()
    session = await before.say("Which soil do tomatoes like?")
    after = await world()

    await after.monitor._check_timeouts()

    assert (await after.episode(session)).ended_at is None
    assert after.monitor.get_stats()["sessions"][session]["idle_seconds"] < 60
    assert after.monitor.get_stats()["global_idle_seconds"] < 60


async def test_a_second_end_changes_nothing(world):
    p = await world()
    session = await p.say("Which soil do tomatoes like?")
    await p.say("How deep?")
    await p.say("How wide?")
    await p.runner.end_conversation(session)

    await p.runner.end_conversation(session)

    assert sum(prompt.startswith("Here is a conversation to review") for prompt in p.model.prompts) == 1
    assert session not in p.cognitive._session_metadata


async def test_a_failure_at_start_is_logged_without_text_and_does_not_stop_it(caplog):
    heart = SimpleNamespace(
        chat_transcript=SimpleNamespace(settle=AsyncMock(side_effect=RuntimeError("private words")))
    )

    await _resume_owner_chat(heart, MagicMock())

    assert "RuntimeError" in caplog.text and "private words" not in caplog.text


async def test_a_session_of_a_goal_is_not_looked_up(world):
    p = await world()
    p.heart.chat_transcript.turns = AsyncMock()
    await p.runner._get_or_create_conversation("subtask-1")
    p.heart.chat_transcript.turns.assert_not_awaited()


async def test_the_carried_frame_still_comes_back_from_the_database(world):
    """F110: a restored session is known to the layer, but its first turn here is still the first."""
    before = await world()
    session = await before.say("Which soil do tomatoes like?")
    after = await world()
    seen = []
    carried = after.cognitive._carried_frame_for

    async def spy(session_id, first_in_process, s):
        seen.append(first_in_process)
        return await carried(session_id, first_in_process, s)

    after.cognitive._carried_frame_for = spy
    assert await after.say("One") == await after.say("Two") == session
    assert seen == [True, False]


async def test_a_restart_never_mixes_two_sessions_in_time(world):
    """The chat screen takes the newest run of one session as the current conversation (nous/api/chat_history.py)."""

    async def age(p: Process, minutes: int) -> None:
        async with p.db.session() as s:
            await s.execute(
                update(ChatMessage)
                .where(ChatMessage.agent_id == p.settings.agent_id)
                .values(updated_at=ChatMessage.updated_at - timedelta(minutes=minutes))
            )
            await s.commit()

    p = await world()
    first = await p.say("One")
    p = await world()
    assert await p.say("Still one") == first

    # "New chat", and the restart comes before the first session has ended.
    p.chat._end = AsyncMock()
    await p.chat.start_new("companion")
    p = await world()
    assert first in p.monitor._last_activity
    second = await p.say("Two")
    assert second != first

    # An idle session, then a newer one: both still open at the restart.
    await age(p, 31)
    p = await world()
    third = await p.say("Three")
    p = await world()
    assert {second, third} <= set(p.monitor._last_activity)
    assert await p.say("Still three") == third
    await p.monitor._check_timeouts()  # the older ones end, and that adds no message
    assert not (await p.episode(second)).active and (await p.episode(third)).active

    async with p.db.session() as s:
        rows = await s.execute(
            select(ChatMessage.session_id, ChatMessage.id)
            .where(ChatMessage.agent_id == p.settings.agent_id, ChatMessage.role != "new")
            .order_by(ChatMessage.id)
        )
        runs = [(session, next(run).id) for session, run in groupby(rows, key=lambda row: row.session_id)]
    assert [session for session, _ in runs] == [first, second, third]
    assert (await p.chat.page())["start"] == runs[-1][1]


# ---- with the state a compaction saved -------------------------------------------------------------------------------

SAVED = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def stored(name: str, asked: int, ended: int) -> ChatTurn:
    """A turn asked and last saved so many seconds after the state was saved."""
    return ChatTurn(name, f"re {name}", SAVED + timedelta(seconds=asked), SAVED + timedelta(seconds=ended), False)


@pytest.mark.parametrize(
    "turns",
    [
        pytest.param([stored("a", -90, -80), stored("b", -5, 10), stored("c", 20, 30)], id="saved in the middle of b"),
        pytest.param([stored("a", -90, -80), stored("b", -5, -5), stored("c", 20, 30)], id="and b was cut off"),
        pytest.param([stored("a", -90, -80), stored("b", -5, 10), stored("c", -1, 30)], id="and c was waiting"),
        pytest.param([stored("a", -90, -80), stored("b", -5, -3), stored("c", -4, -4)], id="c waiting, both cut off"),
        pytest.param([stored("b", -90, -80), stored("b", -5, -3), stored("c", -4, -4)], id="b said twice"),
    ],
)
async def test_only_what_came_after_a_compaction_is_added(turns):
    kept = [("user", "[summary]"), ("assistant", "ok"), ("user", "b")]
    conversation = Conversation(session_id="s", messages=[Message(role=r, content=c) for r, c in kept])

    AgentRunner._add_chat_turns(conversation, turns, SAVED)

    assert said(conversation.messages) == [*kept, ("assistant", "re b"), ("user", "c"), ("assistant", "re c")]


async def test_a_question_with_a_file_is_found_in_the_saved_state():
    """The state has the files first and then the text, the stored message the other way round."""
    label = "[Attached image: bed.png \u2014 saved at /w/bed.png]"
    asked = [{"type": "text", "text": label}, {"type": "text", "text": "Look"}]
    conversation = Conversation(session_id="s", messages=[Message(role="user", content=asked)])
    parts = ({"type": "about", "text": "About: Beds"}, {"type": "text", "text": "Look"}, sent("bed.png", b"one"))
    turns = [replace(stored("b", -5, -3), user=f"About: Beds\n\nLook\n\n{label}", parts=parts), stored("c", -4, -4)]

    AgentRunner._add_chat_turns(conversation, turns, SAVED)

    assert said(conversation.messages) == [
        ("user", asked),
        ("assistant", "re b"),
        ("user", "c"),
        ("assistant", "re c"),
    ]


async def test_a_compaction_that_nothing_followed_gets_its_reply():
    conversation = Conversation(session_id="s", messages=[Message(role="user", content="b")])
    AgentRunner._add_chat_turns(conversation, [stored("a", -90, -80), stored("b", -5, -5)], SAVED)
    assert said(conversation.messages) == [("user", "b"), ("assistant", "re b")]


async def test_the_saved_state_is_kept_and_continued(world):
    p = await world()
    await put(p, "s", "Before", "re Before", ago=600)
    await put(p, "s", "During", "re During", ago=60, took=120)
    await p.heart.save_conversation_state(
        p.settings.agent_id, "s", "the summary", [{"role": "user", "content": "[summary] and During"}], 1, 1
    )

    conversation = await p.runner._get_or_create_conversation("s")

    assert said(conversation.messages) == [("user", "[summary] and During"), ("assistant", "re During")]
    assert conversation.summary == "the summary" and conversation.compaction_count == 1
    assert len(p.cognitive._session_metadata["s"].transcript) == 4  # the transcript is whole


# ---- the sleep -------------------------------------------------------------------------------------------------------


async def test_the_sleep_takes_a_missing_transcript_from_the_chat(world, monkeypatch):
    monkeypatch.setitem(SUMMARY, "outcome", "partial")
    p = await world()
    await open_episode(p, "s", ago_hours=30)
    await open_episode(p, "not-a-chat", ago_hours=30)
    await put(p, "s", "Which soil do tomatoes like?", "Loose soil with much compost.", ago=30 * 3600)
    sleep = SleepHandler(p.brain, p.heart, p.settings, p.bus, llm_client=None)
    sleep._episode_summarizer = p.summarizer
    stats: dict = {}

    assert await sleep._phase_recover_abandoned_episodes(stats)

    episode = await p.episode("s")
    assert episode.transcript == "User: Which soil do tomatoes like?\n\nAssistant: Loose soil with much compost."
    assert episode.structured_summary["title"] == "Garden plan"
    assert episode.outcome == "partial"
    await p.heart.update_episode_summary(episode.id, {"outcome": "resolved"})
    assert (await p.episode("s")).outcome == "partial"
    assert stats["episodes_recovered_full_transcript"] == 1
    assert (await p.episode("not-a-chat")).transcript is None


@pytest.mark.parametrize("more", [False, True])
async def test_normal_close_after_sleep_summarized_a_live_chat(world, monkeypatch, more):
    p = await world()
    sid = await p.say("Which trees can grow in the garden?")
    await p.say("What about a pear tree?")
    await set_episode(p, sid, started_at=datetime.now(UTC) - timedelta(days=3))
    sleep = SleepHandler(p.brain, p.heart, p.settings, p.bus, llm_client=None)
    sleep._episode_summarizer = p.summarizer
    pear = {"content": "The gardener asked about a pear tree.", "category": "concept"}
    apple = {"content": "The gardener chose the apple tree.", "category": "concept"}
    first = dict(SUMMARY, outcome="unresolved", key_points=["Check the soil first"], candidate_facts=[pear])
    full = dict(SUMMARY, outcome="partial", key_points=["Plant the apple tree"], candidate_facts=[pear, apple])
    generate = AsyncMock(side_effect=[first, full, dict(full, candidate_facts=[apple])])
    monkeypatch.setattr(p.summarizer, "_generate_summary", generate)
    # Deliver captured events explicitly so the assertions never race the bus.
    emit = AsyncMock()
    monkeypatch.setattr(p.bus, "emit", emit)

    assert await sleep._phase_recover_abandoned_episodes({})
    before = await p.episode(sid)
    assert before.active and before.ended_at is None and before.outcome is None
    assert before.structured_summary["outcome"] == "unresolved"
    if more:
        assert await p.say("Use the apple tree instead.") == sid
    await p.cognitive.end_session(p.settings.agent_id, sid, reflection="Some other lesson")
    events = [call.args[0] for call in emit.await_args_list]
    (ended,) = [event for event in events if event.type == "session_ended"]
    await p.summarizer.handle(ended)
    await p.summarizer.handle(ended)  # replay

    after = await p.episode(sid)
    assert after.ended_at and not after.active
    assert after.outcome == ("partial" if more else "failure")
    assert after.lessons_learned == (["Plant the apple tree"] if more else ["Check the soil first"])
    summaries = [c.args[0] for c in emit.await_args_list if c.args[0].type == "episode_summarized"]
    assert [e.data["candidate_facts"] for e in summaries] == ([[pear], [apple]] if more else [[pear]])
    assert "\n\n".join(e.data["transcript"] for e in summaries) == after.transcript
    assert after.structured_summary["candidate_facts"] == ([pear, apple] if more else [pear])
    prompts = [c.args[0] for c in generate.await_args_list]
    expected = [before.transcript]
    if more:
        expected.extend([after.transcript, summaries[1].data["transcript"]])
    assert prompts == expected

    extractor = FactExtractor(p.heart, p.settings, None, p.model)
    for event in summaries:
        await extractor.handle(event)
    async with p.db.session() as s:
        facts = await s.scalars(select(Fact.content).where(Fact.source_episode_id == after.id))
        assert set(facts) == {item["content"] for item in after.structured_summary["candidate_facts"]}


async def test_the_sleep_retires_a_chat_only_after_it_has_looked_at_it(world, monkeypatch):
    """One conversation a night. Every one of them is recovered or retired in the end."""
    p = await world()
    monkeypatch.setattr(p.settings, "abandoned_recovery_max_per_cycle", 1)
    for n, session in enumerate(("first", "waiting", "short", "not-a-chat")):
        await open_episode(p, session, ago_hours=24 * 20 - n)
    for session in ("first", "waiting"):
        await put(p, session, "Which soil do tomatoes like?", "Loose soil with much compost.", ago=24 * 3600 * 19)
    await put(p, "short", "Hi", "Hello", ago=24 * 3600 * 19)
    sleep = SleepHandler(p.brain, p.heart, p.settings, p.bus, llm_client=None)
    sleep._episode_summarizer = p.summarizer

    async def night() -> list[str | None]:
        assert await sleep._phase_recover_abandoned_episodes({})
        return [(await p.episode(session)).outcome for session in ("first", "waiting", "short", "not-a-chat")]

    assert await night() == ["partial", None, None, "abandoned"]
    assert await night() == ["partial", "partial", None, "abandoned"]
    assert (await p.episode("waiting")).structured_summary["title"] == "Garden plan"
    read = p.heart.chat_transcript.turns
    p.heart.chat_transcript.turns = AsyncMock(side_effect=RuntimeError("no database"))
    assert (await night())[2] is None  # not read is not looked at
    p.heart.chat_transcript.turns = read
    assert await night() == ["partial", "partial", "abandoned", "abandoned"]


async def test_the_reader_does_not_scan_a_year_of_messages(world, monkeypatch):
    p = await world()
    await put(p, "old", "Old", "Old reply")
    await put(p, "new", "New", "New reply")
    monkeypatch.setattr("nous.heart.chat_transcript.SCAN_ROWS", 2)
    assert await p.heart.chat_transcript.turns("old") == []
    assert len(await p.heart.chat_transcript.turns("new")) == 1
    assert len(await p.heart.chat_transcript.turns("old", whole=True)) == 1


# ---- repairing a session that ended with a part ----------------------------------------------------------------------


async def test_a_session_that_ended_with_a_part_is_repaired_once(world, monkeypatch):
    p = await world()
    monkeypatch.setattr(p.settings, "episode_chunks_enabled", True)
    fact = {"subject": "garden bed", "content": "The garden bed is two metres long", "category": "concept"}
    monkeypatch.setitem(SUMMARY, "candidate_facts", [fact])
    await put(p, "s", "The bed is two metres long", "Noted, two metres it is.", ago=900)
    tail = "I looked it up: one plant every fifty centimetres, so four plants."
    await put(p, "s", "How many plants fit?", [{"type": "text", "text": f"Let me look.\n\n{tail}"}], ago=600)
    held = f"User: How many plants fit?\n\nAssistant: {tail}"  # live, only the text after the last tool is kept
    async with p.db.session() as s:
        s.add(
            Episode(
                agent_id=p.settings.agent_id,
                session_id="s",
                summary="x",
                active=False,
                ended_at=datetime.now(UTC),
                transcript=held,
                structured_summary={"title": "Plants"},
            )
        )
        await s.commit()
    episode = await p.episode("s")
    await p.summarizer._chunk_and_store_transcript(episode.id, p.settings.agent_id, held)
    extractor = FactExtractor(p.heart, p.settings, None, p.model)

    async def run(apply: bool) -> dict:
        return await repair(p.heart, p.summarizer, extractor, "s", apply=apply)

    async def chunks() -> str:
        async with p.db.session() as s:
            found = await s.scalars(
                text("SELECT content FROM heart.episode_chunks WHERE episode_id = :e ORDER BY chunk_index"),
                {"e": episode.id},
            )
            return "|".join(found)

    dry = await run(False)
    assert (dry["result"], dry["turns"], dry["missing_turns"]) == ("would repair", 2, 1)
    assert p.model.prompts == [] and (await p.episode("s")).transcript == held

    done = await run(True)

    assert (done["result"], done["facts"]) == ("repaired", 1)
    whole, part = p.model.prompts
    assert "two metres" in whole and tail in whole
    assert "two metres" in part and tail not in part
    after = await p.episode("s")
    assert after.transcript.startswith("User: The bed is two metres long") and after.transcript.endswith(tail)
    assert after.title == "Garden plan" and after.ended_at == episode.ended_at
    assert (await chunks()).count("Noted, two metres it is.") == 1
    async with p.db.session() as s:
        facts = list(await s.scalars(select(Fact).where(Fact.agent_id == p.settings.agent_id)))
    assert [(f.content, f.source_episode_id) for f in facts] == [(fact["content"], episode.id)]

    assert (await run(True))["result"] == "skipped: nothing is missing"
    assert len(p.model.prompts) == 2


async def test_a_short_message_said_twice_is_missing_once():
    turns = [stored(name, 0, 0) for name in ("yes", "a", "yes", "b")]
    held = "\n\n".join(transcript_lines(turns[2:], 100))
    assert _missing(turns, held, 100) == turns[:2]
    assert _missing(turns, "", 100) == turns


async def test_repair_can_reverse_a_summary_failure(world, monkeypatch):
    p = await world()
    first = "User: Can the shed be painted?\n\nAssistant: We still need the paint."
    await put(p, "s", "Can the shed be painted?", "We still need the paint.")
    await put(p, "s", "It arrived.", "The shed is painted.")
    await open_episode(p, "s")
    episode = await p.episode("s")
    await p.heart.end_episode(episode.id, "success", transcript=first)
    await p.heart.update_episode_summary(episode.id, {"outcome": "unresolved"})
    assert (await p.episode("s")).outcome == "failure"

    monkeypatch.setitem(SUMMARY, "outcome", "resolved")
    monkeypatch.setitem(SUMMARY, "candidate_facts", [{"content": "The shed is painted.", "category": "concept"}])
    extractor = FactExtractor(p.heart, p.settings, None, p.model)
    assert (await repair(p.heart, p.summarizer, extractor, "s", apply=True))["result"] == "repaired"
    after = await p.episode("s")
    assert after.structured_summary["outcome"] == "resolved"
    assert after.outcome == "success"


async def test_a_session_still_open_is_not_repaired(world):
    p = await world()
    session = await p.say("Hello")
    extractor = FactExtractor(p.heart, p.settings, None, p.model)
    report = await repair(p.heart, p.summarizer, extractor, session, apply=True)
    assert report["result"] == "skipped: still open, the server ends it"


async def log_turn(p: Process, session_id: str, trigger: str, reply: str | None, *, ago_hours: float, **row) -> None:
    """A turn as the turn log keeps it, through the recorder's own cut."""
    at = datetime.now(UTC) - timedelta(hours=ago_hours)
    values = {"parent_session_id": None, "work_kind": "conversation", "context_kind": "interactive", **row}
    async with p.db.session() as s:
        s.add(
            AgentTurnLog(
                id=uuid4(),
                agent_id=p.settings.agent_id,
                session_id=session_id,
                trigger_text=detail_text(trigger, TRIGGER_TEXT_MAX_CHARS),
                reply_text=reply and detail_text(reply, REPLY_TEXT_MAX_CHARS),
                started_at=at,
                ended_at=at + timedelta(minutes=1),
                **values,
            )
        )
        await s.commit()


async def set_episode(p: Process, session_id: str, **values) -> None:
    async with p.db.session() as s:
        await s.execute(
            update(Episode)
            .where(Episode.agent_id == p.settings.agent_id, Episode.session_id == session_id)
            .values(**values)
        )
        await s.commit()


EXACT_DAYS = ("temporal_extraction_enabled", "temporal_intervals_enabled", "temporal_exact_day_dates_enabled")


async def test_a_repair_from_the_chat_writes_the_evidence_for_dates_anew(world, monkeypatch):
    p = await world()
    for name in EXACT_DAYS:
        monkeypatch.setattr(p.settings, name, True)
    moved = "I moved to Valencia on April 9, 2025, not April 14."
    await put(p, "s", "Which soil do tomatoes like?", "Loose soil.", ago=900)
    await put(p, "s", moved, "Noted.", ago=600)
    held = [f"User: {moved}", "Assistant: Noted."]
    await open_episode(p, "s")
    await set_episode(p, "s", active=False, ended_at=datetime.now(UTC), transcript="\n\n".join(held))
    episode = await p.episode("s")
    await p.heart.facts.record_start_evidence(episode.id, held)

    async def evidence() -> list:
        async with p.db.session() as s:
            return [await p.heart.facts._pointers(episode.id, k, s) for k in ("start_evidence", "move_assertion")]

    assert await evidence() == [[moved], [moved]]
    extractor = SimpleNamespace(extract_and_store=AsyncMock(return_value=[]))

    # Switched off, nothing could be written anew.
    monkeypatch.setattr(p.settings, EXACT_DAYS[2], False)
    report = await repair(p.heart, p.summarizer, extractor, "s", apply=True)
    assert report["result"] == "skipped: evidence for dates points into its transcript"
    monkeypatch.setattr(p.settings, EXACT_DAYS[2], True)

    assert (await repair(p.heart, p.summarizer, extractor, "s", apply=True))["result"] == "repaired"
    assert (await p.episode("s")).transcript.startswith("User: Which soil")
    assert await evidence() == [[moved], [moved]]


async def test_a_repair_from_the_turn_log_leaves_an_episode_with_evidence_alone(world, monkeypatch):
    p = await world()
    for name in EXACT_DAYS:
        monkeypatch.setattr(p.settings, name, True)
    held = ["User: I moved to Valencia on April 9, 2025, not April 14.", "Assistant: Noted."]
    await open_episode(p, "s", ago_hours=60)
    await set_episode(p, "s", active=False, ended_at=datetime.now(UTC), transcript="\n\n".join(held))
    await p.heart.facts.record_start_evidence((await p.episode("s")).id, held)
    await log_turn(p, "s", "Which soil?", "Loose soil.", ago_hours=59)

    report = await repair(p.heart, p.summarizer, None, "s", apply=True)

    assert report["result"] == "skipped: evidence for dates points into its transcript"
    assert (await p.episode("s")).transcript == "\n\n".join(held) and p.model.prompts == []


LONG = "Tomatoes like loose soil. " + "Mix in compost and wait. " * 80 + "Never water at noon."


async def test_the_turn_log_fills_the_start_of_a_transcript_without_facts(world, monkeypatch):
    p = await world()
    monkeypatch.setattr(p.settings, "episode_chunks_enabled", True)
    monkeypatch.setitem(SUMMARY, "candidate_facts", [{"subject": "x", "content": "x is y", "category": "concept"}])
    held = f"User: How deep?\n\nAssistant: Let me see. {LONG}"
    await open_episode(p, "s", ago_hours=60)
    ended = datetime.now(UTC) - timedelta(hours=50)
    await set_episode(p, "s", active=False, ended_at=ended, outcome="success", transcript=held)
    await log_turn(p, "s", f"Which soil? {LONG}", LONG, ago_hours=60)
    await log_turn(p, "s", "check", "a background turn", ago_hours=59, context_kind="background")
    await log_turn(p, "s", "help", "a helper's turn", ago_hours=59, parent_session_id="other")
    await log_turn(p, "s", "Are you there?", None, ago_hours=58)
    await log_turn(p, "s", "How deep?", f"Let me see. {LONG}", ago_hours=51)

    dry = await repair(p.heart, p.summarizer, None, "s", apply=False)
    assert (dry["source"], dry["turns"], dry["missing_turns"], dry["shortened_texts"]) == ("turn log", 3, 2, 2)
    assert p.model.prompts == [] and (await p.episode("s")).transcript == held

    done = await repair(p.heart, p.summarizer, None, "s", apply=True)

    assert done["result"] == "repaired" and done["chunks"] > 0 and "facts" not in done
    after = await p.episode("s")
    start, _, rest = after.transcript.partition("\n\nUser: Are you there?")
    assert start.startswith("User: Which soil? Tomatoes like loose soil.")
    assert start.count("[shortened: the middle of this message was not kept]") == 2 and start.endswith(
        "Never water at noon."
    )
    assert rest == f"\n\nAssistant: [no reply]\n\n{held}"  # what was stored stays whole
    assert (after.title, after.outcome, after.ended_at) == ("Garden plan", "success", ended)
    assert len(p.model.prompts) == 1
    async with p.db.session() as s:
        assert not list(await s.scalars(select(Fact).where(Fact.agent_id == p.settings.agent_id)))
    again = await repair(p.heart, p.summarizer, None, "s", apply=True)
    assert again["result"] == "skipped: nothing is missing" and again["missing_later"] == 0


@pytest.mark.parametrize(
    "state",
    [
        pytest.param({}, id="open"),
        pytest.param({"active": False, "outcome": "abandoned", "ended_at": datetime(2026, 1, 5, tzinfo=UTC)}, id="old"),
        pytest.param({"active": False, "outcome": "abandoned"}, id="abandoned without an end"),
    ],
)
async def test_an_episode_without_a_transcript_becomes_a_normal_closed_one(world, state, monkeypatch):
    monkeypatch.setitem(SUMMARY, "outcome", "partial")
    p = await world()
    await open_episode(p, "s", ago_hours=60)
    await set_episode(p, "s", summary="hi", **state)
    await log_turn(p, "s", "Which soil do tomatoes like?", "Loose soil.", ago_hours=59)

    assert (await repair(p.heart, p.summarizer, None, "s", apply=True))["result"] == "repaired"

    after = await p.episode("s")
    assert after.transcript == "User: Which soil do tomatoes like?\n\nAssistant: Loose soil."
    assert (after.active, after.outcome) == (False, "partial")
    assert after.structured_summary["title"] == "Garden plan"
    await p.heart.update_episode_summary(after.id, {"outcome": "unresolved"})
    assert (await p.episode("s")).outcome == "partial"
    assert 3600 <= after.duration_seconds <= 3700  # to the end of the last turn


async def test_a_conversation_of_today_is_left_to_the_server(world):
    p = await world()
    await open_episode(p, "s", ago_hours=2)
    await log_turn(p, "s", "Which soil?", "Loose soil.", ago_hours=1)
    report = await repair(p.heart, p.summarizer, None, "s", apply=True)
    assert report["result"] == "skipped: still open, the server ends it"
    assert (await p.episode("s")).transcript is None


# ---- files the owner sent --------------------------------------------------------------------------------------------


def sent(name: str, data: bytes, media_type: str = "image/png") -> dict:
    """The part of a stored message for a file (nous/api/chat_files.py ``part``)."""
    kind = "image" if media_type.startswith("image/") else "file"
    return {"type": kind, "id": str(uuid4()), "name": name, "media_type": media_type, "size": len(data)}


async def save(p: Process, session_id: str, name: str, data: bytes, media_type: str = "image/png") -> str:
    """The file in the workspace, as a live turn saves it. Its path."""
    att = Attachment(name, media_type, base64.b64encode(data).decode(), len(data))
    path = await persist_attachment(att, session_id=session_id, settings=p.settings)
    assert path
    return path


@pytest.fixture
async def files(world, tmp_path):
    p = await world()
    p.settings.attachments_dir = str(tmp_path / "attachments")
    p.settings.attachments_persist = True
    return p


async def asked(p: Process, session_id: str = "s") -> list[str]:
    conversation = await p.runner._get_or_create_conversation(session_id)
    return [m.content for m in conversation.messages if m.role == "user"]


async def test_a_restored_conversation_says_where_the_owners_files_are(files):
    p = files
    picture = await save(p, "s", "bed.png", b"one")
    plan = await save(p, "s", "plan.pdf", b"%PDF-", "application/pdf")
    notes = await save(p, "s", "notes.txt", b"compost", "text/plain")
    await save(p, "other", "fence.png", b"elsewhere")
    text = {"type": "text", "text": "Look"}
    await put(p, "s", [text, sent("bed.png", b"one"), sent("plan.pdf", b"%PDF-", "application/pdf")], "Nice")
    await put(p, "s", [sent("notes.txt", b"compost", "text/plain")], [sent("answer.png", b"one")])
    await put(p, "s", [sent("fence.png", b"elsewhere")], "Where?")

    assert await asked(p) == [
        f"Look\n\n[Attached image: bed.png — saved at {picture}]\n\n[Attached document: plan.pdf — saved at {plan}]",
        f"[Attached file: notes.txt — saved at {notes}]",
        "[Picture: fence.png]",  # saved for another session only
    ]
    transcript = "\n".join(p.cognitive._session_metadata["s"].transcript)
    assert "[Picture: bed.png]" in transcript and "saved at" not in transcript  # a live one has no path either


async def test_files_of_one_name_are_told_apart_by_size_then_by_order(files):
    p = files
    first = await save(p, "s", "image.png", b"aaa")
    longer = await save(p, "s", "image.png", b"longer")
    second = await save(p, "s", "image.png", b"bbb")
    for path, at in ((second, 3), (longer, 2), (first, 1)):
        os.utime(path, (at, at))
    await put(p, "s", [sent("image.png", b"longer"), sent("image.png", b"aaa")], "One")
    await put(p, "s", [sent("image.png", b"bbb")], "Two")
    await put(p, "s", [sent("image.png", b"never saved")], "Three")

    label = "[Attached image: image.png — saved at {}]"
    assert await asked(p) == [
        f"{label.format(longer)}\n\n{label.format(first)}",
        label.format(second),
        "[Picture: image.png]",
    ]


async def test_odd_characters_in_a_name_are_found_again(files):
    p = files
    name = "../Bed: a*b  «north» __ 100%.png"
    path = await save(p, "s", name, b"one")
    await put(p, "s", [sent(name, b"one")], "Nice")
    assert await asked(p) == [f"[Attached image: ../Bed: a*b «north» __ 100%.png — saved at {path}]"]


@pytest.mark.parametrize("case", ["nothing saved", "persistence off", "failure", "a link"])
async def test_without_a_saved_file_the_mention_stays_short(files, monkeypatch, caplog, case):
    p = files
    if case != "nothing saved":
        path = await save(p, "s", "bed.png", b"one")
    if case == "persistence off":
        p.settings.attachments_persist = False
    if case == "failure":
        monkeypatch.setattr("nous.api.attachment_store.os.scandir", MagicMock(side_effect=OSError("private words")))
    if case == "a link":
        outside = os.path.join(p.settings.attachments_root, "..", "outside.png")
        os.replace(path, outside)
        try:
            os.symlink(os.path.abspath(outside), path)
        except OSError:
            pytest.skip("this account may not make links")
    await put(p, "s", [sent("bed.png", b"one")], "Nice")
    assert await asked(p) == ["[Picture: bed.png]"]
    assert "private words" not in caplog.text
    assert ("not looked up (OSError)" in caplog.text) == (case == "failure")


# ---- next steps ------------------------------------------------------------------------------------------------------


async def test_the_steps_of_a_reply_are_no_words_of_it_and_a_press_says_what_it_is(world):
    p = await world()
    p.runner._dispatcher.available_tools.return_value = [
        {"name": "learn_fact", "description": "Saves", "input_schema": {"type": "object"}}
    ]
    p.runner._dispatcher.dispatch = AsyncMock(return_value=("ok", False))
    p.model.script = [
        round_of("I look.\n[[next: Too early]]", tool="learn_fact"),
        round_of("Two plants ", "fit.\n\n[[ne", "xt: Draw the bed]]\n[[next: List the soils]]"),
    ]
    reply = await p.chat.send("How many plants fit?", None)
    turn = p.chat._turns[reply]
    await turn.task
    whole = "I look.\n\nTwo plants fit."

    seen = (await p.chat.page(next_steps=True))["messages"][-1]
    assert [part["text"] for part in seen["parts"]] == [whole]
    assert seen["next"] == ["Draw the bed", "List the soils"]
    assert "next" not in (await p.chat.page())["messages"][-1]
    assert said(p.runner._conversations[turn.session_id].messages)[-1] == ("assistant", whole)
    assert p.cognitive._session_metadata[turn.session_id].transcript[-1] == f"Assistant: {whole}"

    words = "Draw the bed"
    part = {"type": "text", "text": words, "suggested": True}
    pressed = await p.chat.send(words, f"next:{reply}", answer=part, step_of=reply)
    await p.chat._turns[pressed].task
    asked = f"{words}\n\n{PRESSED_STEP}"
    assert p.model.chats[-1][-1] == ("user", asked)
    assert p.cognitive._session_metadata[turn.session_id].transcript[-2] == f"User: {words}"
    page = (await p.chat.page())["messages"]
    assert [m["parts"] for m in page if m["role"] == "user"][-1] == [{"type": "text", "text": words}]

    after = await world()
    await after.say("Thanks")
    await p.say("Thanks")
    assert after.model.chats[-1] == p.model.chats[-1]
    assert ("user", asked) in after.model.chats[-1]


async def test_the_action_gate_is_not_told_to_do_a_pressed_step_now(world):
    p = await world()
    judge = AsyncMock(return_value='{"approved": true, "reason": "asked for"}')
    p.runner._action_gate = ActionGate(p.settings, call_gate_model=judge)
    p.runner._dispatcher.available_tools.return_value = [
        {"name": n, "description": "Sends", "input_schema": {"type": "object"}} for n in ("send_email", "send_file")
    ]
    p.runner._dispatcher.dispatch = AsyncMock(return_value=("ok", False))
    p.model.script = [round_of("Two plants fit.\n[[next: Draw the bed]]")]
    reply = await p.chat.send("How many plants fit?", None)
    await p.chat._turns[reply].task

    p.model.script = [round_of(tool="send_email"), round_of(tool="send_file"), round_of("Here it is.")]
    part = {"type": "text", "text": "Draw the bed", "suggested": True}
    pressed = await p.chat.send("Draw the bed", f"next:{reply}", answer=part, step_of=reply)
    await p.chat._turns[pressed].task

    # A gate that approves everything lifts nothing: the mail is refused before it. Only the reply's own file gets on.
    assert [call.args[0] for call in p.runner._dispatcher.dispatch.await_args_list] == ["send_file"]
    [prompt] = [call.args[0] for call in judge.await_args_list]
    request = prompt.split("USER REQUEST:\n")[1].split("\n\nPROPOSED ACTION")[0]
    assert request == f"Draw the bed\n\n{PRESSED_STEP_GATE}"
    assert "Do it now" in PRESSED_STEP and "Do it now" not in prompt


async def test_page_question_is_a_pressed_step_for_model_gate_and_history(world):
    p = await world()
    p.settings.a2ui_page_cards_enabled = True
    async with p.db.session() as s:
        s.add(
            A2uiSurface(
                surface_id="garden",
                agent_id=p.settings.agent_id,
                origin="chat",
                kind="page",
                catalog_id="nous-core",
                nonce="test",
                title="Garden",
                components=[{"component": "PageFrame", "version": 1, "asks": True}],
            )
        )
        await s.commit()
    judge = AsyncMock(return_value='{"approved": true, "reason": "asked for"}')
    p.runner._action_gate = ActionGate(p.settings, call_gate_model=judge)
    p.runner._dispatcher.available_tools.return_value = [
        {"name": n, "description": "Sends", "input_schema": {"type": "object"}} for n in ("send_email", "send_file")
    ]
    p.runner._dispatcher.dispatch = AsyncMock(return_value=("ok", False))
    p.model.script = [round_of(tool="send_email"), round_of(tool="send_file"), round_of("Here it is.")]
    words = "Draw the bed"
    part = {"type": "text", "text": words, "suggested": True, "page": {"surface": "garden"}}
    reply = await p.chat.send(words, "next:page:press", answer=part, page_version=1)
    await p.chat._turns[reply].task
    assert (await p.chat.page_answer(reply))["text"] == "Here it is."
    assert [call.args[0] for call in p.runner._dispatcher.dispatch.await_args_list] == ["send_file"]
    [prompt] = [call.args[0] for call in judge.await_args_list]
    assert pressed_step(words, PRESSED_STEP_GATE, page_title="Garden") in prompt
    asked = pressed_step(words, page_title="Garden")
    assert "Garden" in asked and asked not in prompt
    assert ("user", asked) in p.model.chats[-1]
    after = await world()
    await after.say("Thanks")
    assert ("user", asked) in after.model.chats[-1]


async def test_telegram_shows_no_mark_and_gets_no_steps(world):
    p = await world()
    p.model.script = [round_of("Two plants fit.\n[[next: Draw the bed]]")]
    p.chat._guard.grants = AsyncMock(return_value=True)
    entry = await p.chat.admit(MagicMock(), {"platform": "telegram", "chat_id": 42}, "How many?")
    seen = [event async for event in p.chat.follow(entry.turn, p.runner.stream_chat(
        entry.session_id, "How many?", platform="telegram", chat_delivery=p.chat.delivery(entry.turn)
    ))]  # fmt: skip
    assert "".join(event.text for event in seen if event.type == "text_delta") == "Two plants fit."
    assert not any(event.type == "next_steps" for event in seen)
