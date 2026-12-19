"""The team review's owner side (PR C): the two Team settings, the goal's ``review`` field and the owner's restart
route, built against ``nous/goals/review_contract.py`` and its fixtures. The service is a stand-in: D builds it."""

from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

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
    review_field,
)
from nous.api.owner_guard import OwnerGuard
from nous.autonomy.registry import TEAM, entry_by_key
from nous.config import Settings
from nous.goals import review_contract as contract
from nous.goals.review_contract import ReviewActionRefused
from nous.goals.store import GoalStore
from tests.review_contract_fixtures import held_cycle, phase_cycles, review_view

RESTART = "/goals/G-0001/review/restart"
BODY = {"n": 1, "version": 3}


# ---- the settings -------------------------------------------------------------------------------------------------


def test_the_two_settings_are_team_entries_with_the_contracts_names_and_defaults() -> None:
    settings = Settings(_env_file=None, agent_id="a")
    enabled, model = entry_by_key(contract.ENABLED_SETTING), entry_by_key(contract.MODEL_SETTING)
    assert (enabled.card, model.card) == (TEAM, TEAM)
    assert enabled.default is True is settings.goal_review_enabled is contract.ENABLED_DEFAULT
    assert model.default == "auto" == settings.goal_review_model == contract.MODEL_DEFAULT
    assert "marked done" in enabled.label and "marked done" in enabled.description
    # Entries: no environment variable sets them.
    assert {contract.ENABLED_SETTING, contract.MODEL_SETTING}.isdisjoint(Settings.model_fields)


def test_what_each_takes_and_what_asks_to_be_confirmed() -> None:
    enabled, model = entry_by_key(contract.ENABLED_SETTING), entry_by_key(contract.MODEL_SETTING)
    assert [enabled.check(v) for v in (True, False)] == [None, None]
    assert all(enabled.check(v) for v in ("on", "off", 1, 0, None, "true"))
    assert [model.check(v) for v in ("auto", "claude-sonnet-5-5")] == [None, None]
    assert all(model.check(v) for v in ("", "Auto", "gpt-9", None, 5, ["auto"], "claude-" + "x" * 80))
    assert "marked done" in enabled.loosens(True, False)  # turning review off is confirmed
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


@pytest.mark.parametrize(
    "view",
    [
        None,
        {},
        "view",
        {"enabled": True, "model": "auto"},  # no cycle field
        {**review_view(), "cycle": {**held_cycle(), "phase": "blocked"}},  # a phase the contract does not name
        {**review_view(), "cycle": {"n": 1, "phase": "held"}},  # a cycle without every field
    ],
    ids=["none", "empty", "text", "short", "unknown-phase", "short-cycle"],
)
def test_no_view_or_one_of_another_shape_is_no_review(view: Any) -> None:
    assert review_field(view) is None


@pytest.mark.parametrize(
    ("view", "reason"),
    [
        (None, "the view is a NoneType"),
        ({"enabled": True}, "the view has no cycle, model"),
        ({**review_view(), "cycle": "secret text"}, "the cycle is a str"),
        (
            {**review_view(), "cycle": {"n": 1, "phase": "held", "findings": ["secret text"]}},
            "the cycle has no can_restart",
        ),
        ({**review_view(), "cycle": {**held_cycle(), "phase": "secret text"}}, "unknown cycle phase"),
        ({**review_view(), "cycle": {**held_cycle(), "phase": {"x": "secret text"}}}, "unknown cycle phase"),
    ],
    ids=["none", "short", "cycle-text", "short-cycle", "unknown-phase", "unknown-phase-object"],
)
def test_a_dropped_view_is_logged_once_with_the_goal_and_the_reason_not_its_text(
    view: Any, reason: str, caplog
) -> None:
    findings = ["secret text"]
    with caplog.at_level(logging.WARNING, logger="nous.api.goal_routes"):
        assert review_field(view, "goal-1") is None
    [record] = caplog.records
    message = record.getMessage()
    assert "goal-1" in message and reason in message and findings[0] not in message
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="nous.api.goal_routes"):
        assert review_field(review_view(), "goal-1") is not None
    assert caplog.records == []


def test_the_view_is_the_live_policy_and_the_cycle_with_its_phase() -> None:
    assert review_field({**review_view(), "cycle": None, "enabled": False}) == {
        "enabled": False,
        "model": "auto",
        "cycle": None,
    }


@pytest.mark.parametrize("name", list(phase_cycles()))
def test_each_valid_cycle_is_sent_as_it_is(name: str) -> None:
    cycle = phase_cycles()[name]
    shown = review_field(review_view(cycle))["cycle"]
    assert shown == {
        **cycle, "findings_total": len(cycle["findings"]), "notes_total": len(cycle["notes"]),
        "checks_total": len(cycle["checks"]),
    }


def _bad(cycle: str = "held-two-failed", **change: Any) -> Any:
    return review_view({**phase_cycles()[cycle], **change})


@pytest.mark.parametrize(
    ("view", "reason"),
    [
        (_bad("passed", can_restart=True), "only a held cycle of a one-off goal can restart"),
        (_bad("held-unresolved", sched_date="2026-12-16"), "only a held cycle of a one-off goal can restart"),
        (_bad(n=True), "n is not a whole number"),
        (_bad(n=0), "n is not a whole number"),
        (_bad(version=1.8), "version is not a whole number"),
        (_bad(version="3"), "version is not a whole number"),
        (_bad(generation=-1), "generation is not a whole number"),
        (_bad(round=8), "round is not 0, 1 or 2"),
        (_bad(round=False), "round is not 0, 1 or 2"),
        ({**review_view(), "enabled": "yes"}, "enabled is not true or false"),
        ({**review_view(), "model": ""}, "model is not a name"),
        ({**review_view(), "model": 5}, "model is not a name"),
        (_bad(findings="abc"), "findings is not a list of texts"),
        (_bad(findings=["ok", 5]), "findings is not a list of texts"),
        (_bad(checks=[{"id": "c1", "result": "bogus", "refs": []}]), "checks is not a list of checks"),
        (_bad(checks=[{"id": "c1", "result": "pass", "refs": "abc"}]), "checks is not a list of checks"),
        (_bad(checks=[{"id": 1, "result": "pass", "refs": []}]), "checks is not a list of checks"),
        (_bad(checks=[{"id": "c1", "result": "pass"}]), "checks is not a list of checks"),
        (_bad(sched_date="16/12/2026"), "sched_date is not an ISO date"),
        (_bad(sched_date="2026-12-16T00:00:00"), "sched_date is not an ISO date"),
        (_bad(sched_date="2026-02-30"), "sched_date is not an ISO date"),
        (_bad(can_restart="true"), "can_restart is not true or false"),
        (_bad(held_reason="inconclusive"), "held_reason does not match its phase held"),
        (_bad(held_reason=None), "held_reason does not match its phase held"),
        (_bad("passed", held_reason="unresolved"), "held_reason does not match its phase passed"),
        (_bad("ready", held_reason="bogus"), "held_reason does not match its phase ready"),
        (_bad(round=1), "round is 2 exactly when it is held after two failed reviews"),
        (_bad("held-unresolved", round=2), "round is 2 exactly when it is held after two failed reviews"),
        (_bad("findings", round=0), "has failed one review"),
        (_bad("ready", generation=0), "phase ready has a candidate"),
        (_bad("passed", generation=0), "phase passed has a candidate"),
    ],
)
def test_a_view_the_contract_does_not_allow_is_no_review(view: Any, reason: str, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="nous.api.goal_routes"):
        assert review_field(view, "goal-1") is None
    [record] = caplog.records
    assert reason in record.getMessage()


def test_the_reviewers_text_is_bounded_in_number_and_length() -> None:
    cycle = held_cycle()
    cycle["notes"] = ["y" * 5000] * 100
    cycle["findings"] = ["x" * 5000] * 100
    cycle["checks"] = [{"id": "c" * 999, "result": "fail", "refs": ["r" * 999] * 50}] * 100
    shown = review_field(review_view(cycle))["cycle"]
    assert len(shown["notes"]) == REVIEW_FINDINGS_SHOWN and shown["notes_total"] == 100
    assert len(shown["findings"]) == REVIEW_FINDINGS_SHOWN and shown["findings_total"] == 100
    assert len(shown["checks"]) == REVIEW_CHECKS_SHOWN and shown["checks_total"] == 100
    assert max(len(text) for text in shown["findings"]) == REVIEW_TEXT_CHARS
    assert shown["checks"][0]["result"] == "fail" and len(shown["checks"][0]["refs"]) == 10
    assert max(len(ref) for check in shown["checks"] for ref in check["refs"] + [check["id"]]) == 120


# ---- the restart route, with stand-ins ----------------------------------------------------------------------------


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


async def test_restart_needs_the_owners_secret_and_answers_goals_off() -> None:
    service = Service()
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", RESTART, json=BODY)
    assert (response.status_code, response.json()) == (403, FORBIDDEN)
    off, _s, _g = _app(service, goals=None)
    response = await send(off, "POST", RESTART, headers=OWNER, json=BODY)
    assert (response.status_code, response.json()) == (503, GOALS_OFF)
    assert service.calls == []


async def test_restart_is_200_with_the_new_cycle_for_the_cycle_and_version_shown() -> None:
    service = Service({"n": 2})
    app, settings, goals = _app(service)
    response = await send(app, "POST", RESTART, headers=OWNER, json=BODY)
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


async def test_restart_of_an_unknown_goal_is_404() -> None:
    service = Service({"n": 2})
    app, _settings, _goals = _app(service)
    response = await send(app, "POST", "/goals/G-0009/review/restart", headers=OWNER, json=BODY)
    assert response.status_code == 404 and service.calls == []


@pytest.mark.parametrize(("code", "status"), [("stale", 409), ("ineligible", 409), ("not_available", 503)])
async def test_a_refusal_is_its_status_with_its_reason_and_code(code: str, status: int) -> None:
    app, _settings, _goals = _app(Service(ReviewActionRefused(code, "why not")))
    response = await send(app, "POST", RESTART, headers=OWNER, json=BODY)
    assert (response.status_code, response.json()) == (status, {"error": "why not", "code": code})


async def test_without_a_service_restart_is_503() -> None:
    app, _settings, _goals = _app(None)
    response = await send(app, "POST", RESTART, headers=OWNER, json=BODY)
    assert response.status_code == 503 and response.json()["code"] == "not_available"


async def test_an_error_of_the_service_is_500_without_its_text() -> None:
    app, _settings, _goals = _app(Service(RuntimeError("secret detail")))
    response = await send(app, "POST", RESTART, headers=OWNER, json=BODY)
    assert response.status_code == 500 and "secret" not in response.text


# ---- the goal's detail, on Postgres -------------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("review", "has_review", "has_cycle"),
    [
        (None, False, False),
        (Service(RuntimeError("down")), False, False),
        (Service({"mode": "ready"}), False, False),  # a view of another shape is no review
        (Service({**review_view(), "cycle": None}), True, False),
        (Service(review_view()), True, True),
    ],
    ids=["no-service", "error", "bad-shape", "no-cycle", "cycle"],
)
async def test_the_goal_detail_carries_the_review_field(
    db, caplog, review: Any, has_review: bool, has_cycle: bool
) -> None:
    caplog.set_level(logging.WARNING, logger="nous.api.goal_routes")
    settings = settings_for(goals_enabled=True)
    store = GoalStore(db, settings.agent_id, settings)
    routes = build_goal_routes(database=db, settings=settings, goals=store, guard=OwnerGuard(settings), review=review)
    app = Starlette(routes=routes)
    goal = await active(store)
    response = await send(app, "GET", f"/goals/{goal.id}", headers=OWNER)
    assert response.status_code == 200, response.text
    field = response.json()["review"]
    warned = [
        r.getMessage() for r in caplog.records if r.name == "nous.api.goal_routes" and r.levelno == logging.WARNING
    ]
    if isinstance(review, Service) and not has_review:  # a view that raised or had another shape: one line, no text
        assert len(warned) == 1 and str(goal.id) in warned[0] and "down" not in warned[0], warned
        assert ("RuntimeError" in warned[0]) is isinstance(review.result, Exception)
    else:
        assert warned == []
    assert (field is not None) is has_review and (has_review and field["cycle"] is not None) is has_cycle
    if isinstance(review, Service):
        assert review.calls == [("view", settings.agent_id, str(goal.id))]
    # An action's answer carries it too.
    paused = await send(app, "POST", f"/goals/{goal.id}/pause", headers=OWNER)
    assert paused.status_code == 200 and paused.json()["review"] == field


def test_the_screen_reads_exactly_the_fields_the_route_sends() -> None:
    """``GoalReview`` and ``ReviewCycle`` of dashboard-app/src/lib/goals.ts against ``review_field``'s answer."""
    source = (Path(__file__).resolve().parents[1] / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8")

    def fields(name: str) -> set[str]:
        body = re.search(rf"export interface {name} \{{(.*?)\n?\}}", source, re.S).group(1)
        return set(re.findall(r"(?:^|[;\n{]|\s)\s*(\w+)\??:", re.sub(r"/\*.*?\*/", "", body, flags=re.S)))

    field = review_field(review_view())
    assert set(field) == fields("GoalReview")
    assert set(field["cycle"]) == fields("ReviewCycle")
    assert set(field["cycle"]["checks"][0]) == fields("ReviewCheck")
    phases = re.search(r"export type ReviewPhase = ([^;]+);", source).group(1)
    assert re.findall(r"'(\w+)'", phases) == ["building", "ready", "reviewing", "findings", "passed", "held"]
    reasons = re.search(r"export type HeldReason = ([^;]+);", source).group(1)
    assert tuple(re.findall(r"'(\w+)'", reasons)) == get_args(contract.HeldReason)
