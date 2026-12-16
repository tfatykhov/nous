"""The team review gate's owner side (PR C): the two Team settings, the goal's ``review`` field and the owner's two
routes, built against ``nous/goals/review_contract.py`` and its fixtures. The service is a stand-in: D builds it."""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from goal_routes_support import FORBIDDEN, OWNER, active, send, settings_for
from starlette.applications import Starlette
from test_autonomy_routes import OWNER as AUTONOMY_OWNER
from test_autonomy_routes import _send, agent_id, rig  # noqa: F401

from nous.api.goal_routes import (
    GOALS_OFF,
    REVIEW_CHECKS_SHOWN,
    REVIEW_FINDINGS_SHOWN,
    REVIEW_TEXT_CHARS,
    build_goal_routes,
    clip,
    review_field,
)
from nous.api.owner_guard import OwnerGuard
from nous.autonomy.registry import TEAM, entry_by_key
from nous.config import Settings
from nous.goals import review_contract as contract
from nous.goals.review_contract import DormantReviewService, ReviewActionRefused
from nous.goals.store import GoalStore
from tests.review_contract_fixtures import held_cycle, ready_view, uncertain_send

RESTART = "/goals/G-0001/review/restart"
RESOLVE = "/goals/G-0001/review/resolve"
BODIES = {RESTART: {"n": 1, "version": 3}, RESOLVE: {"dispatch_id": "d-1", "outcome": "sent"}}


# ---- the settings -------------------------------------------------------------------------------------------------


def test_the_two_settings_are_team_entries_with_the_contracts_names_and_defaults() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    enabled, model = entry_by_key(contract.ENABLED_SETTING), entry_by_key(contract.MODEL_SETTING)
    assert (enabled.card, model.card) == (TEAM, TEAM)
    assert enabled.default is True is settings.goal_review_enabled is contract.ENABLED_DEFAULT
    assert model.default == "auto" == settings.goal_review_model == contract.MODEL_DEFAULT
    # Entries: no environment variable sets them.
    assert {contract.ENABLED_SETTING, contract.MODEL_SETTING}.isdisjoint(Settings.model_fields)


def test_what_each_takes_and_what_asks_to_be_confirmed() -> None:
    enabled, model = entry_by_key(contract.ENABLED_SETTING), entry_by_key(contract.MODEL_SETTING)
    assert [enabled.check(v) for v in (True, False)] == [None, None]
    assert all(enabled.check(v) for v in ("on", "off", 1, 0, None, "true"))
    assert [model.check(v) for v in ("auto", "claude-sonnet-5-5")] == [None, None]
    assert all(model.check(v) for v in ("", "Auto", "gpt-9", None, 5, ["auto"], "claude-" + "x" * 80))
    assert enabled.loosens(True, False)  # turning the emergency switch off is confirmed
    assert enabled.loosens(False, True) is None and enabled.loosens(True, True) is None
    assert model.loosens("auto", "claude-opus-5-5") is None


def test_the_model_choices_are_automatic_and_the_claude_models_of_the_owners_list() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    settings._worker_models = ("other-model", "claude-own", "claude-opus-5-5")
    choices = entry_by_key(contract.MODEL_SETTING).choices(settings)
    assert list(choices) == ["auto", "claude-own", "claude-opus-5-5"]
    assert choices["auto"]  # the automatic pick is said in words


@pytest.mark.postgres_only
async def test_each_is_saved_and_applies_at_once(rig):  # noqa: F811
    r = await rig()
    r.settings._worker_models = ("claude-own",)
    key = contract.ENABLED_SETTING
    asked = await _send(r.app, "PUT", f"/autonomy/entries/{key}", headers=AUTONOMY_OWNER, json={"value": False})
    assert asked.status_code == 409 and asked.json()["needs_confirm"] is True and r.settings.goal_review_enabled
    done = await _send(
        r.app, "PUT", f"/autonomy/entries/{key}", headers=AUTONOMY_OWNER, json={"value": False, "confirm": True}
    )
    assert done.status_code == 200, done.text
    assert r.settings.goal_review_enabled is False
    back = await _send(r.app, "DELETE", f"/autonomy/entries/{key}", headers=AUTONOMY_OWNER)
    assert back.status_code == 200 and r.settings.goal_review_enabled is True
    key = contract.MODEL_SETTING
    for value, status in (("claude-own", 200), ("claude-not-listed", 400), ("other-model", 400), ("auto", 200)):
        put = await _send(r.app, "PUT", f"/autonomy/entries/{key}", headers=AUTONOMY_OWNER, json={"value": value})
        assert put.status_code == status, (value, put.text)
    assert r.settings.goal_review_model == "auto"
    team = await _send(r.app, "GET", "/autonomy/team", headers=AUTONOMY_OWNER)
    rows = {row["key"]: row for row in team.json()["entries"]}
    assert rows[contract.ENABLED_SETTING]["value"] is True
    assert rows[contract.MODEL_SETTING]["values"] == ["auto", "claude-own"]


# ---- the review field ---------------------------------------------------------------------------------------------


def test_no_view_or_an_unknown_mode_reads_blocked_with_the_live_policy() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    settings._goal_review_enabled = False
    for view in (None, {}, {"mode": "legacy"}, {"mode": None}, "ready"):
        field = review_field(view, settings)
        assert field == {
            "mode": "blocked",
            "pending_restart": False,
            "enabled": False,
            "model": "auto",
            "cycle": None,
            "uncertain": [],
        }


def test_a_cycle_is_shown_only_when_ready() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    for mode in ("dormant", "blocked"):
        assert review_field({**ready_view(), "mode": mode}, settings)["cycle"] is None
    field = review_field(ready_view(), settings)
    cycle = held_cycle()
    assert field["mode"] == "ready" and field["cycle"] == {
        **cycle,
        "findings_total": len(cycle["findings"]),
        "checks_total": len(cycle["checks"]),
    }


def test_uncertain_sends_are_shown_only_when_ready_and_bounded() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    send = uncertain_send()
    for mode in ("dormant", "blocked"):
        assert review_field({**ready_view(uncertain=[send]), "mode": mode}, settings)["uncertain"] == []
    assert review_field(ready_view(uncertain=[send]), settings)["uncertain"] == [send]
    long = {**send, "item": "<b>" + "i" * 999, "reason": "r" * 999, "dispatch_id": "d" * 999, "at": 7}
    shown = review_field(ready_view(uncertain=[long] * 50), settings)["uncertain"]
    assert len(shown) == 20 and shown[0]["at"] == "7"
    assert len(shown[0]["item"]) == len(shown[0]["reason"]) == 500 and len(shown[0]["dispatch_id"]) == 120


def test_the_reviewers_text_is_bounded_in_number_and_length() -> None:
    cycle = held_cycle()
    cycle["findings"] = ["x" * 5000] * 100
    cycle["checks"] = [{"id": "c" * 999, "result": "bogus", "refs": ["r" * 999] * 50}] * 100
    cycle["hold_reason"] = "h" * 5000
    shown = review_field(ready_view(cycle), Settings(_env_file=None, agent_id="a"))["cycle"]
    assert len(shown["findings"]) == REVIEW_FINDINGS_SHOWN and shown["findings_total"] == 100
    assert len(shown["checks"]) == REVIEW_CHECKS_SHOWN and shown["checks_total"] == 100
    assert max(len(text) for text in shown["findings"]) == REVIEW_TEXT_CHARS == len(shown["hold_reason"])
    assert shown["checks"][0]["result"] == "not_run" and len(shown["checks"][0]["refs"]) == 10
    assert max(len(ref) for check in shown["checks"] for ref in check["refs"] + [check["id"]]) == 120


# ---- the routes, with stand-ins -----------------------------------------------------------------------------------


class Service:
    """A ``ReviewService`` stand-in: answers ``result`` or raises it, and keeps what it was asked."""

    def __init__(self, result: Any = None) -> None:
        self.result, self.calls = result, []

    def _answer(self) -> Any:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def view(self, agent: str, goal_id: str) -> Any:
        self.calls.append(("view", agent, goal_id))
        return self._answer()

    async def resolve_unknown(self, agent: str, goal_id: str, dispatch_id: str, *, outcome: str, actor: str) -> Any:
        self.calls.append(("resolve", agent, goal_id, dispatch_id, outcome, actor))
        return self._answer()

    async def status(self, agent: str) -> Any:
        self.calls.append(("status", agent))
        return self._answer()

    async def request_activation(self, agent: str, *, actor: str) -> Any:
        self.calls.append(("activate", agent, actor))
        return self._answer()

    async def restart_fixing(self, agent: str, goal_id: str, *, n: int, version: int, actor: str) -> Any:
        self.calls.append(("restart", agent, goal_id, n, version, actor))
        return self._answer()


class Goals:
    """A ``GoalStore`` stand-in that knows one goal, ``G-0001``."""

    def __init__(self) -> None:
        self.goal = SimpleNamespace(id=uuid.uuid4())

    async def get(self, ref: str) -> Any:
        return self.goal if ref == "G-0001" else None


def _app(review: Any, *, goals: Any = True) -> tuple[Starlette, Settings, Any]:
    settings = settings_for()
    store = Goals() if goals is True else goals
    routes = build_goal_routes(database=None, settings=settings, goals=store, guard=OwnerGuard(settings), review=review)
    return Starlette(routes=routes), settings, store


@pytest.mark.parametrize("path", [contract.ACTIVATE_ROUTE, RESTART, RESOLVE])
async def test_each_route_needs_the_owners_secret_and_answer_goals_off(path: str) -> None:
    service = Service()
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", path, json=BODIES.get(path, {}))
    assert (response.status_code, response.json()) == (403, FORBIDDEN)
    off, _s, _g = _app(service, goals=None)
    response = await send(off, "POST", path, headers=OWNER, json=BODIES.get(path, {}))
    assert (response.status_code, response.json()) == (503, GOALS_OFF)
    assert service.calls == []


async def test_activation_is_202_pending_restart_with_the_agent_from_the_server() -> None:
    service = Service({"requested_at": "2026-12-16T10:00:00+00:00", "pending_restart": True})
    app, settings, _goals = _app(service)
    response = await send(app, "POST", contract.ACTIVATE_ROUTE, headers=OWNER)
    assert (response.status_code, response.json()) == (
        202,
        {"requested_at": "2026-12-16T10:00:00+00:00", "pending_restart": True},
    )
    assert service.calls == [("activate", settings.agent_id, "owner")]
    named = await send(app, "POST", contract.ACTIVATE_ROUTE, headers=OWNER, json={"agent_id": "other"})
    assert named.status_code == 400 and len(service.calls) == 1


async def test_restart_is_200_with_the_new_cycle_for_the_cycle_and_version_shown() -> None:
    service = Service({"n": 2})
    app, settings, goals = _app(service)
    response = await send(app, "POST", RESTART, headers=OWNER, json={"n": 1, "version": 3})
    assert (response.status_code, response.json()) == (200, {"n": 2})
    assert service.calls == [("restart", settings.agent_id, str(goals.goal.id), 1, 3, "owner")]


@pytest.mark.parametrize(
    "body",
    [{}, {"n": 1}, {"n": "1", "version": 3}, {"n": 1, "version": 3, "actor": "x"}, {"n": 0, "version": 3}, []],
)
async def test_a_restart_body_other_than_n_and_version_is_400(body: Any) -> None:
    service = Service({"n": 2})
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", RESTART, headers=OWNER, json=body)
    assert response.status_code == 400 and service.calls == []


@pytest.mark.parametrize("outcome", ["sent", "not_sent"])
async def test_resolve_is_200_for_the_send_and_outcome_shown(outcome: str) -> None:
    service = Service({"dispatch_id": "d-1", "outcome": outcome})
    app, settings, goals = _app(service)
    response = await send(app, "POST", RESOLVE, headers=OWNER, json={"dispatch_id": "d-1", "outcome": outcome})
    assert (response.status_code, response.json()) == (200, {"dispatch_id": "d-1", "outcome": outcome})
    assert service.calls == [("resolve", settings.agent_id, str(goals.goal.id), "d-1", outcome, "owner")]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"dispatch_id": "d-1"},
        {"dispatch_id": "d-1", "outcome": "maybe"},
        {"dispatch_id": "", "outcome": "sent"},
        {"dispatch_id": 1, "outcome": "sent"},
        {"dispatch_id": "d" * 201, "outcome": "sent"},
        {"dispatch_id": "d-1", "outcome": "sent", "actor": "x"},
    ],
)
async def test_a_resolve_body_other_than_an_id_and_an_outcome_is_400(body: Any) -> None:
    service = Service({"dispatch_id": "d-1", "outcome": "sent"})
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", RESOLVE, headers=OWNER, json=body)
    assert response.status_code == 400 and service.calls == []


@pytest.mark.parametrize("path", [RESTART, RESOLVE])
async def test_a_change_of_an_unknown_goal_is_404(path: str) -> None:
    service = Service({"n": 2})
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", path.replace("G-0001", "G-0009"), headers=OWNER, json=BODIES[path])
    assert response.status_code == 404 and service.calls == []


async def test_restart_of_an_unknown_goal_is_404() -> None:
    service = Service({"n": 2})
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", "/goals/G-0009/review/restart", headers=OWNER, json={"n": 1, "version": 3})
    assert response.status_code == 404 and service.calls == []


@pytest.mark.parametrize(("code", "status"), [("stale", 409), ("ineligible", 409), ("not_available", 503)])
@pytest.mark.parametrize("path", [contract.ACTIVATE_ROUTE, RESTART, RESOLVE])
async def test_a_refusal_is_its_status_with_its_reason_and_code(path: str, code: str, status: int) -> None:
    app, _settings, _goals = _app(Service(ReviewActionRefused(code, "why not")))
    response = await send(app, "POST", path, headers=OWNER, json=BODIES.get(path, {}))
    assert (response.status_code, response.json()) == (status, {"error": "why not", "code": code})


@pytest.mark.parametrize("review", [None, DormantReviewService()], ids=["no-service", "dormant"])
@pytest.mark.parametrize("path", [contract.ACTIVATE_ROUTE, RESTART, RESOLVE])
async def test_without_a_gate_each_change_is_503(path: str, review: Any) -> None:
    app, _settings, _goals = _app(review)
    response = await send(app, "POST", path, headers=OWNER, json=BODIES.get(path, {}))
    assert response.status_code == 503 and response.json()["code"] == "not_available"


async def test_an_error_of_the_service_is_500_without_its_text() -> None:
    app, _settings, _goals = _app(Service(RuntimeError("secret detail")))
    response = await send(app, "POST", RESTART, headers=OWNER, json={"n": 1, "version": 3})
    assert response.status_code == 500 and "secret" not in response.text


BLOCKED_STATUS = {
    "enabled": True,
    "mode": "blocked",
    "requested_at": None,
    "pending_restart": False,
    "activated_at": None,
    "problem": None,
}
NOTHING = {"requested_at": None, "pending_restart": False, "activated_at": None, "problem": None}


@pytest.mark.parametrize(
    ("review", "answer"),
    [
        (None, BLOCKED_STATUS),
        (Service(RuntimeError("down")), BLOCKED_STATUS),
        (Service({"mode": "ready"}), BLOCKED_STATUS),  # a status without every field fails closed
        (Service({**NOTHING, "mode": "on"}), BLOCKED_STATUS),
        (DormantReviewService(), {**BLOCKED_STATUS, "mode": "dormant"}),
        (
            Service(
                {
                    "mode": "dormant",
                    "requested_at": "2026-12-16T10:00:00+00:00",
                    "pending_restart": True,
                    "activated_at": None,
                    "problem": None,
                }
            ),
            {**BLOCKED_STATUS, "mode": "dormant", "requested_at": "2026-12-16T10:00:00+00:00", "pending_restart": True},
        ),
        (
            Service(
                {
                    **NOTHING,
                    "mode": "ready",
                    "requested_at": "r" * 999,
                    "pending_restart": "yes",
                    "activated_at": "2026-12-17",
                    "problem": "only said when blocked",
                }
            ),
            {**BLOCKED_STATUS, "mode": "ready", "requested_at": clip("r" * 999, 120), "activated_at": "2026-12-17"},
        ),
        (
            Service({**NOTHING, "mode": "blocked", "problem": "<b>coverage</b> failed: " + "p" * 999}),
            {**BLOCKED_STATUS, "problem": clip("<b>coverage</b> failed: " + "p" * 999, REVIEW_TEXT_CHARS)},
        ),
    ],
    ids=["no-service", "error", "short", "other-mode", "dormant", "requested", "ready-bounded", "blocked-problem"],
)
async def test_the_status_is_the_services_bounded_or_blocked(review: Any, answer: dict) -> None:
    app, settings, _goals = _app(review)
    assert (await send(app, "GET", contract.STATUS_ROUTE)).status_code == 403
    response = await send(app, "GET", contract.STATUS_ROUTE, headers=OWNER)
    assert (response.status_code, response.json()) == (200, answer)
    if isinstance(review, Service):
        assert review.calls == [("status", settings.agent_id)]


async def test_with_goals_off_the_status_is_enabled_false_and_the_service_is_not_asked() -> None:
    service = Service(DormantReviewService())
    app, _settings, _goals = _app(service, goals=None)
    response = await send(app, "GET", contract.STATUS_ROUTE, headers=OWNER)
    assert (response.status_code, response.json()) == (200, {"enabled": False}) and service.calls == []


# ---- the goal's detail, on Postgres -------------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("review", "mode", "has_cycle"),
    [
        (None, "blocked", False),
        (Service(RuntimeError("down")), "blocked", False),
        (Service({"mode": "ready"}), "blocked", False),  # a view of another shape fails closed
        (DormantReviewService(), "dormant", False),
        (Service({**ready_view(), "mode": "blocked"}), "blocked", False),
        (Service(ready_view()), "ready", True),
    ],
    ids=["no-service", "error", "bad-shape", "dormant", "blocked-with-cycle", "ready"],
)
async def test_the_goal_detail_carries_the_review_field(db, review: Any, mode: str, has_cycle: bool) -> None:
    settings = settings_for(goals_enabled=True)
    store = GoalStore(db, settings.agent_id, settings)
    routes = build_goal_routes(database=db, settings=settings, goals=store, guard=OwnerGuard(settings), review=review)
    app = Starlette(routes=routes)
    goal = await active(store)
    response = await send(app, "GET", f"/goals/{goal.id}", headers=OWNER)
    assert response.status_code == 200, response.text
    field = response.json()["review"]
    assert field["mode"] == mode and (field["cycle"] is not None) is has_cycle
    if isinstance(review, Service):
        assert review.calls == [("view", settings.agent_id, str(goal.id))]
    # An action's answer carries it too.
    paused = await send(app, "POST", f"/goals/{goal.id}/pause", headers=OWNER)
    assert paused.status_code == 200 and paused.json()["review"]["mode"] == mode


def test_the_screen_reads_exactly_the_fields_the_route_sends() -> None:
    """``GoalReview`` and ``ReviewCycle`` of dashboard-app/src/lib/goals.ts against ``review_field``'s answer."""
    source = (Path(__file__).resolve().parents[1] / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8")

    def fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n?\}}", source, re.S).group(1)
        return set(re.findall(r"(?:^|[;\n{]|\s)\s*(\w+)\??:", re.sub(r"/\*.*?\*/", "", body, flags=re.S)))

    field = review_field(ready_view(uncertain=[uncertain_send()]), Settings(_env_file=None, agent_id="a"))
    assert set(field) == fields("GoalReview")
    assert set(field["cycle"]) == fields("ReviewCycle")
    assert set(field["cycle"]["checks"][0]) == fields("ReviewCheck")
    assert set(field["uncertain"][0]) == fields("UncertainSend")
