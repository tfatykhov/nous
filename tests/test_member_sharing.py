"""The owner chooses each exact item. No automation or standing permission can do this."""

import json
import secrets
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from goal_routes_support import OWNER, PROXY, make_env
from sqlalchemy import select
from test_a2ui_actions import JSON, _body
from test_goal_chat_drafts import chat

from nous import sharing, telegram_intake
from nous.a2ui.actions import ActionRouter
from nous.a2ui.service import ReservedDedupKeyError, SurfaceService
from nous.api import share_drafts
from nous.api.autonomy_routes import build_autonomy_routes
from nous.api.owner_chat import OwnerChat, Turn
from nous.api.owner_guard import OwnerGuard
from nous.api.runner import AgentRunner
from nous.storage.models import A2uiSurface, Fact
from nous.telegram_bot import NousTelegramBot

pytestmark = pytest.mark.postgres_only
WORDS = 'The blue "lantern"  opens at noon.'


@pytest.fixture
async def owner(db, tmp_path, monkeypatch):
    monkeypatch.setattr(sharing, "DIRECTORY", tmp_path)
    monkeypatch.setattr(sharing, "command_user", lambda: object())
    monkeypatch.setattr(sharing, "root_owned", lambda info: True)
    w = make_env(
        db,
        enabled=False,
        companion_chat_enabled=True,
        telegram_chat_id=str(secrets.randbelow(10**7) + 1),
        telegram_bot_token=secrets.token_hex(24),
    )
    w.settings._auto_approval_mode = "on"
    guard = OwnerGuard(w.settings)
    w.app.routes.extend(
        build_autonomy_routes(database=db, settings=w.settings, store=None, dispatcher=None, guard=guard)
    )
    w.service = SurfaceService(db, w.settings)
    w.owner = OwnerChat(database=db, settings=w.settings, runner=Mock(), guard=guard, surfaces=w.service)
    w.name = secrets.token_hex(5)
    await sharing.start(db, w.settings)
    assert tmp_path.stat().st_mode & 0o777 == 0o700
    response = await w.call("POST", "/autonomy/sharing", json={"name": w.name})
    assert response.json() == {"name": w.name, "items": []}
    return w


async def command(db, w, origin="companion"):
    turn, _ = await chat(db, w, origin=origin, note="Share this item")
    return w.owner._tools(turn)["member_sharing"][1]


async def cards(db, w, **kwargs):
    run = await command(db, w)
    answer, failed = await run(**kwargs)
    assert not failed, answer
    async with db.session() as s:
        return list(
            await s.scalars(
                select(A2uiSurface).where(
                    A2uiSurface.agent_id == w.settings.agent_id, A2uiSurface.dedup_key.startswith("member-share:")
                )
            )
        )


async def tap(db, w, row, option, owner=True):
    return await ActionRouter(db, w.settings, w.service).handle(
        _body(
            "approval.choose",
            row.surface_id,
            nonce=row.nonce,
            context={"optionId": option},
            source_component_id="opt_0" if option == "yes" else "opt_1",
        ),
        content_type=JSON,
        owner_verified=owner,
    )


def prompt(settings, split=True):
    runner = object.__new__(AgentRunner)
    runner._settings = settings
    runner._get_frame_instructions = lambda _: ""
    turn = SimpleNamespace(system_prompt="Base", diagnostic_nudges=None, sections_by_tier={"static": "Base"})
    settings.cache_split_system_prompt = split
    result = AgentRunner._build_system_prompt(runner, turn)
    return result.get("dynamic", "") if split else result


async def test_only_owner_tap_then_take_back_next_prompt(db, owner):
    w = owner
    [row] = await cards(db, w, action="propose", text=WORDS)
    assert row.data_model["summary"] == WORDS and row.allowed_actions == ["approval.choose"]
    assert w.name in row.title
    assert (await tap(db, w, row, "yes", owner=False))[0] == 403
    assert sharing._read() == []
    assert (await tap(db, w, row, "yes"))[0] == 200
    assert sharing._read() == [WORDS]
    assert (await tap(db, w, row, "yes"))[0] != 200
    member = SimpleNamespace(member_mode=True)
    for split in (True, False):
        assert WORDS in prompt(member, split)
        assert WORDS not in prompt(w.settings, split)
    state = (await w.call("GET", "/autonomy/settings")).json()["sharing"]
    [item] = state["items"]
    assert item["date"] and item["text"] == WORDS
    run = await command(db, w)
    assert json.loads((await run(action="list"))[0]) == state
    assert (await w.call("POST", "/autonomy/sharing", json={"name": "other"})).status_code == 400
    assert not (await run(action="withdraw", item_id=item["id"]))[1]
    assert "Shared by the owner" not in prompt(member)


async def test_waiting_changed_refused_and_renamed(db, owner):
    w = owner
    [first] = await cards(db, w, action="propose", text=WORDS)
    with pytest.raises(ReservedDedupKeyError):
        await w.service.push_built(None, dedup_key=first.dedup_key)
    rows = await cards(db, w, action="propose", text="Updated")
    second = next(r for r in rows if r.surface_id != first.surface_id)
    await tap(db, w, first, "yes")
    assert sharing._read() == []
    assert (await tap(db, w, second, "no"))[0] == 200
    await tap(db, w, second, "yes")
    assert sharing._read() == []
    rows = await cards(db, w, action="propose", text="Another")
    last = next(r for r in rows if r.data_model["summary"] == "Another")
    await sharing.change(db, w.settings, name=secrets.token_hex(6))
    await tap(db, w, last, "yes")
    assert sharing._read() == []


async def test_no_background_or_automatic_sharing(db, owner):
    w = owner
    for origin in ("background", "goal", "scheduled", "team", "mail", "guest"):
        assert "member_sharing" not in w.owner._tools(Turn(1, origin, "other"))
    assert "member_sharing" not in w.owner._tools(Turn(1, "companion", "other", suggested=True))
    fake = w.owner._tools(Turn(1, "companion", "other"))["member_sharing"][1]
    assert (await fake(action="propose", text=WORDS))[1]
    run = await command(db, w)
    assert (await run(action="approve", text=WORDS))[1]
    assert (await run(action="propose", text=WORDS, approve=True))[1]
    assert (await w.call("POST", "/autonomy/sharing", json={"text": WORDS})).status_code == 400
    assert (await w.call("POST", "/autonomy/sharing", headers={}, json={"name": "other"})).status_code == 403
    assert sharing._read() == []


async def test_telegram_owner_only_when_goals_off(db, owner, monkeypatch):
    w = owner
    run = await command(db, w, "telegram")
    send = AsyncMock(return_value=Mock(json=lambda: {"ok": True}))
    with monkeypatch.context() as patch:
        patch.setattr(share_drafts.httpx.AsyncClient, "post", send)
        assert not (await run(action="propose", text=WORDS))[1]
    sent = send.await_args.kwargs["json"]
    assert sent["text"].endswith("\n" + WORDS)
    yes, no = sent["reply_markup"]["inline_keyboard"][0]
    assert no["text"] == "No" and yes["text"] == "Yes"
    sender = int(w.settings.telegram_chat_id)
    token = w.settings.telegram_bot_token
    body = dict(chat_id=sender, sender_id=sender, message_id=1, text=yes["callback_data"])
    assert len(body["text"]) <= 64
    proof = {"X-Nous-Telegram-Proof": telegram_intake.signature(token, **body, tap=True)}
    path = "/goals/telegram-choice"
    assert (await w.call("POST", path, json=body)).status_code == 403
    assert (await w.call("POST", path, json=body, headers=PROXY | proof)).status_code == 403
    assert sharing._read() == []
    bot = NousTelegramBot(
        token, owner_chat_id=sender, owner_route_secret=secrets.token_hex(16), allowed_users={sender, sender + 1}
    )
    bot._answer_callback = AsyncMock()
    bot._send_owner = AsyncMock()
    bot._owner_post = AsyncMock(return_value=(200, {"message": "Shared."}))
    query = dict(id="1", data=body["text"], message={"chat": {"id": sender}, "message_id": 1})
    await bot._handle_callback({**query, "from": {"id": sender + 1}})
    bot._owner_post.assert_not_called()
    await bot._handle_callback({**query, "from": {"id": sender}})
    assert bot._owner_post.call_args.args[2]["X-Nous-Telegram-Proof"] == proof["X-Nous-Telegram-Proof"]
    assert (await w.call("POST", path, json=body, headers=OWNER | proof)).status_code == 200
    assert (await w.call("POST", path, json=body, headers=OWNER | proof)).status_code == 409
    assert sharing._read() == [WORDS]


async def test_first_list_filtered_both_ways_and_chosen_separately(db, owner, monkeypatch):
    w = owner
    async with db.session() as s, s.begin():
        for word in ("gardening", "work", "health", "finance", "security", "account"):
            s.add(Fact(agent_id=w.settings.agent_id, subject=w.name, content="Likes " + word))
        s.add(Fact(agent_id=w.settings.agent_id, subject="other", content="Not relevant"))
        s.add(Fact(agent_id=w.settings.agent_id, subject=w.name + "suffix", content="Unrelated person"))
        s.add(Fact(agent_id=w.settings.agent_id, subject=w.name, content="Hidden", tags=["private"]))
    model = AsyncMock(
        return_value={
            "items": [
                dict(source=0, text="Likes flowers.", safe=True),
                dict(source=0, text="Likes seeds.", safe=True),
                dict(source=0, text="At work", safe=True),
                dict(source=0, text="In doubt", safe=False),
                dict(source=20, text="Unknown", safe=True),
            ]
        }
    )
    monkeypatch.setattr(share_drafts.handlers, "call_background_llm_structured", model)
    rows = await cards(db, w, action="first_list")
    assert json.loads(model.await_args.kwargs["user_message"])["facts"] == [
        {"subject": w.name, "text": "Likes gardening"}
    ]
    assert {r.data_model["summary"] for r in rows} == {"Likes flowers.", "Likes seeds."}
    assert sharing._read() == []
    await tap(db, w, rows[0], "no")
    await tap(db, w, rows[1], "yes")
    assert sharing._read() == [rows[1].data_model["summary"]]


async def test_failure_visible_and_startup_repairs(db, owner, monkeypatch):
    w = owner
    [row] = await cards(db, w, action="propose", text=WORDS)
    await tap(db, w, row, "yes")
    [item] = (await sharing.overview(db, w.settings))["items"]
    with monkeypatch.context() as patch:
        patch.setattr(sharing.os, "replace", Mock(side_effect=OSError))
        result = await w.call("POST", "/autonomy/sharing", json={"withdraw": item["id"]})
        assert result.json()["error"] == sharing.WARNING
        assert sharing._read() == [WORDS]
        assert (await sharing.overview(db, w.settings))["warning"] == sharing.WARNING
    await sharing.start(db, w.settings)
    assert sharing._read() == []
    assert not (await sharing.overview(db, w.settings)).get("warning")


async def test_missing_volume_or_root_commands_disable_the_feature(db, owner, monkeypatch, tmp_path):
    w = owner
    turn = Turn(1, "companion", "room")
    tools = set(w.owner._tools(turn)) - {"member_sharing"}
    monkeypatch.setattr(sharing, "command_user", lambda: None)
    assert set(w.owner._tools(turn)) == tools
    monkeypatch.setattr(sharing, "DIRECTORY", tmp_path / "missing")
    await sharing.start(db, w.settings)
    assert "sharing" not in (await w.call("GET", "/autonomy/settings")).json()
    assert set(w.owner._tools(turn)) == tools and prompt(w.settings, False) == "Base"


def test_file_limits_and_malformed(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(sharing, "DIRECTORY", tmp_path)
    assert sharing.member_section() == ""
    full = ["🌱" * 500] * 50
    sharing._write(full)
    assert sharing._read() == full
    for invalid in (["a"] * 51, ["a" * 501], ["ok", {}], ["\u202e"], None, {}):
        with pytest.raises(ValueError):
            sharing._write(invalid)
        (tmp_path / "items.json").write_text(json.dumps(invalid))
        caplog.clear()
        assert sharing.member_section() == ""
        assert len(caplog.records) == 1
