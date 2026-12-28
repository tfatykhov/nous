"""F127: the owner's one chat (nous/api/owner_chat.py).

The runner is a fake whose ``stream_chat`` is an async generator the test controls, but it takes the real
``AgentRunner`` session lock. The database is the shared ``db`` fixture, so every test has an agent id of its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import time
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.applications import Starlette
from starlette.requests import Request

from nous.api import owner_chat
from nous.api.anthropic_client import StreamEvent
from nous.api.owner_chat import NotSaved, OwnerChat, build_owner_chat_routes
from nous.api.owner_guard import OwnerGuard
from nous.api.runner import AgentRunner
from nous.storage.models import A2uiSurface, ChatMessage

OWNER_SECRET = "o" * 40
PROXY_SECRET = "p" * 40
IDLE = 1800


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def ev(kind: str, text: str = "", tool: str = "") -> StreamEvent:
    return StreamEvent(type=kind, text=text, tool_name=tool)


async def quick(sid, text):
    yield ev("text_delta", "ok")
    yield ev("done")


class FakeRunner:
    """``stream_chat`` takes the session lock the way the real one does, then plays ``script``."""

    _get_session_lock = AgentRunner._get_session_lock

    def __init__(self) -> None:
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self.script = quick
        self.calls: list[tuple[str, str, dict]] = []
        self.ran: list[str] = []  # the messages whose script started, i.e. that got the lock
        self.ended: list[str] = []

    async def stream_chat(self, session_id, text, **kwargs):
        self.calls.append((session_id, text, kwargs))
        async with self._get_session_lock(session_id):
            self.ran.append(text)
            async for event in self.script(session_id, text):
                yield event

    async def end_conversation(self, session_id):
        self.ended.append(session_id)


class CountingDb:
    """The shared database, counting the sessions opened; can be broken, or held at the next session."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.opened = 0
        self.broken = False
        self.failures = 0  # how many of the next sessions fail
        self.pause: tuple[asyncio.Event, asyncio.Event] | None = None

    @asynccontextmanager
    async def session(self):
        self.opened += 1
        if self.broken or self.failures:
            self.failures = max(self.failures - 1, 0)
            raise ConnectionError("down")
        if self.pause is not None:
            (entered, release), self.pause = self.pause, None
            entered.set()
            await release.wait()
        async with self.inner.session() as s:
            yield s


@dataclass
class Env:
    chat: OwnerChat
    runner: FakeRunner
    settings: SimpleNamespace
    guard: OwnerGuard
    db: CountingDb
    surfaces: SimpleNamespace

    @property
    def agent(self) -> str:
        return self.settings.agent_id


def make_settings(**over) -> SimpleNamespace:
    base = {
        "companion_chat_enabled": True,
        "telegram_chat_id": "42",
        "agent_id": f"chat-{uuid4().hex}",
        "session_idle_timeout": IDLE,
        "owner_route_secret_sha256": sha(OWNER_SECRET),
        "mcp_client_ui_secret_sha256": sha(PROXY_SECRET),
    }
    return SimpleNamespace(**{**base, **over})


@pytest.fixture
async def env(db):
    settings, runner = make_settings(), FakeRunner()
    surfaces = SimpleNamespace(push_listeners=[], close_listeners=[])
    counting, guard = CountingDb(db), OwnerGuard(settings)
    chat = OwnerChat(database=counting, settings=settings, runner=runner, guard=guard, surfaces=surfaces)
    yield Env(chat, runner, settings, guard, counting, surfaces)
    for turn in list(chat._turns.values()):
        if turn.task:
            turn.task.cancel()
    await asyncio.gather(*(t.task for t in chat._turns.values() if t.task), *chat._closing, return_exceptions=True)


@pytest.fixture
def gate():
    return asyncio.Event()


def request(secret: str | None = None, header: str = "x-nous-owner-secret") -> Request:
    headers = [(header.encode(), secret.encode())] if secret else []
    return Request({"type": "http", "method": "POST", "headers": headers})


async def until(predicate, seconds: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        got = predicate()
        if inspect.isawaitable(got):
            got = await got
        if got:
            return
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def rows(env: Env) -> list[ChatMessage]:
    async with env.db.inner.session() as s:
        found = await s.execute(select(ChatMessage).where(ChatMessage.agent_id == env.agent).order_by(ChatMessage.id))
        return list(found.scalars())


async def row(env: Env, message_id: int) -> ChatMessage:
    return next(r for r in await rows(env) if r.id == message_id)


async def status_of(env: Env, message_id: int) -> str:
    return (await row(env, message_id)).status


async def settled(env: Env) -> None:
    await until(lambda: not env.chat._turns)


async def sessions(env: Env) -> list[str]:
    return sorted({r.session_id for r in await rows(env) if r.role in ("user", "assistant")})


async def put(
    env: Env, role="user", status="done", session="s0", age=0.0, agent=None, parts=None, created_age=None
) -> int:
    now = datetime.now(UTC)
    async with env.db.inner.session() as s:
        message = ChatMessage(
            agent_id=agent or env.agent,
            role=role,
            origin="companion",
            status=status,
            session_id=None if role == "new" else session,
            parts=parts if parts is not None else [{"type": "text", "text": f"m{age}"}],
            created_at=now - timedelta(seconds=age if created_age is None else created_age),
            updated_at=now - timedelta(seconds=age),
        )
        s.add(message)
        await s.commit()
        return message.id


def card(env: Env, surface_id: str, status: str) -> A2uiSurface:
    return A2uiSurface(
        surface_id=surface_id,
        agent_id=env.agent,
        origin="chat",
        kind="app",
        catalog_id="c",
        status=status,
        title=surface_id,
        components=[],
        nonce="n",
    )


async def age_all(env: Env, seconds: float) -> None:
    async with env.db.inner.session() as s:
        await s.execute(
            update(ChatMessage)
            .where(ChatMessage.agent_id == env.agent)
            .values(updated_at=datetime.now(UTC) - timedelta(seconds=seconds))
        )
        await s.commit()


async def telegram(env: Env, text="hi", request_=None, **body):
    return await env.chat.admit(
        request_ or request(OWNER_SECRET), {"platform": "telegram", "chat_id": 42, **body}, text
    )


async def run_telegram(env: Env, entry, text="hi") -> list[StreamEvent]:
    stream = env.runner.stream_chat(entry.session_id, text)
    return [e async for e in env.chat.follow(entry.turn, stream)]


def blocked_on(gate: asyncio.Event, *, swallow_cancel: bool = False):
    async def script(sid, text):
        yield ev("text_delta", "a")
        try:
            await gate.wait()
        except asyncio.CancelledError:
            if not swallow_cancel:
                raise
        yield ev("done")

    return script


# ---- session -----------------------------------------------------------------------------------------------------


async def test_app_only_has_an_owner_channel_that_other_chat_requests_cannot_claim(env):
    env.settings.telegram_chat_id = None
    await env.chat.send("one", None)
    await settled(env)
    session, _, args = env.runner.calls[0]
    assert args["channel"] == "owner-chat:" and args["user_id"] == "owner"
    for channel in (args["channel"], f"owner-chat:{session}"):
        other = await env.chat.admit(request(None), {"channel": channel, "session_id": session}, "guest")
        assert other.channel is None and other.session_id != session


async def test_second_message_joins_the_first_ones_session(env):
    await env.chat.send("one", None)
    await settled(env)
    await env.chat.send("two", None)
    await settled(env)
    assert len(await sessions(env)) == 1


async def test_message_after_the_idle_timeout_starts_another_session(env):
    await env.chat.send("one", None)
    await settled(env)
    await age_all(env, IDLE - 30)  # within the last minute it is left to end
    await env.chat.send("two", None)
    await settled(env)
    assert len(await sessions(env)) == 2


async def test_running_reply_keeps_its_session_however_old(env, gate):
    env.runner.script = blocked_on(gate)
    await env.chat.send("one", None)
    await until(lambda: env.runner.ran)
    await age_all(env, 10 * 86400)
    await env.chat.send("two", None)
    assert len(await sessions(env)) == 1
    gate.set()
    await settled(env)


async def test_new_chat_starts_another_session_and_ends_the_old_one_once(env):
    await env.chat.send("one", None)
    await settled(env)
    old = (await sessions(env))[0]
    await env.chat.start_new("companion")
    await asyncio.gather(*env.chat._closing)
    assert env.runner.ended == [old]
    await env.chat.send("two", None)
    await settled(env)
    assert len(await sessions(env)) == 2


async def test_new_chat_ends_the_old_session_only_after_its_last_reply(env, gate):
    left: list[int] = []

    async def end_conversation(session_id):  # it looks back on the conversation before it takes the session lock
        left.append(len(env.chat._turns))

    env.runner.script, env.runner.end_conversation = blocked_on(gate), end_conversation
    await env.chat.send("one", None)
    await env.chat.send("two", None)
    await until(lambda: env.runner.ran)
    await env.chat.start_new("companion")
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.wait_for(asyncio.gather(*env.chat._closing), 3)
    assert left == [0]


async def test_new_chat_twice_makes_one_divider(env):
    await env.chat.start_new("companion")  # nothing to divide yet
    await env.chat.send("one", None)
    await settled(env)
    await env.chat.start_new("companion")
    await env.chat.start_new("telegram")
    await asyncio.gather(*env.chat._closing)
    assert [r.role for r in await rows(env)].count("new") == 1
    assert len(env.runner.ended) == 1


async def test_two_messages_at_once_on_an_expired_session_share_one_new_session(env):
    await env.chat.send("one", None)
    await settled(env)
    await age_all(env, IDLE)
    await asyncio.gather(env.chat.send("a", None), env.chat.send("b", None))
    await settled(env)
    assert len(await sessions(env)) == 2
    assert len({r.session_id for r in (await rows(env))[2:]}) == 1


async def test_telegram_then_app_share_a_session(env):
    entry = await telegram(env)
    await run_telegram(env, entry)
    await env.chat.send("from the app", None)
    await settled(env)
    assert await sessions(env) == [entry.session_id]


async def test_app_then_telegram_share_a_session(env):
    await env.chat.send("from the app", None)
    await settled(env)
    entry = await telegram(env)
    await run_telegram(env, entry)
    assert await sessions(env) == [entry.session_id]


# ---- a turn ------------------------------------------------------------------------------------------------------


async def test_text_before_and_after_a_tool_is_two_paragraphs(env):
    async def script(sid, text):
        yield ev("text_delta", "before")
        yield ev("tool_start", tool="search")
        yield ev("text_delta", "after")
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    done = await row(env, reply)
    assert done.status == "done"
    assert done.parts == [{"type": "text", "text": "before\n\nafter"}]


async def test_an_app_pushed_mid_reply_sits_between_the_texts_and_another_sessions_is_not_taken(env):
    async def script(sid, text):
        listener = env.surfaces.push_listeners[0]
        yield ev("text_delta", "before")
        listener(sid, "s1", "Plan", "app")
        listener(sid, "s1", "Plan", "app")  # a retried push is one part
        listener("another-session", "s2", "Other", "app")
        yield ev("text_delta", "after")
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    done = await row(env, reply)
    assert done.parts == [
        {"type": "text", "text": "before"},
        {"type": "surface", "surface_id": "s1", "title": "Plan", "kind": "app"},
        {"type": "text", "text": "after"},
    ]
    message = (await env.chat.page())["messages"][-1]
    assert "text" not in message
    assert message["parts"][1]["state"] == "closed"  # no row for it here


async def test_a_censors_refusal_is_kept(env):
    async def script(sid, text):
        yield ev("text", "I can't help with that.")
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    assert (await row(env, reply)).parts == [{"type": "text", "text": "I can't help with that."}]


def noting_saves(env: Env, monkeypatch) -> asyncio.Event:
    """Set once a save is committed."""
    save, committed = env.chat._save, asyncio.Event()

    async def noted(*args):
        saved = await save(*args)
        committed.set()
        return saved

    monkeypatch.setattr(env.chat, "_save", noted)
    return committed


async def test_what_a_reply_has_is_saved_while_its_tool_runs(env, gate, monkeypatch):
    async def script(sid, text):
        yield ev("text_delta", "a")
        yield ev("tool_start", tool="push_surface")
        env.surfaces.push_listeners[0](sid, "card", "Card", "app")
        monkeypatch.setattr(owner_chat, "SAVE_SECONDS", -1.0)  # the time has come, and only keepalives follow
        yield ev("keepalive")
        await gate.wait()
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)

    async def saved() -> bool:
        return [p["type"] for p in (await row(env, reply)).parts] == ["text", "surface"]

    await until(saved)
    gate.set()
    await settled(env)


async def test_the_text_before_a_tool_is_saved_when_it_starts_and_once_for_several_tools(env, monkeypatch):
    seen = []

    async def script(sid, text):
        for word in ("a", "b"):
            yield ev("text_delta", word)
            for n in range(20):
                yield ev("tool_start", tool=f"tool_{n}")
            seen.append(((await rows(env))[-1].parts, saves.await_count))
        yield ev("done")

    saves = AsyncMock(side_effect=env.chat._save)
    monkeypatch.setattr(env.chat, "_save", saves)
    env.runner.script = script
    await env.chat.send("go", None)
    await settled(env)
    assert seen == [([{"type": "text", "text": "a"}], 1), ([{"type": "text", "text": "a\n\nb"}], 2)]


async def test_a_running_reply_is_saved_while_it_runs(env, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "SAVE_SECONDS", -1.0)
    env.runner.script, committed = blocked_on(gate), noting_saves(env, monkeypatch)
    reply = await env.chat.send("go", None)
    await asyncio.wait_for(committed.wait(), 3)
    saved = await row(env, reply)
    assert (saved.status, saved.parts) == ("running", [{"type": "text", "text": "a"}])
    gate.set()
    await settled(env)
    assert await status_of(env, reply) == "done"


# ---- endings -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("gone", [False, True])
async def test_an_error_of_the_model_fails_the_reply_and_keeps_the_text_so_far(env, gone):
    async def script(sid, text):
        yield ev("text_delta", "partial")
        yield ev("error", "overloaded")  # stream_chat ends after it, without an exception

    env.runner.script = script
    entry = await telegram(env)
    stream = env.chat.follow(entry.turn, env.runner.stream_chat(entry.session_id, "hi"))
    async for event in stream:
        if gone and event.type == "error":  # the bot hangs up as soon as it has the error
            break
    await stream.aclose()
    kept = await row(env, entry.turn.id)
    assert (kept.status, kept.parts) == ("failed", [{"type": "text", "text": "partial"}])


async def test_an_exception_fails_the_reply_and_keeps_the_text_so_far(env):
    async def script(sid, text):
        yield ev("text_delta", "partial")
        raise RuntimeError("boom")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    failed = await row(env, reply)
    assert (failed.status, failed.parts) == ("failed", [{"type": "text", "text": "partial"}])


async def test_a_failing_telegram_stream_raises_to_its_caller_and_fails_the_reply(env):
    async def script(sid, text):
        yield ev("text_delta", "partial")
        raise RuntimeError("boom")

    env.runner.script = script
    entry = await telegram(env)
    with pytest.raises(RuntimeError):
        await run_telegram(env, entry)
    assert await status_of(env, entry.turn.id) == "failed"


@pytest.mark.parametrize("swallow", [True, False])
async def test_stop_ends_the_reply_as_stopped(env, gate, swallow):
    # stream_chat takes a cancel as its end and still yields "done"; a stream that lets it through ends the same.
    env.runner.script = blocked_on(gate, swallow_cancel=swallow)
    reply = await env.chat.send("go", None)
    await until(lambda: env.chat._turns[reply].parts)
    assert env.chat.stop(reply) is True
    await settled(env)
    assert env.chat.stop(reply) is True  # a second tap is no error
    assert await status_of(env, reply) == "stopped"


@pytest.mark.parametrize("closing", [False, True])
async def test_a_reply_that_is_ended_before_its_task_has_begun_does_not_stay_open(env, closing):
    reply = await env.chat.send("go", None)  # it returns before the first step of the task
    if closing:
        await env.chat.close()
    else:
        env.chat.stop(reply)
    await settled(env)
    assert await status_of(env, reply) == ("interrupted" if closing else "stopped")
    assert env.runner.calls == []


async def test_stop_while_the_turn_waits_for_the_session_lock(env, gate):
    env.runner.script = blocked_on(gate)
    first = await env.chat.send("first", None)
    await until(lambda: env.runner.ran)
    second = await env.chat.send("second", None)
    await until(lambda: len(env.runner.calls) == 2)
    assert env.chat.stop(second) is True
    await until(lambda: second not in env.chat._turns)
    assert await status_of(env, second) == "stopped"
    assert await status_of(env, first) == "running"
    gate.set()
    await settled(env)
    assert await status_of(env, first) == "done"
    assert env.runner.ran == ["first"]


async def test_a_telegram_client_that_goes_away_leaves_the_reply_interrupted(env, gate):
    env.runner.script = blocked_on(gate)
    entry = await telegram(env)
    stream = env.chat.follow(entry.turn, env.runner.stream_chat(entry.session_id, "hi"))
    await stream.__anext__()
    await stream.aclose()
    assert await status_of(env, entry.turn.id) == "interrupted"
    assert not env.runner._get_session_lock(entry.session_id).locked()
    assert entry.turn.id not in env.chat._turns


async def test_a_telegram_client_that_goes_away_right_after_done_leaves_it_done(env):
    entry = await telegram(env)
    stream = env.chat.follow(entry.turn, env.runner.stream_chat(entry.session_id, "hi"))
    async for event in stream:
        if event.type == "done":
            break
    await stream.aclose()
    assert await status_of(env, entry.turn.id) == "done"


async def test_a_reply_left_running_by_an_earlier_process_reads_interrupted_and_does_not_keep_the_session(env):
    await put(env, "user", session="old", age=IDLE)
    orphan = await put(env, "assistant", "running", session="old", age=IDLE)
    shown = {m["id"]: m["status"] for m in (await env.chat.page())["messages"]}
    assert shown[orphan] == "interrupted"
    await env.chat.send("new", None)
    await settled(env)
    assert (await rows(env))[-1].session_id != "old"


async def test_finish_twice_changes_nothing(env):
    entry = await telegram(env)
    await env.chat.finish(entry.turn, "done")
    await env.chat.finish(entry.turn, "failed", "late text")
    finished = await row(env, entry.turn.id)
    assert (finished.status, finished.parts) == ("done", [])


async def test_a_database_failure_during_a_save_does_not_break_the_turn(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "SAVE_SECONDS", -1.0)
    monkeypatch.setattr(owner_chat, "SAVE_AGAIN_SECONDS", (0.01, 0.01))
    entry = await telegram(env)
    env.db.broken = True
    events = await run_telegram(env, entry)
    assert [e.type for e in events] == ["text_delta", "done"]
    assert env.chat._turns == {}  # given up, not open for ever


@pytest.mark.parametrize("failures", [1, 2])
async def test_the_last_save_is_tried_again_and_loses_no_text(env, monkeypatch, failures):
    monkeypatch.setattr(owner_chat, "SAVE_AGAIN_SECONDS", (0.05, 0.05))
    entry = await telegram(env)
    env.db.failures = failures
    running = asyncio.create_task(run_telegram(env, entry))
    await until(lambda: entry.turn.finished)
    assert env.chat._turns[entry.turn.id].parts == [{"type": "text", "text": "ok"}]  # it still reads as running
    await running
    shown = (await env.chat.page())["messages"][-1]
    assert (shown["status"], shown["parts"]) == ("done", [{"type": "text", "text": "ok"}])


async def test_a_card_pushed_while_the_reply_is_saved_for_the_last_time_is_not_added(env):
    entry = await telegram(env)
    entry.turn.activity = "writing"
    saving, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving, go_on)
    ending = asyncio.create_task(env.chat.finish(entry.turn, "done", "text"))
    await saving.wait()
    env.surfaces.push_listeners[0](entry.session_id, "late", "Late", "app")
    go_on.set()
    await ending
    assert (await row(env, entry.turn.id)).parts == entry.turn.parts == [{"type": "text", "text": "text"}]


async def test_a_message_that_cannot_be_saved_still_gets_its_telegram_answer_and_no_turn(env):
    env.db.broken = True
    entry = await telegram(env, session_id="tg-1")
    assert (entry.turn, entry.session_id, entry.channel) == (None, "tg-1", "telegram:42")
    with pytest.raises(NotSaved):
        await env.chat.send("from the app", None)


async def test_a_repeated_client_id_gives_the_same_reply_and_runs_nothing_again(env):
    first = await env.chat.send("once", "c-1")
    await settled(env)
    again = await env.chat.send("once", "c-1")
    await settled(env)
    assert again == first
    assert len(env.runner.calls) == 1
    assert [r.role for r in await rows(env)] == ["user", "assistant"]


# ---- reading -----------------------------------------------------------------------------------------------------


async def ids_of(page: dict) -> list[int]:
    return [m["id"] for m in page["messages"]]


async def test_page_gives_the_newest_before_after_and_more(env):
    ids = [await put(env, "user", age=100 - i) for i in range(5)]
    newest = await env.chat.page(limit=2)
    assert (await ids_of(newest), newest["more"]) == (ids[3:], True)
    older = await env.chat.page(before=ids[3], limit=2)
    assert (await ids_of(older), older["more"]) == (ids[1:3], True)
    oldest = await env.chat.page(before=ids[1], limit=2)
    assert (await ids_of(oldest), oldest["more"]) == (ids[:1], False)
    newer = await env.chat.page(after=ids[1], limit=2)
    assert (await ids_of(newer), newer["more"]) == (ids[2:4], True)
    last = await env.chat.page(after=ids[3], limit=2)
    assert (await ids_of(last), last["more"]) == (ids[4:], False)


async def test_a_read_with_the_last_rev_waits_without_the_database_and_returns_soon_after_a_change(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "GATHER_SECONDS", 0.01)
    last = await put(env, "user")
    seen = (await env.chat.page())["rev"]
    opened = env.db.opened
    waiting = asyncio.create_task(env.chat.page(after=last, seen=seen))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    assert env.db.opened == opened
    await env.chat.send("go", None)
    page = await asyncio.wait_for(waiting, 2)
    assert page["rev"] != seen
    assert len(page["messages"]) == 2


async def test_a_read_with_the_last_rev_returns_after_the_time_limit_without_a_change(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "WAIT_SECONDS", 0.1)
    monkeypatch.setattr(owner_chat, "GATHER_SECONDS", 0.01)
    last = await put(env, "user")
    seen = (await env.chat.page())["rev"]
    page = await asyncio.wait_for(env.chat.page(after=last, seen=seen), 2)
    assert (page["rev"], page["messages"]) == (seen, [])


async def test_a_card_a_running_reply_has_just_made_is_open(env, gate):
    env.runner.script = blocked_on(gate)
    reply = await env.chat.send("x", None)
    await until(lambda: env.chat._turns[reply].parts)
    turn = env.chat._turns[reply]
    async with env.db.inner.session() as s:
        s.add(card(env, f"{env.agent}-new", "live"))
        await s.commit()
    env.surfaces.push_listeners[0](turn.session_id, f"{env.agent}-new", "T", "micro_app")
    shown = (await env.chat.page())["messages"][-1]
    assert (await row(env, reply)).parts == []  # not saved yet
    assert [p.get("state") for p in shown["parts"]] == [None, "open"]
    gate.set()
    await settled(env)
    assert [p.get("state") for p in (await env.chat.page())["messages"][-1]["parts"]] == [None, "open"]


async def test_a_table_in_a_reply_is_read_as_a_list_and_the_owners_own_text_is_left(env):
    table = "| A | B |\n|---|---|\n| 1 | 2 |"
    for role in ("user", "assistant"):
        await put(env, role, parts=[{"type": "text", "text": table}])
    shown = [m["parts"][0]["text"] for m in (await env.chat.page())["messages"]]
    assert shown == [table, "**A — B**\n- 1 — 2"]
    assert [r.parts[0]["text"] for r in await rows(env)] == [table, table]


async def test_a_client_that_catches_up_does_not_wait_between_pages(env):
    ids, got = [await put(env, "user", age=10 - i) for i in range(5)], []
    while True:
        page = await asyncio.wait_for(env.chat.page(after=got[-1] if got else 0, limit=2), 2)
        got += await ids_of(page)
        assert page["rev"] == env.chat._rev
        if not page["more"]:
            break
    assert got == ids


async def test_what_changed_while_a_client_caught_up_is_read_at_once_with_the_rev_of_the_first_page(env):
    entry = await telegram(env)
    for i in range(3):
        await put(env, "user", age=10 - i)
    first = await env.chat.page(after=entry.turn.id - 1, seen="old", limit=2)
    assert (first["messages"][0]["status"], first["more"]) == ("running", True)
    await env.chat.finish(entry.turn, "done", "text")
    last = await env.chat.page(after=first["messages"][-1]["id"], limit=2)
    assert last["more"] is False
    again = await asyncio.wait_for(env.chat.page(after=entry.turn.id - 1, seen=first["rev"], limit=2), 2)
    assert again["messages"][0]["status"] == "done"


async def test_a_reply_that_is_written_fast_is_read_a_few_times_a_second(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "GATHER_SECONDS", 0.2)

    async def script(sid, text):
        for _ in range(100):
            yield ev("text_delta", "word ")
            await asyncio.sleep(0.01)
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    seen, reads, start = (await env.chat.page())["rev"], 0, time.monotonic()
    while True:
        page = await env.chat.page(after=reply - 1, seen=seen)
        seen, reads = page["rev"], reads + 1
        if page["messages"][-1]["status"] != "running":
            break
    assert reads <= (time.monotonic() - start) / 0.2 + 2


async def test_a_change_during_a_read_is_not_in_its_rev(env):
    entry = await telegram(env)
    reading, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (reading, go_on)
    read = asyncio.create_task(env.chat.page(after=0))
    await reading.wait()
    entry.turn.write("text")
    env.chat._note_change()
    go_on.set()
    assert (await read)["rev"] != env.chat._rev  # so the next read does not wait


async def test_a_question_is_never_stored_without_its_reply(env, monkeypatch):
    flush, calls = AsyncSession.flush, []

    async def second_fails(self, *args):
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError("down")
        await flush(self, *args)

    monkeypatch.setattr(AsyncSession, "flush", second_fails)
    with pytest.raises(NotSaved):
        await env.chat.send("x", "c")
    monkeypatch.undo()
    assert await rows(env) == []
    reply = await env.chat.send("x", "c")  # the same client_id is new, and runs
    await settled(env)
    assert await status_of(env, reply) == "done"


async def test_a_part_of_an_unknown_kind_does_not_break_the_read(env):
    await put(env, "assistant", parts=[{"type": "text", "text": "a"}, {"type": "later"}])
    assert (await env.chat.page())["messages"][0]["parts"] == [{"type": "text", "text": "a"}, {"type": "later"}]


async def test_every_answer_names_the_cards_that_are_open_now_and_no_others(env):
    closed = {"type": "surface", "surface_id": f"{env.agent}-res", "title": "T", "kind": "micro_app"}
    first, last = [await put(env, "assistant", age=2 - i, parts=[closed]) for i in range(2)]
    async with env.db.inner.session() as s:
        for name, status in (("b", "live"), ("a", "live"), ("res", "resolved"), ("exp", "expired")):
            s.add(card(env, f"{env.agent}-{name}", status))
        other = card(env, f"{env.agent}-other", "live")
        other.agent_id = "another-agent"
        s.add(other)
        await s.commit()
    after_a_restart = {"after": last, "seen": "deadbeef-7"}  # nothing to read, and a rev of an earlier run
    for query in ({}, {"after": first}, {"after": last}, {"before": last}, after_a_restart):
        page = await asyncio.wait_for(env.chat.page(**query), 5)
        assert page["open_surfaces"] == [f"{env.agent}-a", f"{env.agent}-b"], query


@pytest.mark.parametrize("closes", ["while the next read waits", "while the answer is on its way"])
async def test_a_read_says_at_once_that_a_card_was_closed_also_before_the_first_message_of_this_run(env, closes):
    shown = f"{env.agent}-shown"
    async with env.db.inner.session() as s:
        s.add(card(env, shown, "live"))
        await s.commit()
    part = {"type": "surface", "surface_id": shown, "title": "T", "kind": "micro_app"}
    last = await put(env, "assistant", parts=[part])

    async def close() -> None:
        async with env.db.inner.session() as s:
            await s.execute(update(A2uiSurface).where(A2uiSurface.surface_id == shown).values(status="resolved"))
            await s.commit()
        for listener in env.surfaces.close_listeners:
            listener()

    answer = await env.chat.page()
    assert (answer["messages"][0]["parts"][0]["state"], answer["open_surfaces"]) == ("open", [shown])
    if closes == "while the answer is on its way":
        await close()
    read = asyncio.create_task(env.chat.page(after=last, seen=answer["rev"]))
    if closes == "while the next read waits":
        await asyncio.sleep(0.05)
        assert not read.done()
        await close()
    page = await asyncio.wait_for(read, 5)
    assert (page["messages"], page["open_surfaces"]) == ([], [])


async def test_a_surface_part_shows_its_state_when_read_and_the_stored_part_is_unchanged(env):
    async with env.db.inner.session() as s:
        for name, status in (("live", "live"), ("res", "resolved"), ("exp", "expired")):
            s.add(card(env, f"{env.agent}-{name}", status))
        await s.commit()
    parts = [
        {"type": "surface", "surface_id": f"{env.agent}-{name}", "title": name, "kind": "app"}
        for name in ("live", "res", "exp", "gone")
    ]
    await put(env, "assistant", parts=parts)
    shown = (await env.chat.page())["messages"][0]["parts"]
    assert [(p["state"], p.get("message")) for p in shown] == [
        ("open", None),
        ("closed", "This was answered or closed."),
        ("closed", "This is no longer available."),
        ("closed", "This is no longer available."),
    ]
    assert (await rows(env))[0].parts == parts


async def test_a_user_message_carries_its_client_id_and_others_null(env):
    reply = await env.chat.send("hi", "c1")
    await settled(env)
    first, second = (await env.chat.page())["messages"]
    assert (first["client_id"], second["id"], second["client_id"]) == ("c1", reply, None)


async def test_the_gather_time_grows_with_the_running_text(env, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "GATHER_SECONDS", 0.0)
    monkeypatch.setattr(owner_chat, "GATHER_MAX_SECONDS", 1.5)
    last = await put(env, "user")
    env.runner.script = blocked_on(gate)
    reply = await env.chat.send("x", None)
    await until(lambda: env.chat._turns[reply].parts)
    took = []
    for chars in (0, 90_000):
        env.chat._turns[reply].parts = [{"type": "text", "text": "a" * chars}]
        waiting = asyncio.create_task(env.chat.page(after=last, seen=env.chat._rev))
        await asyncio.sleep(0.05)
        start = time.monotonic()
        env.chat._note_change()
        await waiting
        took.append(time.monotonic() - start)
    assert took[0] < 0.8 < 1.4 < took[1]


async def test_a_stopping_server_saves_what_the_running_reply_says(env, gate):
    env.runner.script = blocked_on(gate, swallow_cancel=True)
    reply = await env.chat.send("x", None)
    waiting = await env.chat.send("y", None)
    await until(lambda: env.chat._turns[reply].parts)
    await env.chat.close()
    assert ((await row(env, reply)).status, (await row(env, reply)).parts) == (
        "interrupted",
        [{"type": "text", "text": "a"}],
    )
    assert await status_of(env, waiting) == "interrupted"
    assert env.runner.ran == ["x"]


async def test_a_second_tap_on_stop_does_not_cut_off_the_saving(env, gate):
    env.runner.script = blocked_on(gate, swallow_cancel=True)
    reply = await env.chat.send("go", None)
    await until(lambda: env.chat._turns[reply].parts)
    saving, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving, go_on)
    env.chat.stop(reply)
    await saving.wait()
    env.chat.stop(reply)
    await asyncio.sleep(0.01)
    shown = (await env.chat.page())["messages"][-1]
    assert (shown["status"], shown["parts"]) == ("running", [{"type": "text", "text": "a"}])
    go_on.set()
    await settled(env)
    assert (await env.chat.page())["messages"][-1]["status"] == "stopped"


async def test_a_second_tap_on_stop_does_not_cut_off_what_the_turn_does_at_its_end(env, gate):
    ending, go_on, ended = asyncio.Event(), asyncio.Event(), []

    async def script(sid, text):
        yield ev("text_delta", "a")
        with contextlib.suppress(asyncio.CancelledError):
            await gate.wait()
        ending.set()
        await go_on.wait()  # stream_chat keeps the turn in the memory here
        ended.append(text)
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await until(lambda: env.chat._turns[reply].parts)
    env.chat.stop(reply)
    await asyncio.wait_for(ending.wait(), 3)
    env.chat.stop(reply)
    await asyncio.sleep(0.01)
    go_on.set()
    await settled(env)
    assert (ended, await status_of(env, reply)) == (["go"], "stopped")


@pytest.mark.parametrize("tapped", [False, True])
async def test_a_turn_that_cannot_even_start_ends_as_failed(env, tapped):
    saving, go_on = asyncio.Event(), asyncio.Event()

    def broken(*_args, **_kwargs):
        env.db.pause = (saving, go_on)
        raise RuntimeError("no dispatcher")

    env.runner.stream_chat = broken
    reply = await env.chat.send("go", None)
    await asyncio.wait_for(saving.wait(), 3)
    if tapped:
        env.chat.stop(reply)  # while its end is being saved
        await asyncio.sleep(0.01)
    go_on.set()
    await settled(env)
    assert await status_of(env, reply) == "failed"


async def test_a_reply_whose_last_save_is_cancelled_does_not_stay_open(env):
    entry = await telegram(env)
    saving, never = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving, never)
    ending = asyncio.create_task(env.chat.finish(entry.turn, "done"))
    await saving.wait()
    ending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ending
    assert env.chat._turns == {}
    assert (await env.chat.page())["messages"][-1]["status"] == "interrupted"


@pytest.mark.parametrize("name", ["\u00b2", "x", "9" * 5000, "0"])
async def test_a_stop_of_something_that_is_no_reply_is_no_error(client, name):
    response = await client.post(f"/conversation/messages/{name}/stop", headers=OWNER)
    assert (response.status_code, response.json()) == (200, {"ok": True})


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_stopping_server_lets_a_last_save_end(env, gate, stopped):
    env.runner.script = blocked_on(gate, swallow_cancel=True)
    reply = await env.chat.send("x", None)
    await until(lambda: env.chat._turns[reply].parts)
    saving, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving, go_on)
    if stopped:
        env.chat.stop(reply)
    else:
        gate.set()
    await saving.wait()
    closing = asyncio.create_task(env.chat.close())
    await asyncio.sleep(0.01)
    assert not closing.done()
    go_on.set()
    await closing
    assert await status_of(env, reply) == ("stopped" if stopped else "done")


async def test_a_stop_while_the_last_save_is_tried_again_changes_nothing(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "SAVE_AGAIN_SECONDS", (0.1, 0.1))
    reply = await env.chat.send("x", None)
    turn = env.chat._turns[reply]
    env.db.failures = 1
    await until(lambda: turn.finished and not env.db.failures)
    assert env.chat.stop(reply) is True
    await env.chat.close()  # the server stops right then, and still waits for the save
    assert await status_of(env, reply) == "done"


async def test_a_stopping_server_waits_for_a_telegram_reply_that_is_being_saved(env, monkeypatch):
    monkeypatch.setattr(owner_chat, "SAVE_AGAIN_SECONDS", (0.1, 0.1))
    entry = await telegram(env)
    env.db.failures = 1
    ending = asyncio.create_task(env.chat.finish(entry.turn, "done", "text"))
    await until(lambda: entry.turn.finished and not env.db.failures)
    await env.chat.close()
    assert await status_of(env, entry.turn.id) == "done"
    await ending


async def test_text_the_database_cannot_hold_is_kept_without_it(env):
    async def script(sid, text):
        yield ev("text_delta", "a\x00b\ud800c")
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("q\x00\udfff", None)
    await settled(env)
    assert [r.parts[0]["text"] for r in await rows(env)] == ["q\ufffd", "ab\ufffdc"]
    assert await status_of(env, reply) == "done"


async def test_a_running_reply_with_a_broken_character_can_be_read(env, client, gate):
    async def script(sid, text):
        yield ev("text_delta", "\x00so \ud83d")
        await gate.wait()
        yield ev("text_delta", "\ude00 far")
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await until(lambda: env.chat._turns[reply].parts)
    halfway = await client.get("/conversation/messages", headers=OWNER)
    assert halfway.json()["messages"][-1]["parts"] == [{"type": "text", "text": "so \ufffd"}]
    gate.set()
    await settled(env)
    assert (await row(env, reply)).parts == [{"type": "text", "text": "so \U0001f600 far"}]  # the two halves are one


async def test_a_card_belongs_to_the_new_reply_while_the_one_before_is_still_being_saved(env):
    first, second = await telegram(env, "one"), await telegram(env, "two")
    assert first.session_id == second.session_id
    first.turn.activity = second.turn.activity = "writing"
    saving, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving, go_on)
    ending = asyncio.create_task(env.chat.finish(first.turn, "done", "text"))
    await saving.wait()
    env.surfaces.push_listeners[0](second.session_id, "card", "Card", "app")
    go_on.set()
    await ending
    assert [p["type"] for p in second.turn.parts] == ["surface"]
    assert [p["type"] for p in (await row(env, first.turn.id)).parts] == ["text"]
    await env.chat.finish(second.turn, "done")


@pytest.mark.parametrize("old", ["deadbeef-7", "deadbeef-more", "", "x" * 5000, "a b\n c", "-", "\u00e9-1"])
async def test_a_rev_of_an_earlier_run_gives_the_messages_after_at_once(env, old):
    ids = [await put(env, "user", age=10 - i) for i in range(4)]
    page = await asyncio.wait_for(env.chat.page(after=ids[0], seen=old, limit=2), 1)
    assert (page["reset"], page["more"], await ids_of(page)) == (False, True, ids[1:3])
    assert page["rev"] == env.chat._rev
    page = await asyncio.wait_for(env.chat.page(after=ids[2], seen=old, limit=2), 1)
    assert (page["reset"], page["more"], await ids_of(page)) == (False, False, ids[3:])
    assert page["rev"] == env.chat._rev


async def test_an_old_rev_without_after_or_with_before_reads_as_without_rev(env):
    ids = [await put(env, "user", age=10 - i) for i in range(4)]
    for kw in ({}, {"before": ids[3]}):
        plain = await env.chat.page(limit=2, **kw)
        old = await env.chat.page(seen="deadbeef-7", limit=2, **kw)
        assert old == plain and old["reset"] is False
    assert await ids_of(await env.chat.page(before=ids[3], seen="deadbeef-7", limit=2)) == ids[1:3]


async def test_a_reply_running_at_a_restart_reads_interrupted_for_a_client_asking_from_below(env):
    below = await put(env, "user", session="old", age=IDLE)
    orphan = await put(env, "assistant", "running", session="old", age=IDLE)
    page = await asyncio.wait_for(env.chat.page(after=below - 1, seen="deadbeef-7"), 1)
    assert {m["id"]: m["status"] for m in page["messages"]}[orphan] == "interrupted"
    assert page["reset"] is False


async def test_a_finished_reply_is_never_shown_interrupted_when_the_finish_comes_first(env):
    entry = await telegram(env)
    reader_in, reader_go = asyncio.Event(), asyncio.Event()
    env.db.pause = (reader_in, reader_go)
    reading = asyncio.create_task(env.chat.page())  # takes its view of the running replies, then waits at the database
    await reader_in.wait()
    await env.chat.finish(entry.turn, "done")
    reader_go.set()
    shown = next(m for m in (await reading)["messages"] if m["id"] == entry.turn.id)
    assert shown["status"] != "interrupted"


async def test_a_finished_reply_is_never_shown_interrupted_when_the_read_comes_first(env):
    entry = await telegram(env)
    saving_in, saving_go = asyncio.Event(), asyncio.Event()
    env.db.pause = (saving_in, saving_go)
    finishing = asyncio.create_task(env.chat.finish(entry.turn, "done"))  # waits at the database to save
    await saving_in.wait()
    shown = next(m for m in (await env.chat.page())["messages"] if m["id"] == entry.turn.id)
    assert shown["status"] == "running"
    saving_go.set()
    await finishing
    shown = next(m for m in (await env.chat.page())["messages"] if m["id"] == entry.turn.id)
    assert shown["status"] == "done"


# ---- admission ---------------------------------------------------------------------------------------------------


class Untouched:
    def __getattr__(self, name):
        raise AssertionError(f"touched {name}")


async def test_off_leaves_the_call_as_it_is_and_touches_neither_guard_nor_database():
    settings = make_settings(companion_chat_enabled=False)
    chat = OwnerChat(database=Untouched(), settings=settings, runner=FakeRunner(), guard=Untouched())
    body = {"platform": "telegram", "chat_id": 42, "session_id": "mine"}
    entry = await chat.admit(request(), body, "hi")
    assert (entry.session_id, entry.channel, entry.turn) == ("mine", "telegram:42", None)
    assert await chat.guest_session("mine") == "mine"
    assert await chat.may_end(request(), "mine") is True
    assert (await chat.admit(request(), {}, "hi")).session_id


async def test_an_unproven_caller_gets_neither_the_channel_nor_a_session_of_the_shared_chat(env):
    await put(env, "user", session="shared")
    entry = await env.chat.admit(request(), {"platform": "telegram", "chat_id": 42, "session_id": "shared"}, "hi")
    assert entry.channel is None
    assert entry.session_id != "shared"
    assert entry.turn is None
    assert len(await rows(env)) == 1
    assert await env.chat.may_end(request(), "shared") is False
    assert await env.chat.may_end(request(OWNER_SECRET), "shared") is True


async def test_a_bot_without_the_owners_secret_is_warned_about_once(env, caplog):
    for _ in range(2):
        await telegram(env, request_=request())
    await telegram(env, request_=request(), chat_id=99)
    assert [r.getMessage() for r in caplog.records if "NOUS_OWNER_ROUTE_SECRET" in r.getMessage()] == [
        "a message of the owner's Telegram chat came without the owner's secret, so it is not part of the shared chat: "
        "set NOUS_OWNER_ROUTE_SECRET for the bot"
    ]


async def test_an_unproven_caller_keeps_its_own_session_and_other_channels(env):
    entry = await env.chat.admit(request(), {"platform": "telegram", "chat_id": 99, "session_id": "theirs"}, "hi")
    assert (entry.session_id, entry.channel) == ("theirs", "telegram:99")
    assert await env.chat.may_end(request(), "theirs") is True


async def test_a_session_that_cannot_be_looked_up_counts_as_the_owners(env):
    env.db.broken = True
    assert await env.chat.guest_session("anything") != "anything"
    assert await env.chat.may_end(request(), "anything") is False


async def test_the_owner_outside_the_telegram_chat_gets_no_reply_of_the_shared_chat(env):
    entry = await env.chat.admit(request(OWNER_SECRET), {"platform": "telegram", "chat_id": 7}, "hi")
    assert (entry.channel, entry.turn) == ("telegram:7", None)
    assert await rows(env) == []


async def test_a_call_that_only_names_the_owners_channel_gets_no_reply_of_the_shared_chat(env):
    entry = await env.chat.admit(request(OWNER_SECRET), {"channel": "telegram:42", "session_id": "ping"}, "hi")
    assert (entry.session_id, entry.channel, entry.turn) == ("ping", "telegram:42", None)
    assert await rows(env) == []


async def test_the_sweep_deletes_rows_older_than_a_year_of_this_agent_with_the_switch_off(env):
    env.settings.companion_chat_enabled = False
    other = f"other-{uuid4().hex}"
    year = 366 * 86400
    old = await put(env, "user", age=year)
    hidden = await put(env, "user", age=year, status="deleted")
    stranger = await put(env, "user", age=year, agent=other)
    recent = await put(env, "user", age=364 * 86400)
    assert await env.chat.sweep() == 2
    assert {r.id for r in await rows(env)} >= {recent} and not {old, hidden} & {r.id for r in await rows(env)}
    async with env.db.inner.session() as s:
        assert (await s.execute(select(ChatMessage.id).where(ChatMessage.id == stranger))).first() is not None


async def test_the_retention_loop_sweeps_at_the_start_and_again_after_a_day_and_survives_an_error(monkeypatch, caplog):
    from nous import main

    real_sleep, pauses, calls = asyncio.sleep, [], []

    class Chat:
        async def sweep(self) -> int:
            calls.append(1)
            if len(calls) == 2:
                raise RuntimeError("secret text")
            return 0

    async def pause(seconds: float) -> None:
        pauses.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(main.asyncio, "sleep", pause)
    task = asyncio.create_task(main._owner_chat_retention_loop(Chat()))
    await real_sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert set(pauses) == {86400} and len(calls) >= 3 and task.done()  # start, a day later, an error, and it goes on
    assert "RuntimeError" in caplog.text and "secret text" not in caplog.text


# ---- routes ------------------------------------------------------------------------------------------------------


@pytest.fixture
async def client(env):
    app = Starlette(routes=build_owner_chat_routes(env.chat, env.guard))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


OWNER = {"x-nous-owner-secret": OWNER_SECRET}


def code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


async def test_the_routes_refuse_a_caller_without_a_secret(client):
    assert (await client.get("/conversation/messages")).status_code == 403
    assert (await client.post("/conversation/messages", json={"text": "x"})).status_code == 403
    assert (await client.post("/conversation/new")).status_code == 403


async def test_the_routes_answer_404_while_the_setting_is_off(env, client):
    env.settings.companion_chat_enabled = False
    for response in (
        await client.get("/conversation/messages", headers=OWNER),
        await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER),
        await client.post("/conversation/messages/1/stop", headers=OWNER),
        await client.post("/conversation/new", headers=OWNER),
    ):
        assert (response.status_code, code(response)) == (404, "CHAT_OFF")


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"text": 5},
        {"text": "   "},
        {"text": "hi", "client_id": 5},
        {"text": "hi", "client_id": ""},
        {"text": "hi", "client_id": "x" * 65},
        {"text": "hi", "client_id": "a\x00b"},
        {"text": "hi", "client_id": "a\ud83d"},
    ],
)
async def test_a_bad_message_is_a_400(client, body):
    # json.dumps writes half of a surrogate pair as an escape, as a client can; httpx refuses to.
    response = await client.post("/conversation/messages", content=json.dumps(body), headers=OWNER)
    assert (response.status_code, code(response)) == (400, "BAD_REQUEST")


async def test_a_body_that_is_not_json_is_a_400(client):
    response = await client.post("/conversation/messages", content=b"\xff{", headers=OWNER)
    assert (response.status_code, code(response)) == (400, "BAD_REQUEST")


async def test_a_message_over_the_limit_is_a_413_and_one_at_the_limit_is_taken(env, client):
    too_long = await client.post("/conversation/messages", json={"text": "x" * 32_001}, headers=OWNER)
    assert (too_long.status_code, code(too_long)) == (413, "TOO_LONG")
    assert await rows(env) == []
    assert (await client.post("/conversation/messages", json={"text": "x" * 32_000}, headers=OWNER)).status_code == 202


@pytest.mark.parametrize("query", ["before=x", "after=1.5", "limit=many", f"after={2**63}", f"before=-{2**70}"])
async def test_a_read_with_a_number_that_is_not_one_is_a_400(client, query):
    response = await client.get(f"/conversation/messages?{query}", headers=OWNER)
    assert (response.status_code, code(response)) == (400, "BAD_REQUEST")


@pytest.mark.parametrize(("asked", "got"), [(-5, 1), (0, 1), (1, 1), (9999, 3)])
async def test_the_limit_of_a_read_is_kept_in_range(env, client, asked, got):
    for i in range(3):
        await put(env, "user", age=10 - i)
    page = (await client.get(f"/conversation/messages?limit={asked}", headers=OWNER)).json()
    assert len(page["messages"]) == got


async def test_a_message_is_answered_202_with_its_reply_id_and_a_repeat_gives_the_same(env, client):
    first = await client.post("/conversation/messages", json={"text": " hi ", "client_id": "c"}, headers=OWNER)
    again = await client.post("/conversation/messages", json={"text": " hi ", "client_id": "c"}, headers=OWNER)
    assert (first.status_code, again.status_code) == (202, 202)
    assert first.json() == again.json()
    await settled(env)
    assert env.runner.calls[0][1] == "hi"


async def test_too_many_waiting_replies_is_a_429(env, client, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "WAITING_MAX", 2)
    env.runner.script = blocked_on(gate)
    for _ in range(2):
        assert (await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER)).status_code == 202
    busy = await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER)
    assert (busy.status_code, code(busy)) == (429, "BUSY")
    gate.set()
    await settled(env)
    assert (await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER)).status_code == 202


async def test_messages_sent_at_once_stay_within_the_limit(env, client, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "WAITING_MAX", 2)
    env.runner.script = blocked_on(gate)
    sent = [client.post("/conversation/messages", json={"text": f"m{i}"}, headers=OWNER) for i in range(5)]
    assert sorted(r.status_code for r in await asyncio.gather(*sent)) == [202, 202, 429, 429, 429]
    assert len(await rows(env)) == 4
    gate.set()
    await settled(env)


async def test_a_repeat_of_a_waiting_message_is_not_too_many(env, client, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "WAITING_MAX", 1)
    env.runner.script = blocked_on(gate)
    body = {"text": "x", "client_id": "c"}
    first = await client.post("/conversation/messages", json=body, headers=OWNER)
    again = await client.post("/conversation/messages", json=body, headers=OWNER)
    assert (again.status_code, again.json()) == (202, first.json())
    gate.set()
    await settled(env)


async def test_a_telegram_message_is_taken_however_many_wait(env, gate, monkeypatch):
    monkeypatch.setattr(owner_chat, "WAITING_MAX", 1)
    env.runner.script = blocked_on(gate)
    await env.chat.send("x", None)
    entry = await telegram(env)
    assert entry.turn is not None
    await env.chat.finish(entry.turn, "done")
    gate.set()
    await settled(env)


async def test_a_message_that_cannot_be_saved_is_a_503(env, client):
    env.db.broken = True
    response = await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER)
    assert (response.status_code, code(response)) == (503, "NOT_SAVED")


async def test_a_read_that_fails_is_a_503(env, client):
    env.db.broken = True
    response = await client.get("/conversation/messages", headers=OWNER)
    assert (response.status_code, code(response)) == (503, "NOT_READ")


async def test_slash_new_starts_a_new_chat_and_is_not_a_message(env, client):
    await put(env, "user")
    response = await client.post("/conversation/messages", json={"text": "  /NEW "}, headers=OWNER)
    assert (response.status_code, response.json()) == (202, {"new": True})
    assert [r.role for r in await rows(env)] == ["user", "new"]
    assert env.runner.calls == []


HELLO = ("/conversation/messages", {"text": "hi", "client_id": "n"})
NEW = ("/conversation/new", {"client_id": "n"})
SLASH_NEW = ("/conversation/messages", {"text": "/new", "client_id": "n"})
route_and_text = pytest.mark.parametrize(
    ("call", "answer"), [(NEW, {"ok": True}), (SLASH_NEW, {"new": True})], ids=["route", "text"]
)


async def post(env: Env, path: str, body: dict) -> httpx.Response:
    """A call to the routes of the chat as it is now, so also after a restart."""
    app = Starlette(routes=build_owner_chat_routes(env.chat, env.guard))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.post(path, json=body, headers=OWNER)


@pytest.mark.parametrize("restart", [False, True], ids=["", "restart"])
@pytest.mark.parametrize(
    ("before", "markers"),
    [(["user"], ["n"]), (["user", "new"], [None]), ([], [])],
    ids=["a chat to end", "one just ended", "an empty one"],
)
@route_and_text
async def test_a_new_chat_sent_again_does_not_cut_off_what_came_in_between(env, call, answer, before, markers, restart):
    for role in before:
        await put(env, role)
    first = await post(env, *call)  # its answer is lost
    entry = await telegram(env, "in between")
    await run_telegram(env, entry)
    if restart:
        env.chat = OwnerChat(database=env.db, settings=env.settings, runner=env.runner, guard=env.guard)
    again = await post(env, *call)
    assert [(r.status_code, r.json()) for r in (first, again)] == [(202, answer)] * 2
    await env.chat.send("next", None)
    await settled(env)
    assert (await rows(env))[-1].session_id == entry.session_id
    assert entry.session_id not in env.runner.ended
    assert [m["client_id"] for m in (await env.chat.page())["messages"] if m["role"] == "new"] == markers


@route_and_text
async def test_the_late_first_try_of_a_new_chat_changes_nothing(env, call, answer):
    """The client had sent it again by then, and its next message is in the new chat."""
    await env.chat.send("one", None)
    await settled(env)
    again = await post(env, *call)
    await env.chat.send("two", None)
    await settled(env)
    late = await post(env, *call)
    await env.chat.send("three", None)
    await settled(env)
    assert [(r.status_code, r.json()) for r in (again, late)] == [(202, answer)] * 2
    one, _, new, *others = await rows(env)
    assert new.role == "new" and [r.role for r in others] == ["user", "assistant"] * 2
    assert one.session_id not in {r.session_id for r in others} and len(await sessions(env)) == 2


async def test_the_same_new_chat_twice_at_once_is_one(env):
    await put(env, "user")
    storing, go_on = asyncio.Event(), asyncio.Event()
    env.db.pause = (storing, go_on)
    first = asyncio.create_task(post(env, *NEW))
    await storing.wait()
    between = asyncio.create_task(telegram(env, "in between"))
    await asyncio.sleep(0.01)
    again = asyncio.create_task(post(env, *NEW))
    await asyncio.sleep(0.01)
    go_on.set()
    answers = [(await call).status_code for call in (first, again)]
    await env.chat.finish((await between).turn, "done")  # else a second marker would wait for this reply for ever
    assert answers == [202, 202]
    assert [r.role for r in await rows(env)] == ["user", "new", "user", "assistant"]


@pytest.mark.parametrize(("first", "second"), [(HELLO, NEW), (HELLO, SLASH_NEW), (NEW, HELLO), (SLASH_NEW, HELLO)])
async def test_a_client_id_of_a_message_is_refused_for_a_new_chat_and_the_other_way_round(env, first, second):
    assert (await post(env, *first)).status_code == 202
    await settled(env)
    kept = len(await rows(env))
    refused = await post(env, *second)
    assert refused.status_code == 400 and code(refused) == "BAD_REQUEST"
    assert len(await rows(env)) == kept


@pytest.mark.parametrize("client_id", [5, "", "x" * 65, "a\x00b"])
async def test_a_new_chat_with_a_bad_client_id_is_a_400(env, client_id):
    await put(env, "user")
    refused = await post(env, "/conversation/new", {"client_id": client_id})
    assert refused.status_code == 400 and code(refused) == "BAD_REQUEST"
    assert len(await rows(env)) == 1


@pytest.mark.parametrize(
    "sent", [{}, {"content": b"\xff{"}, {"content": b"[" * 200_000}, {"json": []}, {"json": {"client_id": None}}]
)
async def test_a_new_chat_without_a_client_id_takes_any_body(env, client, sent):
    await put(env, "user")
    response = await client.post("/conversation/new", headers=OWNER, **sent)
    assert (response.status_code, response.json()) == (202, {"ok": True})
    assert [r.role for r in await rows(env)] == ["user", "new"]


@pytest.mark.parametrize("text", ["/approve 3", "/start", "/answer 5", "/done", "/reject@nous_bot x", " /GOAL x"])
async def test_a_telegram_bot_command_is_refused(client, text):
    response = await client.post("/conversation/messages", json={"text": text}, headers=OWNER)
    assert (response.status_code, code(response)) == (422, "TELEGRAM_ONLY")


@pytest.mark.parametrize("text", ["/home/x", "/donex", "/approved", "see /approve"])
async def test_text_that_only_looks_like_a_command_is_a_message(env, client, text):
    response = await client.post("/conversation/messages", json={"text": text}, headers=OWNER)
    assert response.status_code == 202
    await settled(env)


async def test_stop_route_ends_a_running_reply_and_says_ok_for_anything_else(env, client, gate):
    env.runner.script = blocked_on(gate)
    reply = (await client.post("/conversation/messages", json={"text": "x"}, headers=OWNER)).json()["id"]
    await until(lambda: env.chat._turns[reply].parts)
    assert (await client.post(f"/conversation/messages/{reply}/stop", headers=OWNER)).json() == {"ok": True}
    await settled(env)
    for target in (str(reply), "999999999", "abc", "-1"):
        response = await client.post(f"/conversation/messages/{target}/stop", headers=OWNER)
        assert (response.status_code, response.json()) == (200, {"ok": True})


async def test_stop_route_refuses_only_a_reply_running_for_telegram(env, client):
    entry = await telegram(env)
    response = await client.post(f"/conversation/messages/{entry.turn.id}/stop", headers=OWNER)
    assert (response.status_code, code(response)) == (409, "TELEGRAM_REPLY")


async def test_new_route_names_the_door_it_came_through(env, client):
    await put(env, "user")
    assert (await client.post("/conversation/new", headers=OWNER)).status_code == 202
    await put(env, "user")
    proxied = {"x-nous-proxy-secret": PROXY_SECRET}
    assert (await client.post("/conversation/new", json={}, headers=proxied)).status_code == 202
    assert [(r.role, r.origin) for r in await rows(env) if r.role == "new"] == [
        ("new", "telegram"),
        ("new", "companion"),
    ]


async def test_steps_match_client_fixture_and_survive_the_last_save(env, monkeypatch):
    from pathlib import Path

    from nous.api import chat_steps

    expected = json.loads((Path(__file__).parent / "fixtures/chat/steps.json").read_text())[0]["steps"]
    now = 0
    monkeypatch.setattr(chat_steps, "time", SimpleNamespace(monotonic=lambda: now))

    async def script(sid, text):
        nonlocal now
        now = 100  # time waiting for the session lock is excluded
        yield ev("work_start")
        now += 12
        for i in range(5):
            yield ev("tool_start", tool="web_search")
            now += 1
            reason = "To check the last opening time" if i == 3 else None
            yield StreamEvent(type="tool_run", tool_name="web_search", reason=reason)
            now += 54 if i == 4 else 3
            yield StreamEvent(type="tool_end", tool_name="web_search", is_error=i == 4)
            now += 1
        yield ev("text_delta", "Before")
        yield ev("tool_start", tool="compose_surface")
        now += 13
        yield StreamEvent(type="tool_run", tool_name="compose_surface", reason="To compare the options")
        now += 2
        yield ev("tool_end", tool="compose_surface")
        yield ev("text_delta", "After")
        now += 1
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    assert (await row(env, reply)).steps == expected
    user, answer = (await env.chat.page())["messages"]
    assert user["steps"] is None and answer["steps"] == expected
    assert answer["parts"][0]["text"] == "Before\n\nAfter"


@pytest.mark.parametrize("action", ["read", "search"])
async def test_mail_reply_is_saved_as_streamed_and_marked_only_after_opening(env, action):
    reply_text = "Call +1 (555) 123-4567 about $84.10. See https://example.invalid/login for your bill."

    async def script(sid, text):
        yield ev("work_start")
        yield StreamEvent(type="tool_run", tool_name="read_email", reason="PrivateContent")
        yield StreamEvent(type="tool_end", tool_name="read_email", tool_input={"action": action})
        yield ev("text_delta", reply_text[:23])
        yield ev("text_delta", reply_text[23:])
        yield ev("done")

    env.runner.script = script
    reply = await env.chat.send("go", None)
    await settled(env)
    saved = await row(env, reply)
    assert "PrivateContent" not in str(saved.steps)
    assert bool(saved.steps.get("mail")) == (action == "read")
    assert saved.parts == [{"type": "text", "text": reply_text}]


async def test_a_failed_step_says_why_in_a_sentence_of_its_own(env):
    from pathlib import Path

    from nous.api.chat_steps import FAILURES

    fixture = json.loads((Path(__file__).parent / "fixtures/chat/step-failures.json").read_text(encoding="utf-8"))
    told = [item.get("failure") for item in fixture[0]["steps"]["items"]]
    assert told == [*FAILURES.values(), None]
    turn = (await telegram(env)).turn
    codes = [*FAILURES, None, "a later code"]
    for code in codes:
        await env.chat._take(turn, StreamEvent(type="tool_run", tool_name="bash"))
        await env.chat._take(turn, StreamEvent(type="tool_end", tool_name="bash", is_error=True, failure=code))
    await env.chat._take(turn, StreamEvent(type="tool_run", tool_name="bash"))
    await env.chat._take(turn, StreamEvent(type="tool_end", tool_name="bash", failure="slow"))

    async def shown():
        return [item.get("failure") for item in (await env.chat.page())["messages"][-1]["steps"]["items"]]

    assert (await shown())[:-1] == [*told, None, None]  # while it runs, before the open last line
    await env.chat.finish(turn, "done")
    assert await shown() == [*told, None, None]
    saved = (await row(env, turn.id)).steps["items"]
    assert [item.get("failure") for item in saved] == [*codes, None]
    assert "failure" not in saved[-1]


async def test_a_failed_step_keeps_its_reason_without_a_path(env):
    turn = (await telegram(env)).turn
    for reason in (
        "To read /home/sam/plans/garden.md, then C:\\plans\\beds.txt",
        "See https://a.example/x/y and/or 1/2/2026",
    ):
        await env.chat._take(turn, StreamEvent(type="tool_run", tool_name="read_file", reason=reason))
        await env.chat._take(turn, StreamEvent(type="tool_end", tool_name="read_file", is_error=True))
    await env.chat.finish(turn, "done")
    steps = (await row(env, turn.id)).steps["items"]
    assert [(step["state"], step["detail"]) for step in steps] == [
        ("failed", "To read garden.md, then beds.txt"),
        ("failed", "See https://a.example/x/y and/or 1/2/2026"),
    ]


async def test_progress_changes_wake_reads_and_time_alone_does_not(env, monkeypatch):
    from nous.api import chat_steps

    now = 0
    monkeypatch.setattr(chat_steps, "time", SimpleNamespace(monotonic=lambda: now))
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("tool_start", tool="web_search"))
    await env.chat._take(turn, ev("tool_start", tool="web_fetch"))
    now = 3
    rev = env.chat._rev
    await env.chat._take(turn, StreamEvent(type="tool_run", tool_name="web_search", reason="word " * 31))
    assert rev != env.chat._rev
    rev = env.chat._rev
    now = 7
    await env.chat._take(turn, ev("keepalive"))
    message = (await env.chat.page())["messages"][-1]
    assert message["activity"] == {"state": "tool", "tool": "web_fetch"}
    progress = message["steps"]
    assert rev == env.chat._rev and progress["seconds"] == progress["items"][0]["seconds"] == 7
    assert progress["items"][0]["detail"] == " ".join(["word"] * 24)
    await env.chat._take(turn, ev("tool_end", tool="web_search"))
    await env.chat._take(turn, ev("tool_run", tool="web_fetch"))
    now = 16
    await env.chat._take(turn, ev("tool_end", tool="web_fetch"))
    await env.chat.finish(turn, "done")
    steps = (await row(env, turn.id)).steps["items"]
    assert [(step["kind"], step["seconds"]) for step in steps] == [("search", 7), ("page", 9)]


@pytest.mark.parametrize("end", ["stopped", "failed", "interrupted"])
async def test_steps_without_text_are_saved_and_never_left_running(env, end):
    turn = (await telegram(env)).turn
    name = "made_up_private_tool"

    async def script():
        yield ev("tool_start", tool=name)
        yield StreamEvent(type="tool_run", tool_name=name, tool_input={"password": "made_up_value"})
        saved = await row(env, turn.id)
        assert not saved.parts and saved.steps["items"][0]["state"] == "running"
        live = (await env.chat.page())["messages"][-1]
        assert live["activity"]["state"] == "tool"
        assert not any(word in json.dumps(live) for word in (name, "made_up_value"))
        if end == "failed":
            yield ev("error", "private_failure")
        elif end == "stopped":
            turn.stopped = True
            raise asyncio.CancelledError

    if end == "interrupted":
        async for event in script():
            await env.chat._take(turn, event)
        del env.chat._turns[turn.id]  # simulate restart
    else:
        with contextlib.suppress(asyncio.CancelledError):
            async for _ in env.chat.follow(turn, script()):
                pass
    saved = await row(env, turn.id)
    answer = (await env.chat.page())["messages"][-1]
    assert answer["status"] == end
    [step] = answer["steps"]["items"]
    assert (step["state"], step["label"], step["detail"]) == ("stopped", "Used a tool", None)
    if end != "interrupted":
        assert saved.steps == answer["steps"]
    assert not any(
        word in json.dumps([answer, saved.parts, saved.steps]) for word in (name, "made_up_value", "private_failure")
    )


async def test_only_the_table_capable_client_gets_the_table(env, client):
    table = "Item | Size\n---|---\nBox | 5"
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("text_delta", table + "\x00"))
    for suffix in ("?tables=1", "", "?tables=true", "?tables=0"):
        page = (await client.get("/conversation/messages" + suffix, headers=OWNER)).json()
        shown = page["messages"][-1]["parts"][0]["text"]
        assert shown == (table if suffix == "?tables=1" else "**Item — Size**\n- Box — 5")
    await env.chat.finish(turn, "done")
    assert (await row(env, turn.id)).parts[0]["text"] == table


async def test_loader_is_invisible_and_the_limit_does_not_truncate_the_reply(env):
    turn = (await telegram(env)).turn
    for name in ["load_tools"] + ["mcp__sample__read", "bash"] * 22:
        for event in ("tool_start", "tool_run", "tool_end"):
            await env.chat._take(turn, ev(event, tool=name))
    await env.chat._take(turn, ev("text_delta", "Complete"))
    await env.chat.finish(turn, "done")
    answer = (await env.chat.page())["messages"][-1]
    assert [s["kind"] for s in answer["steps"]["items"]] == ["service", "command"] * 20
    assert answer["parts"][0]["text"] == "Complete"


@pytest.mark.parametrize(
    ("end", "state"), [("done", "done"), ("stopped", "stopped"), ("failed", "stopped"), ("interrupted", "stopped")]
)
async def test_only_a_reply_that_broke_off_ends_with_a_stopped_step(env, monkeypatch, end, state):
    from nous.api import chat_steps

    now = 0
    monkeypatch.setattr(chat_steps, "time", SimpleNamespace(monotonic=lambda: now))
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("work_start"))
    now = 12
    await env.chat.finish(turn, end)
    [step] = (await row(env, turn.id)).steps["items"]
    assert (step["kind"], step["state"], step["seconds"]) == ("think", state, 12)


async def test_short_thinking_at_the_end_of_a_reply_is_dropped(env):
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("work_start"))
    await env.chat.finish(turn, "done")
    assert (await row(env, turn.id)).steps is None


async def test_chart_is_saved_before_a_stop(env):
    data = {"kind": "figures", "title": "Orders", "items": [{"label": "Bowls", "value": "3"}]}
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("tool_run", tool="show_chart"))
    await env.chat._take(turn, StreamEvent(type="tool_end", tool_name="show_chart", tool_input=data))
    before = (await row(env, turn.id)).parts
    assert before == [{"type": "chart", "chart": data}]
    turn.stopped = True
    await env.chat.finish(turn, "interrupted")
    after = await row(env, turn.id)
    assert after.status == "stopped" and after.parts == before


# ---- next steps ---------------------------------------------------------------------------------------------------

STEPS = json.loads((Path(__file__).parent / "fixtures/chat/next-steps.json").read_text(encoding="utf-8"))["message"]


async def offered(env: Env, *more: StreamEvent, end: str = "done") -> int:
    """A reply that offers the fixture's steps. Its id."""

    async def run(sid, text):
        yield ev("text_delta", STEPS["parts"][0]["text"])
        for event in more:
            yield event
        yield ev("next_steps", "\n".join(STEPS["next"]))
        yield ev(end)

    env.runner.script = run
    reply = await env.chat.send("What is new?", None)
    await settled(env)
    env.runner.script = quick
    return reply


async def press(client, reply, text=STEPS["next"][0], **more) -> httpx.Response:
    return await client.post(
        "/conversation/messages", json={"next": {"message": reply, "text": text}, **more}, headers=OWNER
    )


async def test_the_steps_of_a_reply_reach_only_a_client_that_asks(env, client):
    reply = await offered(env)
    old = (await client.get("/conversation/messages", headers=OWNER)).json()["messages"]
    new = (await client.get("/conversation/messages?next=1", headers=OWNER)).json()["messages"]
    assert [m["parts"] for m in old] == [m["parts"] for m in new] and all("next" not in m for m in old)
    assert (new[-1]["id"], new[-1]["parts"], new[-1]["next"]) == (reply, STEPS["parts"], STEPS["next"])
    assert new[0]["next"] == []


async def test_a_reply_that_fails_or_asks_offers_no_step(env):
    await offered(env, end="error")
    assert (await env.chat.page(next_steps=True))["messages"][-1]["next"] == []
    turn = (await telegram(env)).turn
    await env.chat._take(turn, ev("text_delta", "Which one?"))
    turn.card_shown, turn.next = True, ["Do it"]
    await env.chat.finish(turn, "done")
    assert (await env.chat.page(next_steps=True))["messages"][-1]["next"] == []


async def test_a_press_is_the_owners_message_and_runs_as_a_pressed_step(env, client):
    reply = await offered(env)
    answer = await press(client, reply)
    assert answer.status_code == 202
    await settled(env)
    asked, answered = (await rows(env))[-2:]
    assert answered.id == answer.json()["id"] and asked.client_key == f"next:{reply}"
    session, words, given = env.runner.calls[-1]
    assert (session, words) == (answered.session_id, STEPS["next"][0]) and given["suggested_step"] is True
    assert "suggested_step" not in env.runner.calls[0][2]
    message = (await env.chat.page(next_steps=True))["messages"][-2]
    assert message["parts"] == [{"type": "text", "text": STEPS["next"][0]}]


async def test_one_press_for_each_reply(env, client):
    reply = await offered(env)
    answers = await asyncio.gather(*(press(client, reply, words) for words in STEPS["next"] * 2))
    await settled(env)
    assert sorted(a.status_code for a in answers) == [202, 202, 409, 409]
    assert len({a.json()["id"] for a in answers if a.status_code == 202}) == 1
    assert {code(a) for a in answers if a.status_code == 409} == {"STEP_TAKEN"}
    assert len(await rows(env)) == 4 and len(env.runner.calls) == 2


@pytest.mark.parametrize("what", ["other words", "a newer message", "a new chat", "an old session", "another reply"])
async def test_a_step_that_is_not_offered_now_does_nothing(env, client, what):
    reply, words = await offered(env), STEPS["next"][0]
    if what == "other words":
        words = "Send it to everyone"
    elif what == "a newer message":
        await env.chat.send("hi", None)
        await settled(env)
    elif what == "a new chat":
        await client.post("/conversation/new", json={}, headers=OWNER)
    elif what == "an old session":
        await age_all(env, IDLE + 5)
    else:
        reply -= 1
    before = len(env.runner.calls), len(await rows(env))
    answer = await press(client, reply, words)
    assert (answer.status_code, code(answer)) == (409, "STEP_GONE")
    assert (len(env.runner.calls), len(await rows(env))) == before


@pytest.mark.parametrize(
    "body",
    [
        {"next": 5},
        {"next": {"message": "5", "text": "x"}},
        {"next": {"message": 5}},
        {"next": {"message": 5, "text": ""}},
        {"next": {"message": 5, "text": "x" * 61}},
        {"next": {"message": 5, "text": "x"}, "text": "y"},
        {"next": {"message": 5, "text": "x"}, "client_id": "c"},
        {"text": "x", "client_id": "next:5"},
    ],
)
async def test_a_wrong_press_is_a_400(env, client, body):
    response = await client.post("/conversation/messages", json=body, headers=OWNER)
    assert (response.status_code, code(response)) == (400, "BAD_REQUEST")
    assert await rows(env) == []


@pytest.mark.parametrize("place", ["other", "new", "idle"])
@pytest.mark.parametrize("bot", [False, True])
async def test_background_question_does_not_change_the_next_chat(env, place, bot):
    await env.chat.send("one", None)
    await settled(env)
    [old] = await sessions(env)
    if place == "idle":
        await age_all(env, IDLE - 30)
    else:
        await env.chat.start_new("companion")
        await asyncio.gather(*env.chat._closing)
    if place == "other":
        await env.chat.send("two", None)
        await settled(env)
    before = await env.chat.page()
    await env.chat.background(env.agent, "goal:question", [{"type": "text", "text": "Choose a date."}], old)
    after = await env.chat.page()
    assert after["start"] == before["start"]
    assert "Choose a date." in str(after["messages"])
    if bot:
        await run_telegram(env, await telegram(env))
    else:
        await env.chat.send("three", None)
        await settled(env)
    assert len(await sessions(env)) == 2
    assert [r for r in await rows(env) if r.role == "user"][-1].session_id != old


async def test_between_list_uses_existing_phone_chat_without_a_model(env):
    async def phone(text):
        assert text == "/between"
        return "Between the Nouses"

    env.chat.peers = SimpleNamespace(phone=phone)
    reply = await env.chat.send("/between", None, origin="phone", device_id=uuid4())
    await settled(env)
    assert not env.runner.calls
    assert (await row(env, reply)).parts == [{"type": "text", "text": "Between the Nouses"}]
