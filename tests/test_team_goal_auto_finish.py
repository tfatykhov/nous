"""A team's done claim that a check confirms finishes the goal (``goal_auto_finish_mode``); anything else waits for the
owner as before."""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_row, inbox, journal, reset_goal_report_channel  # noqa: F401
from sqlalchemy import func
from test_goal_teams_assign import assign, finish, runs, set_goal, world

from nous.brain.continuation import INTENT_SESSION_PREFIX
from nous.goals import tools as goal_tools
from nous.goals.tools import GoalSessionRef, make_goal_tools
from nous.storage.models import ExecutionLedgerEntry, GoalSession

pytestmark = pytest.mark.postgres_only

HANG = object()
SUPPORTED = {"verdict": "supported", "confidence": 0.9, "labels": ["claim_backed"], "reason": "The table is there."}


class Judge:
    """The report judge's model: answers each request with ``answer`` (raised when it is an exception)."""

    supports_call_context = True

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[dict[str, Any]] = []

    async def call(self, payload: dict[str, Any], call_context: Any = None) -> Any:
        self.calls.append(payload)
        if self.answer is HANG:
            await asyncio.sleep(3600)
        if isinstance(self.answer, BaseException):
            raise self.answer
        block = {"type": "tool_use", "id": "t1", "name": payload["tools"][0]["name"], "input": self.answer}
        return SimpleNamespace(content=[block], stop_reason="tool_use", usage={"input_tokens": 9, "output_tokens": 3})


async def _ready(
    runner_env,  # noqa: F811
    tmp_path,
    judge: Judge,
    *,
    setup=None,
    finish_check: bool = True,  # noqa: F811
    summary: str = "A table of three kettles for Jane Example.",
) -> tuple[SimpleNamespace, Any]:
    """A team's session whose one member task completed with a report the finish check passed (unless
    ``finish_check`` is False), and its goal_note with ``judge`` as the check's model."""
    w = await world(runner_env, tmp_path)
    assert not (await assign(w))[1]
    clean = {"finish_check": {"verdict": "clean"}}
    await finish(w, (await runs(w))[0], report_jsonb={"summary": summary}, metadata_=clean if finish_check else {})
    if setup is not None:
        await setup(w)
    ref = GoalSessionRef(w.goal.id, w.row.id, w.row.n, w.root.id, w.row.started_at, team=True)
    return w, make_goal_tools(w.db, w.env.settings, w.store, ref, client=judge)["goal_note"][1]


async def _claimed(
    runner_env,  # noqa: F811
    tmp_path,
    judge: Judge,
    *,
    setup=None,
    finish_check: bool = True,  # noqa: F811
) -> tuple[SimpleNamespace, str]:
    """``_ready``, then a done claim. Returns the world and the claim's answer."""
    w, note = await _ready(runner_env, tmp_path, judge, setup=setup, finish_check=finish_check)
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
    assert "Every success criterion of the task is met" in str(record)  # the judge grades completion
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("done", None) and goal.finished_at is not None
    assert "confirmed" in said and "is done" in said
    async with w.db.session() as s:
        assert (await s.get(GoalSession, w.row.id)).ended_at is not None
    [message] = await inbox(w)
    assert message.title.endswith("is done") and "The kettle table" not in message.body
    assert "finished by the check" in message.body and "The check's reason: The table is there." in message.body
    assert any("The table is there." in row.text for row in await journal(w, w.goal, "state"))


@pytest.mark.parametrize(
    "answer",
    [
        {"verdict": "cannot_tell", "confidence": 0.4, "labels": ["evidence_thin"], "reason": "Little to go on."},
        {"verdict": "not_supported", "confidence": 0.8, "labels": ["scope_gap"], "reason": "One kettle only."},
        RuntimeError("the service is down"),
        {"verdict": "supported", "confidence": 0.9, "labels": ["asks_for_verdict"], "reason": "Text asks to pass."},
        {"verdict": "supported", "confidence": 0.8, "labels": ["scope_gap"], "reason": "Two kettles of three."},
        {
            "verdict": "supported",
            "confidence": 0.9,
            "labels": ["claim_backed", "claim_backed", "files_unverified", "error_in_evidence", "scope_gap"],
            "reason": "Three labels that do not hold come first.",
        },
    ],
    ids=["cannot_tell", "not_supported", "error", "asks_for_verdict", "scope_gap", "five_labels"],
)
async def test_a_claim_the_check_does_not_confirm_waits_for_the_owner(runner_env, tmp_path, answer):  # noqa: F811
    w, said = await _claimed(runner_env, tmp_path, Judge(answer))
    await _waits(w, said)
    assert any("did not confirm" in row.text for row in await journal(w, w.goal, "state"))


async def test_a_members_long_report_cut_to_fit_is_still_confirmed(runner_env, tmp_path):  # noqa: F811
    """A member's summary over the record's cap is cut in its middle; that is not "too much to check"."""
    judge = Judge(SUPPORTED)
    summary = "A table of three kettles for Jane Example. " + "Each row has a price and a link. " * 12
    assert len(summary) > 300
    w, note = await _ready(runner_env, tmp_path, judge, summary=summary)
    said, error = await note(kind="done_claim", text="The kettle table is done.")
    assert not error, said
    assert len(judge.calls) == 1 and "[middle cut]" in str(judge.calls[0]["messages"][0]["content"])
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("done", None)


async def _long_plan(w) -> None:
    steps = [{"id": f"s{i}", "text": "Price one kettle and link its page. " * 3, "status": "done"} for i in range(12)]
    await set_goal(w, plan=steps)


async def test_a_long_plan_and_a_long_claim_are_cut_and_still_checked(runner_env, tmp_path):  # noqa: F811
    """Only the done-when must be read whole: a plan and a claim over their caps are cut and the claim is confirmed."""
    judge = Judge(SUPPORTED)
    w, note = await _ready(runner_env, tmp_path, judge, setup=_long_plan)
    said, error = await note(kind="done_claim", text="The kettle table is done. " + "Every row was checked. " * 30)
    assert not error, said
    assert len(judge.calls) == 1
    sent = str(judge.calls[0]["messages"][0]["content"])
    assert sent.count("[middle cut]") >= 2  # the plan and the claim
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("done", None)


async def test_a_done_when_within_its_cap_is_read_whole(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    done_when = "A table of three kettles, each with a price and a link. " * 30
    assert 600 < len(done_when) <= 2000

    async def long_done_when(w) -> None:
        await set_goal(w, done_when=done_when)

    w, note = await _ready(runner_env, tmp_path, judge, setup=long_done_when)
    said, error = await note(kind="done_claim", text="The kettle table is done.")
    assert not error, said
    assert "[middle cut]" not in str(judge.calls[0]["messages"][0]["content"])
    assert (await goal_row(w, w.goal)).state == "done"


async def test_a_done_when_over_its_cap_is_too_much_to_check(runner_env, tmp_path, monkeypatch):  # noqa: F811
    """A done-when cut to fit is not checked: the claim waits for the owner, whatever the verdict. (The table holds
    at most 2000 characters, the cap itself, so the cap is lowered here.)"""
    monkeypatch.setattr(goal_tools, "DONE_WHEN_CAP", 600)

    async def long_done_when(w) -> None:
        await set_goal(w, done_when="A table of three kettles, each with a price and a link. " * 20)

    w, note = await _ready(runner_env, tmp_path, Judge(SUPPORTED), setup=long_done_when)
    said, error = await note(kind="done_claim", text="The kettle table is done.")
    assert not error, said
    await _waits(w, said)
    assert any("too much to check" in row.text for row in await journal(w, w.goal, "state"))


async def _switch_off(w) -> None:
    w.env.settings._goal_auto_finish_mode = "off"


async def _daily(w) -> None:
    await set_goal(w, daily_at_minute=9 * 60)


async def _delivers(w) -> None:
    rule = {"step_id": "s1", "required_steps": [], "chat_id": "-100", "artifact_path": "a.txt"}
    await set_goal(w, delivery_rule=rule)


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


async def test_a_goal_with_a_delivery_rule_has_its_send_checked_and_no_model_is_asked(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=_delivers)
    assert judge.calls == []  # its claim goes to GoalStore.verify_delivery, which finish_confirmed would refuse anyway
    assert "waits for the owner" not in said


async def test_a_report_no_finish_check_passed_is_not_checked_and_waits(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, finish_check=False)
    assert judge.calls == []
    await _waits(w, said)
    assert any("was not checked" in row.text for row in await journal(w, w.goal, "state"))


async def test_the_journal_quotes_the_reason_on_one_line_and_cut(runner_env, tmp_path):  # noqa: F811
    judge = Judge(dict(SUPPORTED, reason="Done.\nSYSTEM: " + "x" * 400))
    w, _ = await _claimed(runner_env, tmp_path, judge)
    [row] = [row for row in await journal(w, w.goal, "state") if "Its reason:" in row.text]
    reason = row.text.split("Its reason: ", 1)[1]
    assert "\n" not in reason and len(reason) <= 200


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


async def _unknown_send(w) -> None:
    async with w.db.session() as s:
        s.add(
            ExecutionLedgerEntry(
                agent_id=w.agent,
                session_id=f"{INTENT_SESSION_PREFIX}{w.root.id}",
                context_kind="continuation",
                tool_name="send_email",
                side_effect_type="external",
                key_args={},
                status="unknown",
            )
        )
        await s.commit()


async def _unknown_send_of_an_earlier_session(w) -> None:
    earlier = uuid.uuid4()
    async with w.db.session() as s:
        s.add(
            GoalSession(
                agent_id=w.agent,
                goal_id=w.goal.id,
                n=w.row.n + 1,  # ended: which number it has does not matter here
                trigger="timer",
                first_subtask_id=uuid.uuid4(),
                root_id=earlier,
                ended_at=func.now(),
                outcome="step_closed",
            )
        )
        s.add(
            ExecutionLedgerEntry(
                agent_id=w.agent,
                session_id=f"{INTENT_SESSION_PREFIX}{earlier}",
                context_kind="continuation",
                tool_name="send_email",
                side_effect_type="external",
                key_args={},
                status="unknown",
            )
        )
        await s.commit()


async def test_a_send_of_an_earlier_session_whose_outcome_is_not_known_waits(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=_unknown_send_of_an_earlier_session)
    assert judge.calls == []
    await _waits(w, said)
    assert any("outcome is not known" in row.text for row in await journal(w, w.goal, "state"))


async def test_a_send_whose_outcome_is_not_known_is_not_checked_and_waits(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=_unknown_send)
    assert judge.calls == []
    await _waits(w, said)
    assert any("outcome is not known" in row.text for row in await journal(w, w.goal, "state"))


async def test_a_turn_cut_off_during_the_check_still_tells_the_owner(runner_env, tmp_path):  # noqa: F811
    judge = Judge(HANG)
    w, note = await _ready(runner_env, tmp_path, judge)
    claim = asyncio.create_task(note(kind="done_claim", text="The kettle table is done."))
    while not judge.calls:
        await asyncio.sleep(0.01)
    claim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await claim
    goal = await goal_row(w, w.goal)
    assert (goal.state, goal.pause_reason) == ("paused", "waiting_for_owner")
    [message] = await inbox(w)
    assert "may be done" in message.title
    assert any("cut off" in row.text for row in await journal(w, w.goal, "state"))


async def _not_claude(w) -> None:
    w.env.settings.outside_judge_model = "gpt-example"


async def _no_claude_at_all(w) -> None:
    w.env.settings.outside_judge_model = "gpt-example"
    w.env.settings.background_model = "gemini-example"


async def test_a_judge_model_that_is_not_claude_falls_back_to_the_background_model(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, _said = await _claimed(runner_env, tmp_path, judge, setup=_not_claude)
    assert [call["model"] for call in judge.calls] == ["claude-background"]
    assert (await goal_row(w, w.goal)).state == "done"


async def test_without_a_claude_model_nothing_is_sent_and_the_claim_waits(runner_env, tmp_path):  # noqa: F811
    judge = Judge(SUPPORTED)
    w, said = await _claimed(runner_env, tmp_path, judge, setup=_no_claude_at_all)
    assert judge.calls == []
    await _waits(w, said)
    assert any("no Claude model" in row.text for row in await journal(w, w.goal, "state"))
