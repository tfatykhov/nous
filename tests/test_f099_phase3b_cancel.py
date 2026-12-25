"""F099 Phase 3b: intention.cancel on the active card. Handler level first, then the real runner, router and route."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from f099_cards_support import CARDS, card_row, cards_env, tap  # noqa: F401
from f099_support import (  # noqa: F401
    OWNER_HEADERS,
    env_factory,
    finish,
    make_child,
    make_root,
    runner_env,
    set_intention,
)
from sqlalchemy import select
from starlette.applications import Starlette

from nous import owner_actions
from nous.a2ui.actions import ActionContext, ActionRouter
from nous.a2ui.intention_keys import ACTIVE_KEY, proposal_key
from nous.api.intention_routes import build_intention_routes
from nous.brain import continuation
from nous.config import Settings
from nous.storage.models import A2uiAction, Intention

ACTOR = "alice@example.com"
_OWN = object()  # "the context is the one naming the root"


def _router(runner, **over) -> ActionRouter:
    return ActionRouter(None, Settings(_env_file=None, **{**CARDS, **over}), None, continuation_runner=runner)


def _ctx(router, root_id, *, key=ACTIVE_KEY, listed=None, context=_OWN, nonce="n"):
    listed = [root_id] if listed is None else listed
    surface = SimpleNamespace(
        surface_id="card-1",
        dedup_key=key,
        nonce=nonce,
        title="Active intentions",
        data_model={"fingerprint": "f", "roots": {str(r): {"status": "Running"} for r in listed}},
    )
    ctx = {"rootId": str(root_id)} if context is _OWN else context
    return ActionContext(
        surface=surface, name="intention.cancel", context=ctx, data_model=None, services=router, actor=ACTOR
    )


async def _press(router, ctx, at):
    """One press, ``at`` seconds on the router's clock."""
    router._clock = lambda: at
    ctx.received_at = at
    return await router._handlers[ctx.name].fn(ctx)


async def _run(router, ctx):
    """The owner's cancel: the first press only asks, the one a second later is the answer."""
    await _press(router, ctx, 0)
    return await _press(router, ctx, 1)


def _runner(**kw):
    return SimpleNamespace(cancel_root=AsyncMock(**kw))


def test_the_verb_is_registered_mutating_and_irreversible_metadata_only():
    meta = _router(_runner())._handlers["intention.cancel"]
    assert meta.mutating is True and meta.irreversible is True


async def test_a_listed_root_is_cancelled_through_the_runner_and_its_line_is_patched():
    rid = uuid.uuid4()
    runner = _runner(return_value=continuation.CancelOutcome(root_id=rid, cancelled_intentions=2, cancelled_subtasks=1))
    router = _router(runner)
    result = await _run(router, _ctx(router, rid))
    assert result.ok and not result.resolve_surface
    assert result.message == "Cancelled: 2 piece(s) of work stopped"
    assert result.data_patches == [(f"/roots/{rid}/status", result.message)]
    runner.cancel_root.assert_awaited_once_with(rid, reason="cancelled from companion", actor=f"companion:{ACTOR}")


async def test_the_first_press_stops_nothing_and_is_refused_with_a_sentence_naming_the_work():
    """Refused, not accepted: the app shows only refusals under a button, and an accepted press counts as a cancel."""
    rid = uuid.uuid4()
    runner = _runner()
    router = _router(runner)
    result = await _press(router, _ctx(router, rid), 0)
    assert not result.ok and result.data_patches == [] and not result.resolve_surface
    assert result.message == (
        f"This press stopped nothing. Press Cancel again within 30 seconds to stop this work ({rid.hex[:8]})."
    )
    runner.cancel_root.assert_not_awaited()


@pytest.mark.parametrize(
    ("presses", "stopped"),
    [([0, 0.5], 1), ([0, 30], 1), ([0, 0.2], 0), ([0, 0.3, 0.6, 0.9, 1.2], 0), ([0, 31], 0), ([0, 31, 32], 1)],
    ids=["half-a-second", "thirty-seconds", "sooner", "sooner-each-time", "too-late", "asked-again"],
)
async def test_the_second_press_counts_from_half_a_second_to_thirty_seconds(presses, stopped):
    rid = uuid.uuid4()
    runner = _runner(return_value=continuation.CancelOutcome(root_id=rid, cancelled_intentions=1))
    router = _router(runner)
    for at in presses:
        result = await _press(router, _ctx(router, rid), at)
    assert runner.cancel_root.await_count == stopped and result.ok is bool(stopped)


async def test_a_press_on_another_row_or_on_a_rebuilt_card_is_a_first_press():
    a, b = uuid.uuid4(), uuid.uuid4()
    runner = _runner(return_value=continuation.CancelOutcome(root_id=a, cancelled_intentions=1))
    router = _router(runner)
    for at, (rid, nonce) in enumerate([(a, "n"), (b, "n"), (a, "n"), (a, "rebuilt")]):
        assert not (await _press(router, _ctx(router, rid, listed=[a, b], nonce=nonce), at)).ok
    runner.cancel_root.assert_not_awaited()
    assert (await _press(router, _ctx(router, a, listed=[a, b], nonce="rebuilt"), 4)).ok


async def test_a_repeat_says_so_and_a_truncated_cascade_says_how_to_finish_it():
    rid = uuid.uuid4()
    router = _router(_runner(return_value=continuation.CancelOutcome(root_id=rid, already_cancelled=True)))
    assert (await _run(router, _ctx(router, rid))).message == "Already cancelled"
    truncated = continuation.CancelOutcome(root_id=rid, cancelled_intentions=1, truncated=True)
    router = _router(_runner(return_value=truncated))
    hint = f"(more remain: send /cancel_intention {rid.hex[:8]} in chat)"
    assert (await _run(router, _ctx(router, rid))).message.endswith(hint)


@pytest.mark.parametrize(
    "context",
    [{}, {"rootId": "not-a-uuid"}, {"rootId": 7}, {"rootId": str(uuid.uuid4())}, "oops", None, ["rootId"]],
    ids=["none-named", "malformed", "not-a-string", "not-on-the-card", "str-context", "null-context", "list-context"],
)
async def test_a_root_not_on_the_card_is_refused_and_nothing_is_called(context):
    runner = _runner()
    router = _router(runner)
    result = await _run(router, _ctx(router, uuid.uuid4(), context=context))
    assert not result.ok and result.data_patches == [] and not result.resolve_surface
    runner.cancel_root.assert_not_awaited()


@pytest.mark.parametrize(
    "key",
    [None, "", pytest.param(proposal_key(uuid.uuid4()), id="proposal"), "intention:active:extra", "dag-approval:x"],
)
async def test_a_card_without_the_active_key_refuses_the_verb(key):
    runner = _runner()
    router = _router(runner)
    result = await _run(router, _ctx(router, uuid.uuid4(), key=key))
    assert not result.ok and result.message == "this button does not belong to this card"
    runner.cancel_root.assert_not_awaited()


async def test_without_a_runner_or_with_cards_off_the_card_says_continuation_is_not_running():
    rid = uuid.uuid4()
    for router in (_router(None), _router(_runner(), intention_cards_enabled=False)):
        result = await _run(router, _ctx(router, rid))
        assert not result.ok and result.message == "continuation is not running"


async def test_the_stores_refusals_are_the_fixed_sentences_and_leave_the_card_up():
    rid = uuid.uuid4()
    router = _router(_runner(side_effect=continuation.CancelRefused(continuation.REFUSE_FINISHED)))
    result = await _run(router, _ctx(router, rid))
    assert not result.ok and result.message == owner_actions.CANCEL_REFUSALS["finished"] and result.data_patches == []
    router = _router(_runner(side_effect=continuation.RootNotFound(str(rid))))
    assert (await _run(router, _ctx(router, rid))).message == "no such intention"


async def test_a_runner_failure_is_a_refusal_not_a_500_and_the_card_is_untouched(caplog):
    rid = uuid.uuid4()
    router = _router(_runner(side_effect=RuntimeError("db is down")))
    result = await _run(router, _ctx(router, rid))
    assert not result.ok and result.message == "the cancel could not be processed" and result.data_patches == []
    assert rid.hex[:8] in caplog.text and str(rid) not in caplog.text


# ---- the real runner, the real router, the REST route -------------------------------------------------------


async def _row(env, intention_id) -> Intention:
    async with env.db.session() as s:
        stmt = select(Intention).where(Intention.id == intention_id).execution_options(populate_existing=True)
        return (await s.execute(stmt)).scalar_one()


@pytest.mark.postgres_only
async def test_the_card_and_the_rest_route_leave_the_same_rows_and_say_the_same_refusal(cards_env):  # noqa: F811
    """One function, two surfaces: two identical roots, one cancelled from the card, one by POST."""
    env = await cards_env()
    via_card, via_rest, finished = await make_root(env), await make_root(env), await make_root(env)
    child_card, child_rest = await make_child(env, via_card), await make_child(env, via_rest)
    app = Starlette(routes=build_intention_routes(database=env.db, settings=env.settings, continuation_runner=env.cont))

    card = await _run(env.router, _ctx(env.router, via_card.id))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://nous", headers=OWNER_HEADERS) as client:
        rest = (await client.post(f"/intentions/{via_rest.id}/cancel", json={"actor": "t"})).json()
        again = (await client.post(f"/intentions/{via_rest.id}/cancel", json={"actor": "t"})).json()
    assert card.ok and card.message == f"Cancelled: {rest['cancelled_intentions']} piece(s) of work stopped"
    for root, child in ((via_card, child_card), (via_rest, child_rest)):
        assert (await _row(env, root.id)).root_cancelled_at is not None
        assert (await _row(env, root.id)).state == "cancelled" == (await _row(env, child.id)).state
    assert again["already_cancelled"] is True
    assert (await _run(env.router, _ctx(env.router, via_card.id))).message == "Already cancelled"

    # Nothing running any more: the subtask finished and the intention closed (as in test_f099_phase2e_routes).
    await finish(env, await env.heart.subtasks.get(uuid.UUID(finished.source_id)))
    await set_intention(env, finished.id, state="closed", close_reason="resolved")
    refused = await _run(env.router, _ctx(env.router, finished.id))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://nous", headers=OWNER_HEADERS) as client:
        route = await client.post(f"/intentions/{finished.id}/cancel", json={})
    assert route.status_code == 409 and route.json()["refusal"] == "finished"
    assert not refused.ok and refused.message == owner_actions.CANCEL_REFUSALS["finished"]


@pytest.mark.postgres_only
async def test_a_root_not_on_the_card_is_refused_and_untouched(cards_env):  # noqa: F811
    env = await cards_env()
    listed, unlisted = await make_root(env), await make_root(env)
    result = await _run(env.router, _ctx(env.router, unlisted.id, listed=[listed.id]))
    assert not result.ok
    row = await _row(env, unlisted.id)
    assert row.root_cancelled_at is None and row.state != "cancelled"


@pytest.mark.postgres_only
async def test_a_tap_through_the_router_cancels_and_patches_the_server_copy(cards_env):  # noqa: F811
    """The whole gate: surface live, allowed action, shape, nonce, handler, patch, audit. Built by the real builder."""
    from nous.a2ui.builders.intention_cards import intention_active

    env = await cards_env()
    root = await make_root(env)
    async with env.db.session() as s:
        (view,) = await continuation.list_roots(s, env.agent, state="open", limit=10, settings=env.settings)
    maxima = {"depth": 3, "spawns": 12, "turns": 8, "tokens": 400000}
    built = intention_active({"roots": [view], "reports": {}, "maxima": maxima})
    surface_id = await env.service.push_built(built, dedup_key=ACTIVE_KEY, notify=False, reserved_key_ok=True)

    env.router._clock = lambda: 0
    status, payload = await tap(env, surface_id, "intention.cancel", {"rootId": str(root.id)}, actor=ACTOR)
    assert status == 422 and payload["error"]["message"].startswith("This press stopped nothing.")
    assert (await _row(env, root.id)).root_cancelled_at is None
    env.router._clock = lambda: 1
    status, payload = await tap(env, surface_id, "intention.cancel", {"rootId": str(root.id)}, actor=ACTOR)
    assert status == 200 and payload["ok"] and not payload["resolved"]
    assert (await _row(env, root.id)).root_cancelled_at is not None
    async with env.db.session() as s:  # the owner's count of cancels reads the completed presses
        presses = select(A2uiAction.status).where(A2uiAction.agent_id == env.agent).order_by(A2uiAction.created_at)
        assert (await s.execute(presses)).scalars().all() == ["rejected", "completed"]
    model = await env.service.live_data_model(ACTIVE_KEY)
    assert model["roots"][str(root.id)]["status"].startswith("Cancelled: ")
    status, _ = await tap(env, surface_id, "intention.cancel", {"rootId": str(uuid.uuid4())}, actor=ACTOR)
    assert status == 422  # not on the card: ACTION_FAILED, nothing cancelled


@pytest.mark.postgres_only
async def test_the_second_press_counts_only_on_the_same_build_of_the_card(cards_env):  # noqa: F811
    """The second press counts only on the build of the card that asked."""
    env = await cards_env()
    first = await make_root(env)
    await env.cont._active_card()
    card = await card_row(env, ACTIVE_KEY)

    async def press(root, at):
        env.router._clock = lambda: at
        return (await tap(env, card.surface_id, "intention.cancel", {"rootId": str(root.id)}))[0]

    assert await press(first, 0) == 422
    second = await make_root(env)
    assert await env.cont._active_card() == 1  # the same card, replaced
    assert [await press(root, at) for at, root in enumerate((first, second, first), 1)] == [422] * 3
    assert [(await _row(env, r.id)).root_cancelled_at for r in (first, second)] == [None, None]
    assert await press(first, 4) == 200
    assert (await _row(env, first.id)).root_cancelled_at is not None
    assert (await _row(env, second.id)).root_cancelled_at is None


@pytest.mark.postgres_only
async def test_the_time_between_two_presses_is_measured_at_their_arrival(cards_env):  # noqa: F811
    """The gate takes a second of the router's clock here."""
    env = await cards_env()
    root = await make_root(env)
    await env.cont._active_card()
    card = await card_row(env, ACTIVE_KEY)
    now = 0.0
    env.router._clock = lambda: now

    async def check(_text):
        nonlocal now
        now += 1
        return []

    env.router._heart = SimpleNamespace(check_censors=check)

    async def press():
        return (await tap(env, card.surface_id, "intention.cancel", {"rootId": str(root.id)}))[0]

    assert await asyncio.gather(press(), press()) == [422, 422]
    assert await press() == 422
    assert (await _row(env, root.id)).root_cancelled_at is None
    now += 0.5
    assert await press() == 200
    assert (await _row(env, root.id)).root_cancelled_at is not None


@pytest.mark.postgres_only
async def test_an_equal_timestamp_is_the_same_press(cards_env):  # noqa: F811
    """It is answered with the question again and leaves the time of the question as it was."""
    env = await cards_env()
    root = await make_root(env)
    await env.cont._active_card()
    card = await card_row(env, ACTIVE_KEY)

    async def press(at, second):
        env.router._clock = lambda: at
        stamp = f"2026-12-22T10:00:{second:02}.000Z"
        context = {"rootId": str(root.id)}
        status, body = await tap(env, card.surface_id, "intention.cancel", context, timestamp=stamp)
        return status, body.get("error", {}).get("message", "")[:27]

    asks = (422, "This press stopped nothing.")
    assert [await press(0, 0), await press(1, 0)] == [asks, asks]
    assert (await _row(env, root.id)).root_cancelled_at is None
    assert await press(1.2, 1) == (200, "")
    assert (await _row(env, root.id)).root_cancelled_at is not None


async def test_a_sooner_press_does_not_make_an_equal_timestamp_a_new_one():
    rid = uuid.uuid4()
    runner = _runner(return_value=continuation.CancelOutcome(root_id=rid, cancelled_intentions=1))
    router = _router(runner)
    for at, stamp, ok in [(0, "a", False), (0.2, "b", False), (1, "a", False), (1.1, "b", False), (1.2, "c", True)]:
        ctx = _ctx(router, rid)
        ctx.timestamp = stamp
        assert (await _press(router, ctx, at)).ok is ok
    runner.cancel_root.assert_awaited_once()
