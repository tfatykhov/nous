"""Read-only conversation history on the same PostgreSQL fixtures as the live chat."""

import asyncio
from datetime import datetime, timedelta

import pytest
import test_owner_chat as owner
from test_owner_chat import IDLE, OWNER, age_all, blocked_on, put, rows, settled, until

from nous.storage.models import ChatMessage, Episode

client, env, gate = owner.client, owner.env, owner.gate


async def get(client, path="messages", **params):
    response = await client.get("/conversation/" + path, params=params, headers=OWNER)
    assert response.status_code == 200
    return response.json()


async def test_start_tracks_turns_even_on_an_old_page_and_ignores_results(env, client):
    assert (await get(client))["start"] == 0
    await env.chat.send("first", None)
    await settled(env)
    first = (await rows(env))[0].id
    await put(env, role="result", session=None)
    await env.chat.send("next", None)
    await settled(env)
    await age_all(env, IDLE + 1)
    assert (await get(client, updates=1, limit=1))["start"] == first
    assert (await get(client, "earlier", tz="UTC"))["conversations"] == []
    await env.chat.send("after the break", None)
    await settled(env)
    newest = (await rows(env))[-2].id
    assert (await get(client, before=newest))["start"] == newest
    assert (await get(client, after=first))["start"] == newest
    assert [m["role"] for m in (await get(client, updates=1))["messages"]] == [
        "user",
        "assistant",
        "result",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    [old] = (await get(client, "earlier", tz="UTC"))["conversations"]
    assert (old["first"], old["messages"]) == (first, 4)


async def test_new_twice_and_a_running_reply_is_read_without_waiting(env, client, gate):
    env.runner.script = blocked_on(gate)
    await env.chat.send("still running", None)
    await until(lambda: env.runner.ran)
    session = (await rows(env))[0].session_id
    await env.chat.start_new("companion", "one")
    page = await get(client)
    assert page["start"] == page["messages"][-1]["id"]
    await env.chat.start_new("companion", "two")
    await put(env, role="result", session=None)
    after = await get(client, updates=1)
    assert after["start"] == page["start"]
    assert [m["role"] for m in after["messages"]] == ["user", "assistant", "new", "result"]
    old = await asyncio.wait_for(get(client, session=session, after=0, seen=after["rev"]), 2)
    assert old["messages"][-1]["status"] == "running"
    assert old["rev"] == after["rev"]
    assert (await get(client, "earlier", tz="UTC"))["conversations"][0]["session"] == session
    gate.set()
    await settled(env)
    assert (await get(client, session=session))["messages"][-1]["status"] == "done"
    assert (await get(client))["start"] == page["start"]


async def test_titles_paging_and_sessions_do_not_mix_agents(env, client):
    first = await put(env, session="a")
    table = "Box | Size\n---|---\nBlue | 3"
    reply = await put(env, session="a", role="assistant", parts=[{"type": "text", "text": table}])
    await put(env, session="b", parts=[{"type": "text", "text": " A  long\n" + "word " * 30}])
    await put(env, session="c", parts=[{"type": "image"}])
    await put(env, session="now")
    await put(env, session="a", agent="other")
    async with env.db.session() as s:
        for agent, session, title in [(env.agent, "a", "Blue boxes"), ("other", "b", "Wrong")]:
            s.add(Episode(agent_id=agent, session_id=session, title=title, summary="Nothing else"))
        await s.commit()
    page = await get(client, "earlier", tz="UTC", limit=2)
    assert page["more"]
    c, b = page["conversations"]
    assert c["title"] == "Conversation"
    assert b["title"].startswith("A long word") and len(b["title"]) <= 80
    tail = await get(client, "earlier", tz="UTC", before=b["first"])
    assert not tail["more"]
    [a] = tail["conversations"]
    assert (a["title"], a["first"], a["messages"]) == ("Blue boxes", first, 2)
    old = await get(client, session="a", tables=1, limit=1)
    assert old["more"] and old["messages"][0]["parts"][0]["text"] == table
    assert [m["id"] for m in (await get(client, session="a", before=reply))["messages"]] == [first]
    assert (await get(client, session="unknown"))["messages"] == []
    assert env.runner.calls == []


@pytest.mark.parametrize(
    ("day", "start", "end"),
    [
        ("2026-03-08", "2026-03-08T05:00", "2026-03-09T04:00"),
        ("2026-11-01", "2026-11-01T04:00", "2026-11-02T05:00"),
    ],
)
async def test_local_days_use_the_first_message_across_midnight_and_clock_changes(env, client, day, start, end):
    lo, hi = [datetime.fromisoformat(stamp + "+00:00") for stamp in (start, end)]
    async with env.db.session() as s:
        for session, at, origin in [
            ("before", lo - timedelta(seconds=1), "companion"),
            ("first", lo, "telegram"),
            ("last", hi - timedelta(seconds=1), "companion"),
            ("last", hi, "telegram"),
            ("after", hi, "companion"),
            ("current", hi, "companion"),
        ]:
            s.add(ChatMessage(agent_id=env.agent, role="user", session_id=session, created_at=at, origin=origin))
        await s.commit()
    tz = "America/New_York"
    page = await get(client, "earlier", tz=tz, **{"from": day, "to": day})
    assert [(r["session"], r["messages"], r["telegram"]) for r in page["conversations"]] == [
        ("last", 2, False),
        ("first", 1, True),
    ]
    days = (await get(client, "days", tz=tz, month=day[:7]))["days"]
    assert days[day] == 2 and days[hi.date().isoformat()] == 1
    assert (await get(client, "days", tz="UTC", month=day[:7]))["days"][hi.date().isoformat()] == 2


@pytest.mark.parametrize(
    "path",
    [
        "earlier",
        "earlier?tz=No/Such",
        "earlier?tz=UTC&from=2026-02-29",
        "earlier?tz=UTC&to=20260228",
        "earlier?tz=UTC&from=2026-05-02&to=2026-05-01",
        "earlier?tz=UTC&before=no",
        "earlier?tz=UTC&limit=no",
        "days?month=2026-01&tz=Bad",
        "days?tz=UTC&month=2026-13",
        "days?tz=UTC&month=2026-1",
        "days?tz=UTC",
    ],
)
async def test_invalid_calendar_requests(client, path):
    response = await client.get("/conversation/" + path, headers=OWNER)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "BAD_REQUEST"


@pytest.mark.parametrize("path", ["earlier?tz=UTC", "days?tz=UTC&month=2026-01", "messages?session=unknown"])
async def test_same_guard_switch_and_read_errors(env, client, path):
    url = "/conversation/" + path
    assert (await client.get(url)).status_code == 403
    env.settings.companion_chat_enabled = False
    assert (await client.get(url, headers=OWNER)).status_code == 404
    env.settings.companion_chat_enabled = True
    env.db.broken = True
    assert (await client.get(url, headers=OWNER)).json()["error"]["code"] == "NOT_READ"


async def test_limit_and_cursor_use_the_first_id_even_when_there_are_many_messages(env, client):
    async with env.db.session() as s:
        for n in range(106):
            for role in ("user", "assistant"):
                s.add(ChatMessage(agent_id=env.agent, role=role, origin="companion", session_id=f"turn-{n}"))
        await s.commit()
    page = await get(client, "earlier", tz="UTC")
    assert page["more"] and len(page["conversations"]) == 30
    hundred = await get(client, "earlier", tz="UTC", limit=125)
    assert hundred["more"] and len(hundred["conversations"]) == 100
    tail = await get(client, "earlier", tz="UTC", before=hundred["conversations"][-1]["first"])
    assert not tail["more"]
    assert [row["session"] for row in tail["conversations"]] == [f"turn-{n}" for n in range(4, -1, -1)]
