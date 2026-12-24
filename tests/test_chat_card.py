"""Questions in the reply use the same authenticated message route as typed words."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from f099_support import (  # noqa: F401
    ask_with_proposals,
    claimed,
    commit_ask,
    env_factory,
    proposal_row,
    register_send_email,
    runner_env,
)
from sqlalchemy import select, update
from test_dag_approval_tools import APPROVAL, EDGES, SEND, _settings, _tools
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, World, ev

from nous.api import chat_card, owner_chat
from nous.brain import continuation
from nous.dag.store import DAGStore
from nous.storage.models import ChatMessage, ResultInbox

CASES = json.loads((Path(__file__).parent / "fixtures/chat/cards.json").read_text())
ASK = CASES[0]["input"]
PATH = "/conversation/messages"


def test_phone_text_in_a_card_and_its_answer():
    words = "Meet\u00a0at 10\u202fAM 👩\u200d💻"
    data = {
        "title": words,
        "text": f"Plan\n{words}",
        "buttons": ["Send"],
        "fields": [{"kind": "text", "label": "When"}],
    }
    card = chat_card.normalize(data)
    assert card["text"] == data["text"] and card["title"] == words

    def answer(value):
        return chat_card.answer(card, {"button": "b1", "values": {"f1": value}})

    assert answer(words)["text"].endswith(words)
    with pytest.raises(ValueError):
        answer("\u200d")
    for bad in "\n\r\t\x00\x85\u2028\u2029\u202e\u2066\u2069":
        with pytest.raises(ValueError):
            answer("a" + bad + "b")
        if bad != "\n":
            with pytest.raises(ValueError):
                chat_card.normalize(data | {"text": "a" + bad + "b"})


@pytest.mark.parametrize("case", CASES)
def test_shared_example(case):
    shown = case["part"]
    clean = chat_card.normalize(dict(case["input"], reason="private", id="fake", state="answered"))
    assert clean == {k: v for k, v in shown.items() if k not in ("id", "type", "open_until", "state")}
    assert chat_card.lines(clean) == case["fallback"]
    assert chat_card.answer(clean, case["request"]["card"])["text"] == case["words"]


@pytest.mark.parametrize(
    "bad",
    [
        {"title": ""},
        {"title": "x" * 81},
        {"text": "x" * 501},
        {"buttons": []},
        {"buttons": ["a"] * 5},
        {"buttons": ["a", "a"]},
        {"buttons": ["a" * 41]},
        {"fields": [{}] * 5},
        {"fields": [{"label": "a", "kind": "choice", "options": ["a"]}]},
        {"fields": [{"label": "a", "kind": "ticks", "options": ["a"], "start": [True]}]},
        {"fields": [{"label": "a", "kind": "html"}]},
        {"fields": [{"label": "a", "kind": "date", "start": "20350202"}]},
    ],
)
def test_bad_tool_arguments(bad):
    with pytest.raises(ValueError):
        chat_card.normalize(ASK | bad)


async def post(w, data):
    return await _send(w.app, "POST", PATH, headers=HEADERS, json=data)


async def show(w, data=ASK, *, running=False, expired=False):
    chat = w.app.state.owner_chat
    turn = await chat._begin("companion", "Help")
    part = chat_card.part(data)
    if expired:
        part["open_until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    turn.parts.append(part)
    if not running:
        await chat.finish(turn, "done")
    return {"message": turn.id, "id": part["id"], "button": "b1", "values": {}}


async def page(w, query=""):
    response = await _send(w.app, "GET", PATH + "?cards=1" + query, headers=HEADERS)
    assert response.status_code == 200
    return response.json()["messages"]


async def test_one_card_and_a_retry_after_bad_input(db):
    w = World(db)
    chat = w.app.state.owner_chat
    turn = owner_chat.Turn(1, "companion", "s")
    schema, ask = chat._tools(turn)["ask_with_card"]
    assert schema["name"] == "ask_with_card"
    assert (await ask(**dict(ASK, buttons=[])))[1]
    assert await ask(**ASK) == ("Shown. The owner's answer comes as their next message.", False)
    assert (await chat._tools(turn)["ask_with_card"][1](**ASK))[1]


async def test_real_app_and_telegram_share_tools_but_only_the_app_saves_the_card(db):
    w = World(db)

    async def script(model, last):
        if len(model.calls) % 2:
            yield ev("tool_start", tool_name="ask_with_card", tool_id="t1", block_index=0)
            yield ev("tool_input_delta", json.dumps(dict(ASK, reason="pick")), block_index=0)
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "Next.")
            yield ev("done", stop_reason="end_turn")

    w.model.script = script
    await w.telegram("Choose", "s")
    await w.say("Choose")
    rows = await w.settled()
    tg, result, app, done = w.model.payloads
    assert tg["tools"] == app["tools"]
    assert any(t["name"] == "ask_with_card" and not t.get("defer_loading") for t in app["tools"])
    assert "1. Tuesday" in str(result["messages"][-1]) and "Shown." in str(done["messages"][-1])
    assert rows[1]["parts"] == [{"type": "text", "text": "Next."}]
    assert rows[3]["parts"][0] == {"type": "text", "text": CASES[0]["fallback"]}
    card = (await page(w))[-1]["parts"][0]
    assert card["state"] == "open" and "reason" not in card
    assert (
        timedelta(hours=23, minutes=59)
        < datetime.fromisoformat(card["open_until"]) - datetime.now(UTC)
        <= timedelta(days=1)
    )


async def test_two_devices_and_incremental_reads_during_a_running_reply(db):
    w = World(db)
    req = await show(w, running=True)
    chat = w.app.state.owner_chat
    turn = chat._turns[req["message"]]
    one, two = await asyncio.gather(*(post(w, {"card": req}) for _ in range(2)))
    assert one.status_code == two.status_code == 202 and one.json() == two.json()
    other = await post(w, {"card": dict(req, button="b2")})
    assert other.status_code == 409 and other.json()["error"]["code"] == "CARD_ANSWERED"
    await chat.finish(turn, "done")
    await w.settled()
    assert len(w.model.calls) == 1
    assert "answer" not in turn.parts[0] and "state" not in turn.parts[0]
    assert (await page(w))[1]["parts"][0] == {**turn.parts[0], "state": "answered", "answer": "Tuesday"}
    user = (await page(w, "&after=" + str(turn.id)))[0]
    assert user["client_id"] == "card:" + req["id"] and user["parts"] == [
        {"type": "text", "text": CASES[0]["words"], "answer": "Tuesday"}
    ]
    assert (await w.rows())[1].parts == turn.parts


@pytest.mark.postgres_only
async def test_two_processes_answer_differently_at_the_same_time(db):
    left, right = World(db), World(db)
    right.settings.agent_id = left.settings.agent_id
    req = await show(left)
    # Force both past the read so it is the unique index that settles the race.
    barrier = asyncio.Barrier(2)
    for world in (left, right):
        chat = world.app.state.owner_chat

        async def lookup(*args, get=chat._reply):
            found = await get(*args)
            if found is None:
                await barrier.wait()
            return found

        chat._reply = lookup
    async with asyncio.timeout(10):
        results = await asyncio.gather(post(left, {"card": req}), post(right, {"card": dict(req, button="b2")}))
    assert sorted(r.status_code for r in results) == [202, 409]
    assert next(r for r in results if r.status_code == 409).json()["error"]["code"] == "CARD_ANSWERED"
    await left.settled()
    await right.settled()
    assert len(await left.rows()) == 4


@pytest.mark.parametrize("reset", ["new", "idle"])
async def test_card_answer_joins_current_session_and_is_complete(db, reset):
    w = World(db)
    req = await show(w, CASES[1]["input"])
    values = CASES[1]["request"]["card"]["values"]
    if reset == "new":
        assert (await post(w, {"text": "/new"})).status_code == 202
    else:
        async with db.session() as s:
            await s.execute(
                update(ChatMessage)
                .where(ChatMessage.agent_id == w.settings.agent_id)
                .values(updated_at=datetime.now(UTC) - timedelta(minutes=31))
            )
            await s.commit()
    reply = await post(w, {"card": dict(req, values=values)})
    assert reply.status_code == 202
    await w.settled()
    rows = await w.rows()
    assert rows[-1].session_id == rows[-2].session_id != rows[0].session_id
    assert w.model.calls[0][-1][1] == CASES[1]["words"]
    assert (await post(w, {"card": dict(req, values=values | {"f4": [2, 0]})})).json() == reply.json()
    assert (await post(w, {"card": dict(req, values=values | {"f3": 1})})).status_code == 409


async def test_card_scope_expiry_values_and_reserved_keys(db):
    w = World(db)
    req = await show(w, CASES[1]["input"])
    foreign = World(db)
    assert (await post(foreign, {"card": req})).status_code == 404
    for other in [dict(req, id=str(uuid4())), dict(req, message=req["message"] - 1), dict(req, message=2**61)]:
        assert (await post(w, {"card": other})).status_code == 404
    for key in ["text", "files", "update", "client_id"]:
        assert (await post(w, {"card": req, key: None})).status_code == 400
    assert (await post(w, {"text": "yes", "client_id": "card:" + req["id"]})).status_code == 400
    values = CASES[1]["request"]["card"]["values"]
    for change in [
        {"f1": "a\n/new"},
        {"f1": "a" * 201},
        {"f2": "2035-02-29"},
        {"f3": "$25"},
        {"f3": True},
        {"f4": [1, 1]},
        {"f4": [8]},
        {"f5": "hi"},
    ]:
        assert (await post(w, {"card": dict(req, values=values | change)})).status_code == 400
    closed = await show(w, expired=True)
    assert (await page(w))[-1]["parts"][0]["state"] == "closed"
    refused = await post(w, {"card": closed})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "CARD_CLOSED"
    assert not w.model.calls


async def test_card_fields_are_words_not_bot_commands_or_html(db):
    w = World(db)
    req = await show(w, {"title": "/new", "buttons": ["/approve"], "fields": [{"kind": "text", "label": "/answer"}]})
    value = "<b>/goal</b>"
    result = await post(w, {"card": dict(req, values={"f1": value})})
    assert result.status_code == 202
    await w.settled()
    assert w.model.calls[0][-1][1] == 'Answer to "/new": /approve\n/answer: ' + value
    assert [r.role for r in await w.rows()] == ["user", "assistant", "user", "assistant"]


async def test_busy_or_write_failure_keeps_the_card_open(db):
    w = World(db)
    req = await show(w)
    with patch.object(owner_chat, "WAITING_MAX", 0):
        assert (await post(w, {"card": req})).status_code == 429
    with patch.object(w.app.state.owner_chat, "_current_session", side_effect=RuntimeError("db")):
        assert (await post(w, {"card": req})).status_code == 503
    assert (await page(w))[-1]["parts"][0]["state"] == "open"
    assert (await post(w, {"card": req})).status_code == 202
    await w.settled()


@pytest.mark.postgres_only
async def test_yes_is_not_an_approval_or_an_answer_to_an_intention(runner_env):  # noqa: F811
    env = await runner_env()
    w = World(env.db)
    w.settings.agent_id = env.agent
    sent = register_send_email(env)
    pending = await ask_with_proposals(env)
    _, got = await claimed(env)
    await commit_ask(env, got, "Where?")
    async with env.db.session() as s:
        qid = await s.scalar(
            select(ResultInbox.source_id).where(ResultInbox.agent_id == env.agent, ResultInbox.msg_type == "QUESTION")
        )
    assert qid
    req = await show(w, {"title": "Send?", "buttons": ["Yes, send it"]})
    assert (await post(w, {"card": req})).status_code == 202
    await w.settled()
    assert not sent and (await proposal_row(env, pending.ids[0])).state == "pending"
    async with env.db.session() as s:
        await continuation.record_answer(s, env.agent, qid, text="Home", actor="telegram:42", settings=env.settings)
        await s.rollback()
    settings = _settings(agent_id=env.agent, dag_approval_nodes_enabled=True)
    store = DAGStore(env.db, env.agent, settings)
    tools = _tools(store, settings)
    await tools._handlers["dag_create"](name="Send", nodes=[APPROVAL, SEND], edges=EDGES)
    dag = (await store.get_active_dags())[0]
    assert next(n for n in dag.nodes if n.name == "approve").status == "awaiting_input"
