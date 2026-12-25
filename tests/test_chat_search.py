"""The shared client examples must agree with both search and the real session reader."""

import asyncio
import json
import threading
from datetime import datetime
from pathlib import Path

import pytest
import test_owner_chat as owner
from test_chat_history import get
from test_owner_chat import OWNER, code, put

from nous.api import chat_search
from nous.storage.models import ChatMessage

client, env = owner.client, owner.env
PATH = "/conversation/search"
CASES = json.loads((Path(__file__).parent / "fixtures/chat/search.json").read_text())


async def search(client, q, **params):
    response = await client.post(PATH, headers=OWNER, json={"q": q, **params})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
async def test_shared_contract(env, client, monkeypatch, case):
    monkeypatch.setattr(chat_search, "MAX_ROWS", 3)
    monkeypatch.setattr(chat_search, "BATCH", 2)
    ids = {}
    async with env.db.session() as s:
        for message in case["messages"]:
            row = ChatMessage(
                agent_id=env.agent,
                session_id=message["session"],
                role=message["role"],
                status=message["status"],
                created_at=datetime.fromisoformat(message["at"]),
                origin="companion",
                parts=message["parts"],
            )
            s.add(row)
            await s.flush()
            ids[row.id] = message["id"]
        await s.commit()

    page = await search(client, **case["request"])
    if page["before"]:
        rest = await search(client, **case["request"], before=page["before"])
        assert [ids[hit["id"]] for hit in rest["hits"]] == [40]
        assert rest["before"] is None
        page["before"] = ids[page["before"]]
    for hit in page["hits"]:
        snapshot = await get(
            client, session=hit["session"], tables=1, files=1, charts=1, views=1, updates=1, cards=1, media=1, next=1
        )
        [message] = [m for m in snapshot["messages"] if m["id"] == hit["id"]]
        assert hit["role"] == message["role"]
        assert hit["current"] == (hit["id"] >= snapshot["start"])
        excerpt = hit["left"] + hit["match"] + hit["right"]
        assert (hit["field"], excerpt) in list(chat_search.visible(message["role"], message["parts"]))
        hit["id"] = ids[hit["id"]]
    assert page == case["response"]


async def test_only_visible_fields_of_settled_messages_for_this_agent(env, client):
    hidden = [{"type": "text", "text": "private"}]
    await put(env, agent="other", parts=hidden)
    await put(env, session=None, parts=hidden)
    await put(env, role="result", parts=hidden)
    await put(env, role="new", parts=hidden)
    await put(
        env,
        parts=[
            {"type": "text", "text": "Hello", "suggested": "private"},
            {"type": "video", "name": "private"},
            {"type": "web_media", "title": "private"},
        ],
    )
    await put(
        env,
        role="assistant",
        parts=[
            {"type": kind, "title": "private", "text": "private", "name": "private"}
            for kind in ("surface", "card", "chart", "about", "unknown")
        ],
    )
    await put(
        env,
        role="assistant",
        status="failed",
        parts=[
            {"type": "web_media", "title": "Plan", "url": "private"},
            {"type": "video", "name": "plan.mp4", "caption": "Slides", "id": "private"},
        ],
    )
    await put(
        env,
        role="assistant",
        status="interrupted",
        parts=[
            {"type": "file", "name": "plan.pdf", "caption": "Blue cover"},
        ],
    )
    assert not (await search(client, "private"))["hits"]
    assert not (await search(client, "pdf Blue"))["hits"]
    assert [h["field"] for h in (await search(client, "plan"))["hits"]] == ["name", "title"]
    assert (await search(client, "slides"))["hits"][0]["field"] == "caption"
    assert env.runner.calls == []


def test_assistant_marks_and_literal_code():
    text = """> ### ![Blue](https://hidden.example/path_(a)) ~~sky~~
* **One** __two__ `three` a_b *four*
2. https://example.org/a__b
Day | Place
--- | :---:
Sun | A\\|B
```secret
# raw **stars**
```"""
    assert list(chat_search.visible("assistant", [{"type": "text", "text": text}])) == [
        ("text", "Blue sky One two three a_b *four* https://example.org/a__b Day Place Sun A|B # raw **stars**")
    ]


async def test_normalization_expansion_offsets_clipping_and_literal_punctuation(env, client):
    await put(env, parts=[{"type": "text", "text": ("ß" * 80) + "Cafe\u0301\n  100%_.*" + ("ø" * 80)}])
    [hit] = (await search(client, "  CAFÉ\t100%_.* "))["hits"]
    assert hit["match"] == "Café 100%_.*"
    assert hit["left"] == "…" + "ß" * 60 and hit["right"] == "ø" * 60 + "…"
    assert not (await search(client, "Cafe"))["hits"]


async def test_budget_cursor_is_last_examined_even_between_hits(env, client, monkeypatch):
    first, second, third = [await put(env) for _ in range(3)]
    assert (await search(client, "m", limit=1))["before"] == third
    monkeypatch.setattr(chat_search, "MAX_BYTES", 1)
    assert (await search(client, "missing", before=third))["before"] == second
    assert (await search(client, "m", before=second))["hits"][0]["id"] == first
    assert await search(client, "m", before=first) == {"before": None, "scanned_to": None, "hits": []}


async def test_rejections_and_failures_never_echo_terms(env, client, caplog):
    for data in [
        [],
        {},
        {"q": 1},
        {"q": "  "},
        {"q": "a" * 121},
        {"q": "x", "agent": "other"},
        *({"q": "x", "before": b} for b in (True, 0, None, 2**63)),
        *({"q": "x", "limit": n} for n in (False, 0, 21, "20")),
    ]:
        response = await client.post(PATH, headers=OWNER, json=data)
        assert (response.status_code, code(response)) == (400, "BAD_REQUEST")
    for body, status in [(b"{", 400), (b"a" * 4097, 413)]:
        response = await client.post(PATH, headers=OWNER, content=body)
        assert response.status_code == status
    assert env.db.opened == 0
    assert (await client.post(PATH, json={"q": "test"})).status_code == 403
    await search(client, "unprinted")
    env.db.broken = True
    response = await client.post(PATH, headers=OWNER, json={"q": "unprinted"})
    assert (response.status_code, code(response)) == (503, "NOT_READ")
    assert "unprinted" not in response.text + caplog.text


async def test_search_waits_for_other_search_without_blocking_chat(env, client, monkeypatch):
    await put(env)
    entered, release = threading.Event(), threading.Event()
    scan = chat_search._scan

    def pause(*args):
        entered.set()
        assert release.wait(4)
        return scan(*args)

    monkeypatch.setattr(chat_search, "_scan", pause)
    first = asyncio.create_task(search(client, "m"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        opened = env.db.opened
        second = asyncio.create_task(search(client, "m"))
        await asyncio.sleep(0)
        assert env.db.opened == opened
        assert (await get(client))["messages"]
    finally:
        release.set()
    assert await first == await second
