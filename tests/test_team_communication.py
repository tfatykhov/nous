"""A member's report, the lead's answer, live corrections and scoped page entries."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select
from test_goal_teams_assign import FOUND, OUT, PRIVATE, Client, assign, finish, rows, runs, set_goal, tools, world

from nous import team_task
from nous.goals import review_flow, review_runs
from nous.goals.team_tools import TeamTools
from nous.goals.team_work import task_loader, tasks_of
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import TeamMessage

pytestmark = pytest.mark.postgres_only
RESULT = "We have inspected the package and verified the two supplied versions against the list."
QUESTION = "Which platform should I package?"


async def execute(w, run):
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        return await execute_hardened(
            run, "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
    finally:
        team_task.set_task_loader(None)


async def test_correction_arrives_on_next_call_once_and_is_bound_to_the_run(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w))[1]
    [run] = await runs(w)
    note = (await w.chain.turn_context(w.root.id)).tools["goal_note"][1]
    correction = dict(kind="progress", correct_task=1, text="Compare both packages.")

    async def during(_kwargs):
        for _ in range(2):
            text, failed = await note(**correction)
            assert not failed, text
        return [use("read_file", path="missing.md")]

    w.model._steps = [during, [use("submit_final_report", summary=RESULT)]]
    _, outcome = await execute(w, run)
    assert outcome.ok
    assert len(w.model.calls) == 2 and "Compare both" not in str(w.model.calls[0])
    assert str(w.model.calls[1]["tail_notes"]).count("Compare both") == 1
    assert (await note(**correction))[1]
    async with w.db.session() as session:
        messages = await session.scalars(select(TeamMessage).where(TeamMessage.task_id == (await rows(w))[0].id,
                                                                  TeamMessage.kind == "note"))
        assert [m.body for m in messages] == [correction["text"]]


async def test_correction_carries_the_guidance_of_a_rule(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from nous.goals import team_tools
    from nous.heart.subtasks import corrections

    w = await world(runner_env, tmp_path)
    assert not (await assign(w))[1]

    async def steer(_heart, text):
        return None, text + "\n\nUse only the public list."

    monkeypatch.setattr(team_tools, "gate_subtask_task", steer)
    for expected in ("Queued", "Already queued"):
        assert (await tools(w).correct(1, "Compare both packages.")).startswith(expected)
    assert corrections((await runs(w))[0]) == ["Compare both packages.\n\nUse only the public list."]


async def test_online_correction_cannot_skip_the_brief_check(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, OUT))[1]
    w.chain._api_client = Client(FOUND)
    note = (await w.chain.turn_context(w.root.id)).tools["goal_note"][1]
    answer, failed = await note(kind="progress", correct_task=1, text="Include the size of the kettle.")
    assert failed and "online check" in answer, answer
    assert "lead_corrections" not in (await runs(w))[0].metadata_
    monkeypatch.setattr("nous.goals.team_tools.FOUND_PER_SESSION", 1)
    text, failed = await assign(w, OUT, on=tools(w, arrival_n=2), member="Another")
    assert not failed, text


@pytest.mark.parametrize("online", [False, True])
async def test_page_is_latest_and_scoped_at_read_and_write(runner_env, tmp_path, online):  # noqa: F811
    w = await world(runner_env, tmp_path)
    w.env.settings._team_online_shared_mode = "on"
    assert not (await assign(w, OUT))[1]
    await finish(w, (await runs(w))[0], result=RESULT)
    note = (await w.chain.turn_context(w.root.id)).tools["goal_note"][1]
    for text in ("Obsolete", "Private meeting date"):
        message, failed = await note(kind="progress", page="facts", text=text)
        assert not failed, message
    assert (await note(kind="progress", page="facts", from_online_task=1, text="Unrelated"))[1]
    assert not (await note(kind="progress", page="facts", from_online_task=1, text="two supplied versions"))[1]
    assert not (await assign(w, OUT if online else PRIVATE, on=tools(w, arrival_n=2), member="Builder"))[1]
    task = (await rows(w))[-1]
    load = task_loader(w.db, w.agent, w.env.settings)
    page = (await load(task.id)).page
    assert ("Private meeting" in page) == (not online)
    assert "Obsolete" not in page and "two supplied versions" in page
    assert "[private facts]" in (await w.chain.turn_context(w.root.id)).block
    w.env.settings._team_online_shared_mode = "off"
    assert "two supplied versions" not in (await load(task.id)).page
    assert (await note(kind="progress", page="facts", from_online_task=1, text="two supplied versions"))[1]


@pytest.mark.parametrize("online", [False, True])
async def test_question_and_answer_resume_only_same_side(runner_env, tmp_path, online):  # noqa: F811
    from nous.heart.result_inbox import subtask_envelope

    long_result = RESULT * 20 + "End of the main report."
    findings = ["Note " + str(i) for i in range(6)]
    w = await world(runner_env, tmp_path, [use("submit_final_report", summary=long_result, status="question",
                                             questions=QUESTION, handoff="Check the archive", findings=findings)])
    note = (await w.chain.turn_context(w.root.id)).tools["goal_note"][1]
    assert not (await note(kind="progress", page="facts", text="Private meeting date"))[1]
    assert not (await assign(w))[1]
    first = (await rows(w))[0]
    load = task_loader(w.db, w.agent, w.env.settings)
    assert "Private meeting date" in (await load(first.id)).page
    _, outcome = await execute(w, (await runs(w))[0])
    assert outcome.outcome == "incomplete_blocked"
    [saved] = await runs(w)
    envelope = subtask_envelope(saved, 4000)
    assert long_result in envelope.body and "Note 4" in envelope.body and "Note 5" not in envelope.body
    short = subtask_envelope(saved, 300)
    assert QUESTION in short.body and "truncated" in short.body and "Note 4" not in short.body
    lead = tools(w, arrival_n=2)
    status, failed = await lead.team_status()
    assert not failed and QUESTION in status and "continues=1" in status
    answer = "Build a desktop archive."
    text, refused = await assign(w, OUT if online else PRIVATE, on=lead, member=PRIVATE["member"],
                                 continues=1, brief=answer)
    assert not refused, text
    last = (await rows(w))[-1]
    assert last.brief == answer and last.continues_n == 1
    assert first.member == last.member and first.run_id != last.run_id
    assert ("Private meeting date" in (await load(last.id)).page) == (not online)
    assert bool(last.inputs) == (not online)
    if not online:
        folder = tmp_path / team_task.task_folder(w.root.id, last.n).path / "inputs"
        copied = " ".join(p.read_text() for p in folder.iterdir())
        assert QUESTION in copied and long_result in copied and "Check the archive" in copied
        assert "Note 4" in copied and "Note 5" not in copied


async def test_reports_independent_errors_without_disclosing_a_value(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    value = "AKIA" + "IOSFODNN7EXAMPLE"
    problem, failed = await assign(w, brief=f"Read this.\nLook at {value}", title=None, tools=[], inputs=7,
                                   done_when=None, after=[1, 1], continues="many")
    assert failed and value not in problem
    for phrase in ("line 2, word 3", "done_when", "inputs", "after", "continues", "tool list"):
        assert phrase in problem, problem
    assert not await rows(w)


async def test_cap_resume_keeps_waiters_and_work(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann"))[1]
    assert not (await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2)))[1]
    first, waiting = await rows(w)
    old = (await runs(w))[0]
    lead = tools(w, arrival_n=3)
    assert (await lead.task_assign(resume=1))[1]
    await finish(w, old, final_outcome="incomplete_blocked", metadata_={**old.metadata_, "partial_cap": True},
                 report_jsonb={"status": "partial", "summary": RESULT, "unchecked": "archive"},
                 tokens_in=first.token_cap)
    await lead.start_ready()
    assert (await rows(w))[1].not_started == waiting.not_started
    assert "resume=1" in (await lead.team_status())[0]
    text, error = await lead.task_assign(resume=1)
    assert not error, text
    text, error = await tools(w, arrival_n=3).task_assign(resume=1)
    assert not error and "Nothing new was started" in text
    assert (await tools(w, arrival_n=4).task_assign(resume=1))[1]
    again, next_task = await rows(w)
    assert first.id == again.id and again.run_id != first.run_id and not next_task.run_id
    folder = tmp_path / team_task.task_folder(w.root.id, first.n).path / "inputs"
    assert RESULT in (folder / "input-1").read_text()
    await finish(w, (await runs(w))[-1], result="Finished archive.")
    await lead.start_ready()
    assert (await rows(w))[1].run_id


async def test_small_default_keeps_room_for_work_and_review(runner_env, tmp_path):  # noqa: F811
    from test_team_review_ready_fixes import next_session

    w = await world(runner_env, tmp_path)
    await set_goal(w, session_budget=600_000, day_budget=600_000, total_budget=2_000_000)
    text, error = await assign(w)
    assert not error and "Allowance reduced to 270,000" in text
    assert (await rows(w))[0].token_cap == 270_000
    assert (await runs(w))[0].metadata_["reduced_allowance"] is True
    block = (await w.chain.turn_context(w.root.id)).block
    assert "today 330,000, total 1,730,000. Keep 270,000 for review." in block
    message, failed = await tools(w).ask_nous(
        step="Check list", need="Get help with a missing input", why="The list was cut.", fault=True
    )
    assert not failed and "No more consultations" in message, message
    text, error = await assign(w, member="Bo", on=tools(w, arrival_n=2), brief="Read the other list.")
    assert not error and "Planned first" in text
    assert len(await runs(w)) == 1
    await finish(w, (await runs(w))[0])
    await next_session(w)
    assert "Read the other list." in (await w.chain.turn_context(w.root.id)).block


@pytest.mark.parametrize("limited", ["left", "day_left", "goal_left"])
async def test_review_resumes_same_candidate_and_only_total_needs_consent(runner_env, tmp_path, monkeypatch, limited):  # noqa: F811
    from test_team_review_ready_fixes import next_session
    from test_team_review_runs import answer, cycle_now, goal_now, ready, reviews, step, turns
    from test_team_review_service import service, view

    from nous.goals.review_contract import ReviewActionRefused

    w = await ready(runner_env, tmp_path)
    with monkeypatch.context() as m:
        limit(m, **{limited: 197_999})
        message = await answer(w, {"verdict": "approve"})
    [saved] = await reviews(w)
    assert await step(w) is None
    if limited == "goal_left":
        cycle = (await view(w))["cycle"]
        total = w.goal.total_budget + 202_001
        assert cycle["required_total"] == total and "202,001" in cycle["held_why"]
        restart = service(w).restart_fixing
        params = dict(n=cycle["n"], version=cycle["version"], actor="owner")
        with pytest.raises(ReviewActionRefused):
            await restart(w.agent, str(w.goal.id), required_total=total + 1, **params)
        assert (await goal_now(w)).total_budget == w.goal.total_budget
        await restart(w.agent, str(w.goal.id), required_total=total, **params)
        with pytest.raises(ReviewActionRefused):
            await restart(w.agent, str(w.goal.id), required_total=total, **params)
        assert (await goal_now(w)).total_budget == total
        assert (await goal_now(w)).day_budget == w.goal.day_budget
    else:
        assert "deferred" in message
    assert (await cycle_now(w)).state == "open" and (await goal_now(w)).state == "active"
    await next_session(w)
    assert "started the critic" in await step(w)
    assert [turn.role for turn in await turns(w)] == ["reviewer", "critic"]
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"
    [finished] = await reviews(w)
    assert saved.id == finished.id


def limit(monkeypatch, **changes):
    original = TeamTools._numbers

    async def short(*args, **kwargs):
        return replace(await original(*args, **kwargs), **changes)

    monkeypatch.setattr(TeamTools, "_numbers", short)


@pytest.mark.parametrize("changed", [False, True])
async def test_deferred_retry_rechecks_frozen_files(runner_env, tmp_path, monkeypatch, changed):  # noqa: F811
    from test_team_review_ready_fixes import next_session
    from test_team_review_runs import answer, ready, reviews, step, turns

    w = await ready(runner_env, tmp_path)
    [row] = await reviews(w)
    async with w.db.session() as s:
        [(_name, snapshot, _sha)] = await review_runs.frozen_items(s, row)
    copy = tmp_path / snapshot
    original = copy.read_bytes()
    with monkeypatch.context() as m:
        limit(m, left=10)
        assert "deferred" in await answer(w, None)
    assert [(t.attempt, t.state) for t in await turns(w)] == [(1, "failed")]
    assert copy.read_bytes() == original
    if changed:
        copy.write_bytes(b"other text")
    await next_session(w)
    result = await step(w)
    assert [r.id for r in await reviews(w)] == [row.id]
    if changed:
        assert result.startswith("stale: "), result
        assert len(await turns(w)) == 1
        return
    assert copy.read_bytes() == original and "started the reviewer" in result
    assert [(t.role, t.attempt) for t in await turns(w)] == [("reviewer", 1), ("reviewer", 2)]
    assert "started the critic" in await answer(w, {"verdict": "approve"})
    assert await answer(w, {"verdicts": [{"id": "approval", "verdict": "AGREE"}]}) == "pass"


async def test_quote_for_reviewer_includes_critic_and_lead(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from test_team_review_runs import answer, ready
    from test_team_review_service import view

    w = await ready(runner_env, tmp_path)
    limit(monkeypatch, goal_left=190_000)
    assert "no_capacity" in await answer(w, None)
    assert (await view(w))["cycle"]["required_total"] == w.goal.total_budget + 410_000


async def test_daily_shortage_waits_until_midnight_without_a_stall(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from test_team_review_runs import goal_now

    w = await world(runner_env, tmp_path)
    await set_goal(w, session_budget=1_000_000, day_budget=1_000_000, stall_limit=1)
    limit(monkeypatch, day_left=350_000)
    text, error = await assign(w)
    assert not error and "UTC day" in text, text
    now = datetime.now(UTC)
    async with w.db.session() as s:
        goal = await goal_now(w)
        assert await w.driver._end(s, goal, w.row, now, outcome="no_step", spent=0, steps=0, summary=None)
        await s.commit()
        assert not await w.driver._stop_note(s, goal, "stalled", now)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    assert (await goal_now(w)).next_wake_at >= midnight + timedelta(days=1)


async def test_small_day_releases_review_reserve_for_first_task(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, day_budget=250_000, task_token_cap=300_000)
    limit(monkeypatch, day_left=245_000)
    text, error = await assign(w)
    assert not error and (await rows(w))[0].token_cap == 245_000, text


async def test_small_day_leaves_room_for_a_second_task(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    await set_goal(w, session_budget=2_000_000, day_budget=500_000, task_token_cap=300_000, total_budget=10_000_000)
    assert not (await assign(w, member="Ann"))[1]
    limit(monkeypatch, day_left=250_000)
    text, error = await assign(w, member="Bo", on=tools(w, arrival_n=2))
    assert not error and [r.token_cap for r in await rows(w)][1] == 250_000, text


@pytest.mark.parametrize("limited", ["left", "day_left", "goal_left"])
async def test_short_resume_replans_dependents_from_existing_files(runner_env, tmp_path, monkeypatch, limited):  # noqa: F811
    from test_team_review_ready_fixes import next_session

    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann", title="Package", brief="Prepare the package."))[1]
    assert not (await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2),
                             title="Verify", brief="Verify the package."))[1]
    old = (await runs(w))[0]
    await finish(w, old, final_outcome="incomplete_blocked", metadata_={**old.metadata_, "partial_cap": True},
                 report_jsonb={"status": "partial", "summary": RESULT}, tokens_in=300_000)
    folder = team_task.task_folder(w.root.id, 1).path
    with monkeypatch.context() as m:
        limit(m, **{limited: 30_000})
        text, error = await tools(w, arrival_n=3).task_assign(resume=1)
        assert not error and "Cannot resume" in text and "1 dependent" in text, text
    async with w.db.session() as s:
        views = await tasks_of(s, w.agent, w.row.id)
        assert all("Cannot resume" in v.task.dropped_why for v in views)
        assert not review_flow.unready([(w.row.n, v) for v in views], w.row.n)
        assert views[0].run.report_jsonb["summary"] == RESULT
    await next_session(w)
    block = (await w.chain.turn_context(w.root.id)).block
    for value in ("Package", "Prepare the package.", "Verify", "Verify the package.", folder, str(old.id)):
        assert value in block


async def test_slightly_short_waiter_can_still_start(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, member="Ann"))[1]
    assert not (await assign(w, member="Bo", after=[1], on=tools(w, arrival_n=2)))[1]
    await finish(w, (await runs(w))[0])
    lead = tools(w, arrival_n=3)
    with monkeypatch.context() as m:
        limit(m, left=299_999, review=0)
        assert "ready but waits" in await lead.start_ready()
    assert "was started" in await lead.start_ready()
