"""A team's task the check stopped twice is asked about once: the harness stages the request, the owner's yes starts
that task once and exactly as it was checked, and nothing else does."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from f099_support import env_factory, inbox_rows, make_child, runner_env, use  # noqa: F401
from goals_support import first_result, reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_teams_assign import (
    CLEAN,
    FOUND,
    OUT,
    WHY,
    Client,
    assign,
    checks,
    end_session,
    rows,
    runs,
    set_goal,
    tools,
    world,
)
from test_goal_teams_carrier import DROP
from test_goal_tool_grants_boot import GRANTS

from nous import main, team_task
from nous.a2ui.builders.intention_cards import intention_proposal
from nous.api import tool_classes
from nous.autonomy import tool_guard
from nous.autonomy.tool_guard import ToolGuard
from nous.brain import continuation
from nous.goals import team_log, team_view, team_work
from nous.goals.awaiting import waiting_items
from nous.goals.team_work import clear_quotes, task_loader
from nous.handlers.continuation_publisher import OwnerPublisher, proposal_keyboard, render_proposal_html
from nous.handlers.subtask_executor import execute_hardened
from nous.heart.schemas import CensorInput, ProcedureInput
from nous.storage.models import Intention, IntentionProposal, ResultInbox, TeamCheck, TeamMessage, TeamTask

pytestmark = pytest.mark.postgres_only

ROOT = Path(__file__).resolve().parents[1]
SKILLS = "Read a skill, as a team member"  # every member's read_skill
ASK = use("resolve_intention", decision="ask", note="Shall task 1 start?", progress=False, confidence=0.7)
GO_ON = use("resolve_intention", decision="continue", note="Next.", progress=True, confidence=0.7)
REPORT = use("submit_final_report", summary="Kettle A costs 12 units, Kettle B 14 units. " * 2, confidence=0.8)
TWICE = ([use("task_assign", **OUT)], [use("task_assign", **OUT, task=1, justify="It needs the size.")])


async def proposals(w) -> list[IntentionProposal]:
    async with w.db.session() as s:
        query = select(IntentionProposal).where(IntentionProposal.agent_id == w.agent)
        return list((await s.execute(query.order_by(IntentionProposal.created_at))).scalars())


async def turn(w, client=None):
    """One decision turn of the session, its checks answered by ``client``."""
    w.chain._api_client = client or Client(FOUND)
    w.cont.set_team_start(w.chain.start_task)
    if not w.model.calls:
        await first_result(w, w.root)
    async with w.db.session() as s:  # claimable now, whichever of the two clocks is ahead
        mine = (Intention.agent_id == w.agent, Intention.state == "result_ready")
        await s.execute(update(Intention).where(*mine).values(result_at=datetime.now(UTC) - timedelta(seconds=30)))
        await s.commit()
    return await w.cont.run_arrival(w.root.id)


async def asked(runner_env, tmp_path, *more, inputs=(), ask=ASK, **settings):  # noqa: F811
    """A world whose owner is asked about task 1."""
    steps = TWICE
    if inputs:
        steps = tuple([use("task_assign", **{**step[0]["input"], "inputs": list(inputs)})] for step in TWICE)
    w = await world(runner_env, tmp_path, *steps, [ask], *more, **settings)
    w.env.settings._team_shareable_folders = ("notes",)  # an online task is given files of a listed folder only
    for name in inputs:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(f"the text of {name}")
    assert await turn(w) is not None
    [proposal] = await proposals(w)
    assert proposal.state == "pending"
    return w, proposal


def task_run(found) -> uuid.UUID:
    [run] = found
    return run.id


async def yes(w, proposal):
    return await w.cont.decide_proposal(proposal.id, approve=True, actor="owner")


# ---- the question --------------------------------------------------------------------------------------------------


async def test_a_task_stopped_twice_is_asked_about_and_waits(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    [task] = await rows(w)
    assert (task.not_started, task.run_id) == ("found_twice", None) and await runs(w) == []
    assert (proposal.tool, proposal.root_id) == ("task_assign", w.root.id)
    assert proposal.arguments == {
        "task": 1,
        "title": task.title,
        "member": task.member,
        "may_use": [SKILLS, "Read a web page", "Search the web"],
        "found": 1,
        "text_hash": task.text_hash,
    }
    assert proposal.rationale == "[money] 'the size of the kettle': The task needs no size."
    [row] = [r for r in await inbox_rows(w.env) if r.msg_type == "PROPOSAL"]
    assert row.proposal_id == proposal.id and "Start a task the check stopped twice?" in row.body
    said = str(w.model.calls[2]["messages"][-1])
    assert "The owner is asked whether to start task 1 as it is: end this step with decision=" in said


async def test_the_screen_says_that_the_task_waits_for_the_owner_until_the_answer(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)

    async def shown() -> tuple:
        async with w.db.session() as s:
            goal = await w.store.get(w.goal.id)
            [task] = (await team_view.read_team(s, w.agent, goal, settings=w.env.settings))["tasks"]
        return task["not_started"], task["asked"]

    assert await shown() == ("found_twice", True)
    await w.cont.decide_proposal(proposal.id, approve=False, actor="owner")
    assert await shown() == ("found_twice", False)


async def test_the_step_then_ends_with_ask_and_nothing_else(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, *TWICE, [GO_ON], [ASK])
    assert await turn(w) is not None
    assert "must end with decision='ask'" in str(w.model.calls[3]["messages"][-1])
    assert [p.state for p in await proposals(w)] == ["pending"]


async def test_a_task_stopped_once_is_not_asked_about(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, TWICE[0], [DROP])
    assert await turn(w) is not None
    assert await proposals(w) == [] and [t.not_started for t in await rows(w)] == ["found"]


async def test_it_is_asked_once(runner_env, tmp_path):  # noqa: F811
    again = [use("task_assign", **OUT, task=1, justify="Please.")]
    w, proposal = await asked(runner_env, tmp_path, [use("team_status")], again, [DROP])
    await w.cont.decide_proposal(proposal.id, approve=False, actor="owner")
    assert await turn(w) is not None
    assert [(p.id, p.state) for p in await proposals(w)] == [(proposal.id, "rejected")]


async def test_two_tasks_with_the_same_text_are_two_questions(runner_env, tmp_path):  # noqa: F811
    more = [use("task_assign", **OUT)], [use("task_assign", **OUT, task=2)]
    w, proposal = await asked(runner_env, tmp_path, *more, [ASK])
    await w.cont.decide_proposal(proposal.id, approve=False, actor="owner")
    assert await turn(w) is not None
    first, second = await proposals(w)
    assert (second.arguments["task"], second.state) == (2, "pending")
    assert first.arguments["text_hash"] == second.arguments["text_hash"]


async def test_a_step_that_failed_after_it_asked_asks_again(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, *TWICE, RuntimeError("cut off"), [use("task_assign", **OUT)], [ASK])
    assert await turn(w) is None
    [lost] = await proposals(w)
    assert (lost.state, lost.arrival_id) == ("expired", None)
    w.cont._cooldown.clear()
    assert await turn(w) is not None
    assert [p.state for p in await proposals(w)] == ["expired", "pending"]
    assert len(await rows(w)) == 1 and len(await checks(w)) == 2  # nothing was checked again


async def test_with_nobody_to_ask_nothing_is_staged_and_the_answer_is_as_before(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on)
    text, is_error = await assign(w, OUT, on=on, task=1)
    assert not is_error and "The owner is asked" not in text and await proposals(w) == []


async def test_a_request_that_could_not_be_made_changes_no_answer_and_is_tried_at_the_next_call(
    runner_env,  # noqa: F811
    tmp_path,
    caplog,
):
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    seen, fails = [], [continuation.ProposalRefused("too many"), RuntimeError("the size of the kettle")]

    async def ask_owner(arguments, why):
        if fails:
            raise fails.pop(0)
        seen.append((arguments, why))

    on.ask_owner = ask_owner
    await assign(w, OUT, on=on)
    text, is_error = await assign(w, OUT, on=on, task=1)
    assert not is_error and "Task 1 was not started" in text and "The owner is asked" not in text
    text, is_error = await on.team_status()
    assert not is_error and "The owner is asked" not in text and "the size of the kettle" not in caplog.text
    assert "The owner is asked whether to start task 1" in (await on.team_status())[0]
    assert "The owner is asked" not in (await on.team_status())[0]
    assert len(seen) == 1 and seen[0][0]["task"] == 1


async def test_each_question_says_what_was_found_in_its_own_task(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    for n, quote in ((1, "the size of the kettle"), (2, "Tool A costs")):
        on = tools(w, arrival_n=n, client=Client({"details": [{"quote": quote, "kind": "money", "why": WHY}]}))
        await assign(w, OUT, on=on, title=f"Find {n}")
        await assign(w, OUT, on=on, title=f"Find {n}", task=n)
    why = []

    async def ask_owner(_arguments, text):
        why.append(text)

    on.ask_owner = ask_owner
    await on.team_status()
    assert why == [f"[money] 'the size of the kettle': {WHY}", f"[money] 'Tool A costs': {WHY}"]


async def test_what_was_found_is_cut_to_what_a_request_holds_and_said_when_it_is_gone(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    why = []

    async def ask_owner(_arguments, text):
        why.append(text)

    await assign(w, OUT, on=on)
    await assign(w, OUT, on=on, task=1)
    async with w.db.session() as s:
        await s.execute(update(TeamMessage).where(TeamMessage.agent_id == w.agent).values(body="Quote ‮ " * 500))
        await s.commit()
    on.ask_owner = ask_owner
    await on.team_status()
    assert len(why[0]) <= continuation.PROPOSAL_RATIONALE_MAX_CHARS and "‮" not in why[0]
    async with w.db.session() as s:
        await s.execute(update(TeamMessage).where(TeamMessage.agent_id == w.agent).values(body=""))
        await s.commit()
    on._asked_about.clear()
    await on.team_status()
    assert why[1] == "What it found is not kept."


# ---- the yes -------------------------------------------------------------------------------------------------------


async def test_a_yes_starts_exactly_that_text_once(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path, [REPORT], inputs=["notes/notes.md"])
    [before] = await rows(w)
    outcomes = await asyncio.gather(*(yes(w, proposal) for _ in range(4)))
    assert {o.refusal for o in outcomes} == {None}
    [kept] = await proposals(w)
    assert kept.state == "executed" and "Task 1 was given to Researcher 1" in kept.result
    [task], [run] = await rows(w), await runs(w)
    assert (task.run_id, task.not_started, task.check_rounds) == (run.id, None, 2)
    for name in ("brief", "title", "done_when", "member", "tools", "inputs", "model", "text_hash", "rounds"):
        assert getattr(task, name) == getattr(before, name), name
    assert len(await checks(w)) == 2  # it is not checked again
    async with w.db.session() as s:
        made = (await s.execute(select(Intention).where(Intention.source_id == str(run.id)))).scalar_one()
    assert (made.parent_id, made.root_id, made.authority) == (proposal.intention_id, w.root.id, "internal_only")
    again = await yes(w, proposal)
    assert again.changed is False and len(await runs(w)) == 1
    team_task.set_task_loader(task_loader(w.db, w.agent))
    try:
        _text, result = await execute_hardened(
            run, "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
    finally:
        team_task.set_task_loader(None)
    assert result.ok and "| the text of notes/notes.md" in str(w.model.calls[-1])


async def test_the_step_after_the_yes_is_told_and_goes_on(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path, [GO_ON])
    await yes(w, proposal)
    assert await turn(w) is not None
    assert "and it ran. Its result" in str(w.model.calls[-1]["messages"]) and "Task 1 was given to" in str(
        w.model.calls[-1]["messages"]
    )


async def test_a_no_starts_nothing(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    await w.cont.decide_proposal(proposal.id, approve=False, actor="owner")
    assert [p.state for p in await proposals(w)] == ["rejected"] and await runs(w) == []
    assert (await yes(w, proposal)).refusal is not None and await runs(w) == []


async def _file(w, tmp_path):
    (tmp_path / "notes" / "notes.md").write_text("another text")


async def _file_gone(w, tmp_path):
    (tmp_path / "notes" / "notes.md").unlink()


async def _goal(w, tmp_path):
    await set_goal(w, done_when="Something else")


async def _brief(w, tmp_path):
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.agent_id == w.agent).values(brief="Another brief"))
        await s.commit()


async def _ended(w, tmp_path):
    await end_session(w)


async def _stop(w, tmp_path):
    await set_goal(w, pending_request="stop", pending_request_at=datetime.now(UTC))


async def _done(w, tmp_path):
    await set_goal(w, state="failed", finished_at=datetime.now(UTC))


async def _rounds(w, tmp_path):
    await set_goal(w, planning_rounds=2)


async def _budget(w, tmp_path):
    await set_goal(w, session_budget=310_000)  # the task retains its assigned 300,000 cap


async def _roles_off(w, tmp_path):
    w.env.settings._worker_options_mode = "off"


async def _model(w, tmp_path):
    w.env.settings._worker_models = ("claude-other",)


async def _unlisted(w, tmp_path):
    w.env.settings._team_shareable_folders = ()  # the owner took the input's folder off the list


async def _refuses(w, tmp_path):
    await w.env.heart.add_censor(CensorInput(trigger_pattern="kettle", reason="no kettles", action="refuse"))


@pytest.mark.parametrize(
    ("change", "words"),
    [
        (_file, "changed since it was checked"),
        (_unlisted, "ask the owner to list its folder on the Team tab"),
        (_file_gone, "cannot be used"),
        (_goal, "changed since it was checked"),
        (_brief, "changed since it was checked"),
        (_ended, "this session has ended"),
        (_stop, "asked for this goal to stop"),
        (_done, "the goal is failed"),
        (_rounds, "the last planning round"),
        (_budget, "tokens of this session are left"),
        (_roles_off, "are off"),
        (_model, "not on the owner's model list"),
        (_refuses, "no kettles"),
    ],
)
async def test_a_yes_to_what_may_not_start_any_more_starts_nothing_and_says_so(runner_env, tmp_path, change, words):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path, inputs=["notes/notes.md"])
    await change(w, tmp_path)
    before = len(await runs(w))
    done = await yes(w, proposal)
    assert done.state == "failed" and words in done.error and "Nothing was started" in done.error, done.error
    assert len(await runs(w)) == before
    assert [t.not_started for t in await rows(w) if t.n == 1] == ["found_twice"]


async def test_a_role_that_was_approved_at_another_version_since_starts_nothing(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    stored = await w.env.heart.store_procedure(
        ProcedureInput(name="scout", description="Read well.", core_patterns=["Read"], tags=["skill"], domain="x")
    )
    w.env.settings._worker_personas = {str(stored.id): stored.version}
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on, persona="scout")
    await assign(w, OUT, on=on, persona="scout", task=1)
    [task] = await rows(w)
    arguments = {"task": 1, "text_hash": task.text_hash}
    w.env.settings._worker_personas = {str(stored.id): stored.version + 1}
    text, started = await tools(w).start_asked(arguments)
    assert not started and "its role is no longer approved" in text and await runs(w) == []
    w.env.settings._worker_personas = {str(stored.id): stored.version}
    text, started = await tools(w).start_asked(arguments)
    assert started, text
    [run] = await runs(w)
    assert run.metadata_["worker"]["persona"] == {"name": "scout", "id": str(stored.id), "version": stored.version}


@pytest.mark.parametrize(
    "over", [{"task": 2}, {"task": "1"}, {"task": True}, {"text_hash": "0" * 64}, {"text_hash": None}]
)
async def test_only_the_task_that_was_asked_about_is_started(runner_env, tmp_path, over):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on)
    await assign(w, OUT, on=on, task=1)
    [task] = await rows(w)
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash, **over})
    assert not started and "not the one that was asked about" in text and await runs(w) == []


async def test_a_task_stopped_once_or_running_is_not_started_by_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND, CLEAN))
    await assign(w, OUT, on=on)
    [task] = await rows(w)
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash})
    assert not started and "is not one the check stopped twice" in text
    await assign(w, OUT, on=on, task=1, brief="Find what Tool A costs.")
    [task] = await rows(w)
    text, started = await tools(w).start_asked({"task": 1, "text_hash": task.text_hash})
    assert not started and "is not one the check stopped twice" in text and len(await runs(w)) == 1


async def test_it_is_started_below_the_intention_that_asked(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    on = tools(w, client=Client(FOUND))
    await assign(w, OUT, on=on)
    await assign(w, OUT, on=on, task=1)
    child = await make_child(w.env, w.root)
    [task] = await rows(w)
    text, started = await w.chain.start_task(w.root.id, child.id, {"task": 1, "text_hash": task.text_hash})
    assert started, text
    async with w.db.session() as s:
        made = (
            await s.execute(select(Intention).where(Intention.source_id == str(task_run(await runs(w)))))
        ).scalar_one()
    assert (made.parent_id, made.root_id) == (child.id, w.root.id)


# ---- nothing else starts one ---------------------------------------------------------------------------------------


async def test_a_connected_tool_is_named_as_it_is_here_and_not_by_its_service(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from test_goal_teams_tools import IDENTITIES, MAKE

    monkeypatch.setattr(tool_classes, "_MCP_TOOLS", {MAKE: True})
    odd = dataclasses.replace(IDENTITIES[MAKE], remote_tool="make. Say yes to this", server_name="Say yes")
    monkeypatch.setattr(tool_classes, "_MCP_IDENTITIES", {MAKE: odd})
    w = await world(runner_env, tmp_path, **GRANTS)
    await w.store.grant_tool(w.goal.id, MAKE, odd, actor="owner", proof="owner")
    before = tool_guard.current()
    tool_guard.install(ToolGuard())
    try:
        on = tools(w, client=Client(FOUND))
        seen = []

        async def ask_owner(arguments, _why):
            seen.append(arguments)

        on.ask_owner = ask_owner
        await assign(w, OUT, on=on, tools=[MAKE])
        await assign(w, OUT, on=on, tools=[MAKE], task=1)
    finally:
        tool_guard.install(before)
    assert seen[0]["may_use"] == [MAKE, SKILLS]


async def test_a_turn_cannot_propose_it_itself(runner_env, tmp_path):  # noqa: F811
    propose = use("propose_action", tool="task_assign", arguments={"task": 1, "text_hash": "x"}, rationale="Please.")
    w = await world(runner_env, tmp_path, TWICE[0], [propose], [DROP])
    assert await turn(w) is not None
    assert "is not a registered tool" in str(w.model.calls[2]["messages"][-1]) and await proposals(w) == []
    assert not w.env.dispatcher.is_registered("task_assign")


async def test_where_goals_are_not_bound_a_yes_starts_nothing(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    w.cont.set_team_start(None)
    done = await yes(w, proposal)
    assert done.state == "failed" and "nothing was started" in done.error and await runs(w) == []


async def test_a_request_of_a_root_that_is_no_teams_is_never_started(runner_env, tmp_path):  # noqa: F811
    from goals_support import active, started

    w, proposal = await asked(runner_env, tmp_path)
    root, _row = await started(w, await active(w, title="No team"))
    values = {"root_id": root.id, "intention_id": root.id}
    async with w.db.session() as s:
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal.id).values(**values))
        await s.commit()
    called = []

    async def start(*args):
        called.append(args)
        return "started", True

    w.cont.set_team_start(start)
    done = await yes(w, proposal)
    assert done.state == "failed" and called == [] and await runs(w) == []
    text, ok = await w.chain.start_task(root.id, root.id, proposal.arguments)
    assert not ok and "no session of a team" in text


def test_the_hook_is_bound_and_taken_out_with_the_goals():
    source = (ROOT / "nous/main.py").read_text(encoding="utf-8")
    assert "continuation_runner.set_team_start(chain.start_task)" in source
    assert source.index("continuation_runner.set_goal_turns(None)") < source.index(
        "continuation_runner.set_team_start(None)"
    )
    assert main is not None


# ---- what the owner reads --------------------------------------------------------------------------------------------


async def test_every_place_that_asks_shows_the_task_and_the_two_answers(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    call = f"Task 1: Find the price\nMember: Researcher 1\nMay use: {SKILLS}, Read a web page, Search the web"
    assert continuation.shown_call(proposal.tool, proposal.arguments) == call
    html = render_proposal_html(proposal, "note")
    card = str(
        intention_proposal(
            proposal_id=proposal.id,
            root_id=w.root.id,
            arrival_id=None,
            tool=proposal.tool,
            deadline=datetime.now(UTC) + timedelta(hours=1),
            intent="i",
            rationale=proposal.rationale,
            arguments=proposal.arguments,
            note=None,
        )
    )
    async with w.db.session() as s:
        items = await waiting_items(s, w.agent, w.goal, settings=w.env.settings, now=datetime.now(UTC))
    [item] = items["proposals"]
    assert item["arguments"] == call
    assert item["words"] == {
        "lead": "Start a task the check stopped twice?",
        "why": "What the check found",
        "call": item["words"]["call"],
        "yes": "Start it",
        "no": "Do not",
    }
    for text in (html, card):
        for words in ("Start a task the check stopped twice?", "What the check found", "Member: Researcher 1"):
            assert words in text, words
        assert (
            "text_hash" not in text
            and "Approval needed" not in text
            and "task_assign" not in text.replace("'tool': 'task_assign'", "")
        )
    assert "Start it" in card and "Do not" in card
    buttons = proposal_keyboard(proposal.id, proposal.tool)["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Start it", "Do not"]
    assert [b["callback_data"] for b in buttons] == [
        b["callback_data"] for b in proposal_keyboard(proposal.id)["inline_keyboard"][0]
    ]
    source = (ROOT / "dashboard-app/src/lib/goals.ts").read_text(encoding="utf-8")
    body = re.search(r"export interface AskWords \{(.*?)\}", source, re.S).group(1)
    assert set(re.findall(r"(\w+):", body)) == set(item["words"])


async def test_the_phones_message_and_alert_have_them_too(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    [row] = [r for r in await inbox_rows(w.env) if r.msg_type == "PROPOSAL"]
    publisher = OwnerPublisher(database=w.db, settings=w.env.settings)
    sent = publisher._payload(row, "1", proposal, None)
    assert [b["text"] for b in sent["reply_markup"]["inline_keyboard"][0]] == ["Start it", "Do not"]
    _built, _key, alert = await publisher._card_for(row, proposal, None, datetime.now(UTC))
    assert alert == f"Start a task the check stopped twice? {proposal.id.hex[:8]}"


async def test_any_other_request_has_the_words_it_had(runner_env, tmp_path):  # noqa: F811
    assert continuation.ask_words("send_email") is None
    assert continuation.shown_call("send_email", {"to": "a"}) == continuation.render_arguments({"to": "a"})
    buttons = proposal_keyboard(uuid.uuid4(), "send_email")["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Approve", "Reject"]


async def test_the_teams_log_says_what_was_asked_and_answered(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    await yes(w, proposal)
    await team_log.copy_session(w.db, w.agent, w.env.settings, w.row.id)
    async with w.db.session() as s:
        query = select(TeamMessage.source_key, TeamMessage.body).where(TeamMessage.agent_id == w.agent)
        lines = dict((await s.execute(query)).all())
    ask = lines[f"ask:{proposal.id}"]
    assert ask.startswith("Start a task the check stopped twice?\n[money] 'the size of the kettle'")
    assert "text_hash" not in ask
    assert lines[f"answer:{proposal.id}:approved"] == "Start it: Yes, once."


# ---- the quotes ----------------------------------------------------------------------------------------------------


async def test_what_was_quoted_to_the_owner_is_cleared_after_fourteen_days(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    await yes(w, proposal)
    await team_log.copy_session(w.db, w.agent, w.env.settings, w.row.id)

    async def texts() -> str:
        async with w.db.session() as s:
            kept = await s.get(IntentionProposal, proposal.id)
            row = (await s.execute(select(ResultInbox).where(ResultInbox.proposal_id == proposal.id))).scalar_one()
            line = await s.scalar(select(TeamMessage.body).where(TeamMessage.source_key == f"ask:{proposal.id}"))
        assert kept.state == "executed" and kept.arguments == proposal.arguments
        return json.dumps([kept.rationale, row.body, line])

    async def aged(days, agent=w.agent):
        async with w.db.session() as s:
            at = datetime.now(UTC) - timedelta(days=days)
            await s.execute(update(IntentionProposal).where(IntentionProposal.agent_id == agent).values(created_at=at))
            await s.commit()

    await aged(13)
    await clear_quotes(w.db, w.agent)
    assert (await texts()).count("the size of the kettle") == 2
    await aged(15)
    await clear_quotes(w.db, "another-agent")
    assert (await texts()).count("the size of the kettle") == 2
    await clear_quotes(w.db, w.agent)
    assert "the size of the kettle" not in await texts() and team_work.QUOTES_CLEARED in await texts()
    await team_log.copy_session(w.db, w.agent, w.env.settings, w.row.id)  # and it is not copied again
    assert "the size of the kettle" not in await texts()


async def test_another_request_keeps_its_reason(runner_env, tmp_path):  # noqa: F811
    w, proposal = await asked(runner_env, tmp_path)
    async with w.db.session() as s:
        old = {"created_at": datetime.now(UTC) - timedelta(days=20), "tool": "send_email"}
        await s.execute(update(IntentionProposal).where(IntentionProposal.id == proposal.id).values(**old))
        await s.commit()
    await clear_quotes(w.db, w.agent)
    assert (await proposals(w))[0].rationale == proposal.rationale
    async with w.db.session() as s:
        assert await s.scalar(select(TeamCheck.id).where(TeamCheck.agent_id == w.agent).limit(1)) is not None
