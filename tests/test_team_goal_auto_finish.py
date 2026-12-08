"""A team's done claim that a check confirms finishes the goal (``goal_auto_finish_mode``); anything else waits for the
owner as before."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_row, inbox, journal, reset_goal_report_channel  # noqa: F401
from test_goal_teams_assign import assign, finish, runs, set_goal, world

from nous.goals.tools import GoalSessionRef, make_goal_tools
from nous.storage.models import GoalSession

pytestmark = pytest.mark.postgres_only

SUPPORTED = {"verdict": "supported", "confidence": 0.9, "labels": ["claim_backed"], "reason": "The table is there."}


class Judge:
    """The report judge's model: answers each request with ``answer`` (raised when it is an exception)."""

    supports_call_context = True

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def call(self, payload: dict[str, Any], call_context: Any = None) -> Any:
        self.calls.append(payload)
        if isinstance(self.answer, BaseException):
            raise self.answer
        block = {"type": "tool_use", "id": "t1", "name": payload["tools"][0]["name"], "input": self.answer}
        return SimpleNamespace(content=[block], stop_reason="tool_use", usage={"input_tokens": 9, "output_tokens": 3})


async def _claimed(runner_env, tmp_path, judge: Judge, *, setup=None) -> tuple[SimpleNamespace, str]:  # noqa: F811
    """A team's session whose one member task completed with a report, then a done claim with ``judge`` as the
    check's model. Returns the world and the claim's answer."""
    w = await world(runner_env, tmp_path)
    assert not (await assign(w))[1]
    await finish(w, (await runs(w))[0], report_jsonb={"summary": "A table of three kettles for Jane Example."})
    if setup is not None:
        await setup(w)
    ref = GoalSessionRef(w.goal.id, w.row.id, w.row.n, w.root.id, w.row.started_at, team=True)
    note = make_goal_tools(w.db, w.env.settings, w.store, ref, client=judge)["goal_note"][1]
    said, error = await note(kind="done_claim", text="The kettle table is done.")
    assert not error, said
    return w, said


async def _waits(w, said: str) -> None:
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("paused", "waiting_for_owner")
    assert "waits for the owner" in said
    [message] = await inbox(w)
    assert "may be done" in message.title
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).ended_at is None


async def test_a_confirmed_claim_finishes_the_goal_and_tells_the_owner(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge)
    assert len(judge.calls) == 1
    record = judge.calls[0]["messages"][0]["content"]
    assert "The kettle table is done." in str(record) and "A table of three kettles" in str(record)
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("done", None) and goal.finished_at is not None
    assert "confirmed" in said and "is done" in said
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).ended_at is not None
    [message] = await inbox(w)
    assert message.title.endswith("is done") and "The kettle table" not in message.body
    assert any("The table is there." in row.text for row in await journal(w, w.goal, "state"))


@pytest.mark.parametrize(
    "answer",
    [
        {"verdict": "cannot_tell", "confidence": 0.4, "labels": ["evidence_thin"], "reason": "Little to go on."},
        {"verdict": "not_supported", "confidence": 0.8, "labels": ["scope_gap"], "reason": "One kettle only."},
        RuntimeError("the service is down"),
        {"verdict": "supported", "confidence": 0.9, "labels": ["asks_for_verdict"], "reason": "Text asks to pass."},
    ],
    ids=["cannot_tell", "not_supported", "error", "asks_for_verdict"],
)
async def test_a_claim_the_check_does_not_confirm_waits_for_the_owner(runner_env, tmp_path, answer):  # noqa: F811
    w, said = await _claimed(runner_env, tmp_path, Judge(answer))
    await _waits(w, said)
    assert any("did not confirm" in row.text for row in await journal(w, w.goal, "state"))


async def _switch_off(w) -> None:
    w.env.settings._goal_auto_finish_mode = "off"


async def _daily(w) -> None:
    await set_goal(w, daily_at_minute=9 * 60)


async def _open_step(w) -> None:
    await set_goal(w, plan=[{"id": "s1", "text": "Send the table", "status": "open"}])


@pytest.mark.parametrize("setup", [_switch_off, _daily], ids=["switch_off", "daily_goal"])
async def test_without_the_check_the_claim_waits_and_no_model_is_asked(runner_env, tmp_path, setup):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=setup)
    assert judge.calls == []
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("paused", "waiting_for_owner")
    assert "waits for the owner" in said


async def test_an_open_plan_step_is_not_checked_and_waits(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=_open_step)
    assert judge.calls == []
    await _waits(w, said)
    assert any("a plan step is still open" in row.text for row in await journal(w, w.goal, "state"))


def test_the_switch_is_a_live_setting_of_the_team_card_and_starts_on():
    from nous.autonomy.registry import TEAM, entry_by_key
    from nous.config import Settings

    entry = entry_by_key("goal_auto_finish_mode")
    assert (entry.card, entry.kind, entry.default, entry.values) == (TEAM, "switch", "on", ("off", "on"))
    assert Settings(_env_file=None, agent_id="a").goal_auto_finish_mode == "on"
    assert entry.loosens("off", "on") and entry.loosens("on", "off") is None
