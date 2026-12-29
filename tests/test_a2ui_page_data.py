"""Read-only companion pages, including the trial, the private draft and its lifetime."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from test_a2ui_actions import _body
from test_a2ui_pages import pg, world  # noqa: F401

from nous.a2ui.actions import ActionRouter
from nous.a2ui.page_data import declarations, validate_inputs
from nous.a2ui.pages import PageError
from nous.a2ui.sources import build_default_registry
from nous.heart.censors import CensorManager
from nous.storage.models import A2uiAction, A2uiOutbox, A2uiSurface, Censor

TASKS = {"source": "schedules", "key": "tasks"}
SCRIPT = {"source": "agent_script", "key": "scores", "describes": "scores", "params": {"code": "result = []"}}
MEMORY = {
    "id": "week",
    "source": "recent_episodes",
    "inputs": {"days": {"type": "number", "min": 1, "max": 7}},
    "example": {"days": 2},
}


@pytest.mark.parametrize(
    "source,name,rule,valid,invalid",
    [
        ("facts_search", "q", {"type": "text", "max_length": 3}, "abc", ["abcd", 4, None]),
        ("recent_episodes", "days", {"type": "number", "min": 0, "max": 3}, 0, [-1, 4, True, 1.5, "1"]),
        (
            "health_series",
            "start",
            {"type": "date", "min": "2024-02-28", "max": "2024-03-01"},
            "2024-02-29",
            ["2024-02-30", "2024-02-27", "2024-03-02", 1],
        ),
        ("agent_script", "range", {"type": "choice", "values": ["month", 1]}, "month", ["year", True, {}]),
    ],
)
def test_inputs(source, name, rule, valid, invalid):
    item = {"source": source, "inputs": {name: rule}}
    validate_inputs(item, {name: valid})
    for inputs in [None, {}, {name: valid, "extra": 1}, *({name: v} for v in invalid)]:
        with pytest.raises(PageError):
            validate_inputs(item, inputs)
    with pytest.raises(PageError):
        validate_inputs(dict(item, params={name: 1}), {name: valid})


def test_declarations():
    for sources, expected in [([], 0), ([TASKS], 30), ([SCRIPT], 300)]:
        assert declarations(sources, [], None)["interval"] == expected
        assert declarations(sources, [], 0)["interval"] == 0
    for sources, seconds in [([TASKS], 14), ([SCRIPT], 59), ([TASKS], 3601)]:
        with pytest.raises(PageError):
            declarations(sources, [], seconds)
    for label in ["", "x\ny", "x\u202ey", "x\x01", "x" * 81]:
        with pytest.raises(PageError):
            declarations([dict(SCRIPT, describes=label)], [], 60)
    for query in [
        dict(MEMORY, id="a\nb"),
        dict(MEMORY, id="a" * 41),
        dict(MEMORY, source="agent_script"),
        dict(MEMORY, inputs={"_x": {"type": "choice", "values": [1]}}, example={"_x": 1}),
        dict(MEMORY, inputs={"days": {"type": "choice", "values": [2] * 51}}),
        dict(MEMORY, inputs={"days": {"type": "text", "max_length": 2}}, example={"days": "a"}),
    ]:
        with pytest.raises(PageError):
            declarations([], [query], 0)


async def choose(router, prompt, option="open", **kwargs):
    body = _body("approval.choose", prompt.surface_id, nonce=prompt.nonce, context={"optionId": option})
    code, out = await router.handle(body, content_type="application/json", owner_verified=True, **kwargs)
    assert code == 200, out


async def call(router, page, name="app.refresh", args=None, caller="first"):
    request = dict(
        surfaceId=page.surface_id,
        functionCallId="test",
        callFunction=dict(call=name, args={"auto": True} if args is None else args),
    )
    body = {"callAgentFunction": request, "metadata": {"extensions": {"com_nous_nonce": page.nonce}}}
    code, result = await router.handle_call(body, content_type="application/json", caller=caller)
    return code, result["agentFunctionResponse"].get("value")


@pg
@pytest.mark.parametrize(
    "source", [SCRIPT, {"source": "health_series", "key": "v"}, {"source": "facts_search", "key": "v"}]
)
async def test_private_trial_and_reapproval(world, db, source):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    router = ActionRouter(db, w.st, w.service)
    resolve = AsyncMock(return_value={source["key"]: "private-result"})
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    await w.send(data_sources=[source])
    (prompt,) = await w.surfaces()
    assert "This page can read:" in prompt.data_model["summary"]
    snapshot, _ = await w.service.snapshot(prompt.surface_id)
    async with db.session() as s:
        envelope = await s.scalar(select(A2uiOutbox.envelope).where(A2uiOutbox.surface_id == prompt.surface_id))
    for message in [snapshot, envelope]:
        assert "createSurface" in message
        assert all(x not in str(message) for x in ["app_spec", "page_request", "private-result", "result = []"])
    await choose(router, prompt)
    resolve.assert_awaited_once()
    (original,) = await w.surfaces()
    assert original.data_model[source["key"]] == "private-result"
    same = await w.send(data_sources=[source])
    assert same["version"] == 2 and same["surface_id"] == original.surface_id
    modified = dict(source, params={"code": "result = [{}]"} if source == SCRIPT else {"limit": 2})
    for option in ("card", "open"):
        pending = await w.send(data_sources=[modified], file_path=None, restore_version=1)
        prompt = next(s for s in await w.surfaces() if s.kind == "approval_gate")
        assert [o["label"] for o in prompt.data_model["options"]] == ["Allow", "Keep the current page"]
        assert pending["version"] == 3
        reply = AsyncMock()
        await choose(router, prompt, option, page_reply=reply)
        reply.assert_not_called()
        (current,) = await w.surfaces()
        assert current.surface_id == original.surface_id
        assert current.components[0]["version"] == (2 if option == "card" else 3)
        async with db.session() as s:
            assert (await s.get(A2uiSurface, prompt.surface_id)).app_spec is None
    assert (await w.send(data_sources=[]))["version"] == 4
    assert (await w.send(data_sources=[modified]))["status"] == "awaiting_approval"


@pg
async def test_expiry_discards_trial_and_checks_precede_reads(world, db):  # noqa: F811
    w = world
    resolve = AsyncMock(return_value={"result": ["private"]})
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    w.rules.return_value = True
    with pytest.raises(PageError):
        await w.send(queries=[MEMORY], dry_run=True)
    resolve.assert_not_called()
    w.rules.return_value = False
    await w.send(queries=[MEMORY])
    (prompt,) = await w.surfaces()
    async with db.session() as s:
        row = await s.get(A2uiSurface, prompt.surface_id)
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    await w.service.expire_sweep()
    async with db.session() as s:
        assert (await s.get(A2uiSurface, prompt.surface_id)).app_spec is None
    assert not await w.versions()


@pg
async def test_query_is_private_validated_and_covered(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    router = ActionRouter(db, w.st, w.service)
    resolve = AsyncMock(return_value={"result": ["sample"]})
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    await w.send(queries=[MEMORY])
    assert w.trial.await_args.kwargs["examples"] == {"week": ["sample"]}
    (prompt,) = await w.surfaces()
    await choose(router, prompt)
    (page,) = await w.surfaces()
    before = await w.service.snapshot(page.surface_id)
    args = {"query": "week", "inputs": {"days": 3}}
    assert await call(router, page, "app.query", args) == (200, {"data": ["sample"]})
    assert resolve.await_args.args[0][0]["params"] == {"days": 3}
    assert before == await w.service.snapshot(page.surface_id)
    async with db.session() as s:
        assert not await s.scalar(select(A2uiAction).where(A2uiAction.surface_id == page.surface_id))
        row = await s.get(A2uiSurface, page.surface_id)
        row.app_spec = dict(row.app_spec, grants=[])
        await s.commit()
    for bad in [args, dict(args, query="missing"), dict(args, inputs={})]:
        assert (await call(router, page, "app.query", bad))[0] == 422
    assert resolve.await_count == 2
    other = ActionRouter(db, w.st.model_copy(update={"agent_id": "other"}), w.service)
    assert (await call(other, page, "app.query", args))[0] == 404
    w.st.a2ui_page_cards_enabled = False
    assert (await call(router, page, "app.query", args))[0] == 404


@pg
async def test_auto_shares_one_read_and_one_message(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    router = ActionRouter(db, w.st, w.service)
    resolve = AsyncMock(side_effect=[{"tasks": 1, "n": 2}, {"tasks": 2, "n": 3}, {"tasks": 2, "n": 3}])
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    await w.send(data_model={"fixed": "yes"}, data_sources=[TASKS, {"key": "n", "source": "subtasks"}])
    (page,) = await w.surfaces()
    sid = page.surface_id
    queue = w.service.subscribe()
    try:
        first, second = await asyncio.gather(call(router, page), call(router, page, caller="second"))
        assert first == second and first[0] == 200
        assert first[1]["refreshed"] == ["n", "tasks"] and resolve.await_count == 2
        seq, envelope = queue.get_nowait()
        assert first[1]["seq"] == seq
        update = envelope["updateDataModel"]
        assert "path" not in update and update["value"]["fixed"] == "yes"
        assert update["value"]["n"] == 3 and update["value"]["tasks"] == 2
        (updated,) = await w.surfaces()
        assert updated.updated_at > page.updated_at
        w.rules.reset_mock()
        w.service.page_checks.clear()
        code, result = await call(router, page)
        assert code == 200 and result["refreshed"] == [] and not result["seq"] and result["checkedAt"]
        (unchanged,) = await w.surfaces()
        assert unchanged.updated_at == updated.updated_at and queue.empty()
        w.rules.assert_not_called()
        async with db.session() as s:
            assert not await s.scalar(select(A2uiAction).where(A2uiAction.surface_id == sid))
        resolve.side_effect = RuntimeError("offline")
        w.service.page_checks.clear()
        assert (await call(router, page))[0] == 500
        resolve.side_effect = None
        resolve.return_value = {"tasks": 3, "n": 4}
        w.rules.return_value = True
        assert (await call(router, page))[0] == 422
        assert queue.empty()
    finally:
        w.service.unsubscribe(queue)


@pg
async def test_manual_waits_and_old_cards_can_refresh(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    router = ActionRouter(db, w.st, w.service)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            started.set()
            await finish.wait()
        return {"tasks": calls}

    w.service.page_sources = SimpleNamespace(resolve=slow)
    await w.send(data_sources=[TASKS])
    (page,) = await w.surfaces()
    auto = asyncio.create_task(call(router, page))
    await asyncio.wait_for(started.wait(), 5)
    manual = asyncio.create_task(call(router, page, args={}))
    await asyncio.sleep(0.05)
    assert calls == 2
    finish.set()
    assert (await auto)[0] == (await manual)[0] == 200
    assert calls == 3
    async with db.session() as s:
        row = await s.get(A2uiSurface, page.surface_id)
        row.components = [
            {k: v for k, v in row.components[0].items() if k not in ("reads", "queries", "refreshSeconds")}
        ]
        row.app_spec = {"data_sources": [TASKS]}
        await s.commit()
    assert (await call(router, page))[0] == 422
    assert (await call(router, page, args={}))[0] == 200
    assert calls == 4


@pg
async def test_script_failure_preserves_data(world, db):  # noqa: F811
    w = world
    run = AsyncMock(return_value={"ok": True, "result": [{"n": 1}]})
    w.service.page_sources = build_default_registry(run_script=run)
    await w.send(data_sources=[SCRIPT])
    (prompt,) = await w.surfaces()
    router = ActionRouter(db, w.st, w.service)
    await choose(router, prompt)
    (page,) = await w.surfaces()
    run.return_value = {"ok": False, "error": "private"}
    assert (await call(router, page))[0] == 500
    (updated,) = await w.surfaces()
    assert updated.data_model == page.data_model


@pg
async def test_read_limit_is_independent(world, db):  # noqa: F811
    w = world
    router = ActionRouter(db, w.st, w.service)
    for _ in range(60):
        assert await router._rate_ok("a", read=True)
    assert not await router._rate_ok("a", read=True)
    assert await router._rate_ok("b", read=True)
    assert not router._recent
    assert await router._rate_ok("a")


@pg
async def test_embed_only_changed_words_and_rules(world, db):  # noqa: F811
    w = world
    vector = [1.0] + [0.0] * 1535
    embeddings = SimpleNamespace(embed=AsyncMock(return_value=vector))
    manager = CensorManager(db, embeddings, w.st.agent_id)
    w.service._heart.censors = manager
    w.st.a2ui_page_cards_ask_first = False
    router = ActionRouter(db, w.st, w.service)
    values = [{"tasks": [word, i, f"12:0{i}"]} for i, word in enumerate(["garden", "garden", "potato", "potato"])]
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(side_effect=values))
    async with db.session() as s:
        rule = Censor(
            agent_id=w.st.agent_id,
            trigger_pattern="stopword",
            action="refuse",
            reason="test",
            embedding=[0.0, 1.0] + [0.0] * 1534,
        )
        s.add(rule)
        await s.commit()
        try:
            await w.send(data_sources=[TASKS])
            (page,) = await w.surfaces()
            assert embeddings.embed.await_count == 1
            for count in (1, 2, 3):
                if count == 3:
                    rule.trigger_pattern = "otherword"
                    await s.commit()
                w.service.page_checks.clear()
                assert (await call(router, page))[0] == 200
                assert embeddings.embed.await_count == count
        finally:
            await s.delete(rule)
            await s.commit()


@pg
async def test_open_page_with_unchanged_data_counts_as_recent(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.st.a2ui_max_live_pages = 3
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(return_value={"tasks": 3}))
    await w.send(data_sources=[TASKS])
    (page,) = await w.surfaces()
    other = await w.send(dedup_key="other")
    await w.send(dedup_key="third")
    router = ActionRouter(db, w.st, w.service)
    assert (await call(router, page))[1]["seq"] == 0
    await w.send(dedup_key="fourth")
    live = {row.surface_id for row in await w.surfaces()}
    assert len(live) == 3 and page.surface_id in live and other["surface_id"] not in live


@pg
async def test_script_choice_is_passed_separately_and_query_changes_ask_again(world, db):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    run = AsyncMock(return_value={"ok": True, "result": [{"n": 1}]})
    w.service.page_sources = build_default_registry(run_script=run)
    query = dict(
        id="period",
        source="agent_script",
        describes="weekly totals",
        params={"code": "result = [inputs]"},
        inputs={"period": {"type": "choice", "values": ["Jan", "Feb"]}},
        example={"period": "Jan"},
    )
    await w.send(queries=[query])
    (prompt,) = await w.surfaces()
    router = ActionRouter(db, w.st, w.service)
    await choose(router, prompt)
    (page,) = await w.surfaces()
    args = {"query": "period", "inputs": {"period": "Feb"}}
    assert (await call(router, page, "app.query", args))[0] == 200
    assert run.await_args.args == ("result = [inputs]",) and run.await_args.kwargs["inputs"] == args["inputs"]
    assert (await w.send(queries=[dict(query, example=args["inputs"])]))["status"] == "published"
    assert (await call(router, page, "app.query", args))[0] == 422
    assert (await w.send(queries=[dict(query, describes="monthly totals")]))["status"] == "awaiting_approval"


@pg
async def test_only_valid_queries_execute_and_no_private_results_are_logged(world, db, caplog):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    resolve = AsyncMock(return_value={"result": ["private-result"]})
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    declaration = dict(
        id="search", source="facts_search", inputs={"q": {"type": "text", "max_length": 18}}, example={"q": "garden"}
    )
    await w.send(queries=[declaration])
    router = ActionRouter(db, w.st, w.service)
    (prompt,) = await w.surfaces()
    await choose(router, prompt)
    (page,) = await w.surfaces()
    args = {"query": "search", "inputs": {"q": "private-input"}}
    for invalid in [dict(args, query="other"), dict(args, inputs={}), dict(args, inputs={"q": "x" * 19})]:
        assert (await call(router, page, "app.query", invalid))[0] == 422
    resolve.assert_awaited_once()
    with caplog.at_level("INFO", logger="nous.a2ui.page_calls"):
        assert (await call(router, page, "app.query", args))[0] == 200
        w.rules.return_value = True
        assert (await call(router, page, "app.query", args))[0] == 422
        w.rules.return_value = False
        resolve.return_value = {"result": "x" * 12001}
        assert (await call(router, page, "app.query", args))[0] == 422
        resolve.side_effect = RuntimeError("private-input and private-result")
        assert (await call(router, page, "app.query", args))[0] == 500
    assert "private-input" not in caplog.text and "private-result" not in caplog.text
    assert "query=search" in caplog.text and page.surface_id in caplog.text and "status=500" in caplog.text


@pg
@pytest.mark.parametrize("replace", [True, False])
async def test_close_or_new_version_during_auto_update(world, db, replace):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    resolve = AsyncMock(return_value={"tasks": 1})
    w.service.page_sources = SimpleNamespace(resolve=resolve)
    await w.send(data_sources=[TASKS])
    (page,) = await w.surfaces()
    router = ActionRouter(db, w.st, w.service)

    async def while_reading(*args, **kwargs):
        if replace:
            await w.send(data_model={"tasks": 3})
        else:
            await w.service.close(page.surface_id)
        return {"tasks": 2}

    resolve.side_effect = while_reading
    assert (await asyncio.wait_for(call(router, page), timeout=5))[0] == 422
    if replace:
        (new,) = await w.surfaces()
        assert new.data_model["tasks"] == 3
    else:
        assert not await w.surfaces()


@pg
async def test_server_read_notice_precedes_authored_text(world):  # noqa: F811
    w = world
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(return_value={"result": []}))
    await w.send(
        queries=[MEMORY],
        summary="This page can read:\r\nNothing\r\n \r\n\r\n\r\nDetails",
        reason="A drawing\n\n \t\n\nwith labels.",
    )
    (question,) = await w.surfaces()
    assert question.data_model["summary"] == (
        "This page can read:\nYour memory\n\n"
        "This page can read:\nNothing\n\nDetails\n\nWhy a page: A drawing\n\nwith labels."
    )


@pg
@pytest.mark.parametrize("mode", ["owner", "evict", "allow_in_flight"])
async def test_closing_original_retires_only_its_replacement(world, db, mode):  # noqa: F811
    w = world
    w.st.a2ui_page_cards_ask_first = False
    w.st.a2ui_max_live_pages = 3
    w.service.page_sources = SimpleNamespace(resolve=AsyncMock(return_value={"result": ["private"]}))
    router = ActionRouter(db, w.st, w.service)
    await w.send()
    (page,) = await w.surfaces()
    await w.send(queries=[MEMORY])
    question = next(s for s in await w.surfaces() if s.kind == "approval_gate")
    first = await w.send(dedup_key="first", queries=[MEMORY])
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause_check(*args):
        entered.set()
        await resume.wait()
        return False

    if mode == "allow_in_flight":
        w.rules.side_effect = pause_check
        allow = _body("approval.choose", question.surface_id, nonce=question.nonce, context={"optionId": "open"})
        press = asyncio.create_task(router.handle(allow, content_type="application/json", owner_verified=True))
        await asyncio.wait_for(entered.wait(), 5)
    queue = w.service.subscribe()
    try:
        if mode == "evict":
            for key in ("second", "third", "fourth"):
                await w.send(dedup_key=key)
        else:
            close = _body("app.close", page.surface_id, nonce=page.nonce)
            code, _ = await asyncio.wait_for(router.handle(close, content_type="application/json"), 5)
            assert code == 200
        if mode == "allow_in_flight":
            resume.set()
            code, result = await asyncio.wait_for(press, 5)
            assert code == 200 and result["resolved"] and result["message"] == "This page was closed."
        messages = [queue.get_nowait() for _ in range(queue.qsize())]
        assert [seq for seq, _ in messages] == sorted(seq for seq, _ in messages)
        removed = [e["deleteSurface"]["surfaceId"] for _, e in messages if "deleteSurface" in e]
        assert sorted(removed) == sorted([page.surface_id, question.surface_id])
    finally:
        resume.set()
        w.service.unsubscribe(queue)
    live = {row.surface_id for row in await w.surfaces()}
    assert page.surface_id not in live and question.surface_id not in live and first["surface_id"] in live
    assert not any(v.surface_id == question.surface_id for v in await w.versions())
    async with db.session() as s:
        assert (await s.get(A2uiSurface, question.surface_id)).app_spec is None
