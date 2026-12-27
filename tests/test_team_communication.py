"""A member's report, the lead's answer, live corrections and scoped page entries."""

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select
from test_goal_teams_assign import FOUND, OUT, PRIVATE, Client, assign, finish, rows, runs, tools, world

from nous import team_task
from nous.goals.team_work import task_loader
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


async def test_online_correction_cannot_skip_the_brief_check(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    assert not (await assign(w, OUT))[1]
    w.chain._api_client = Client(FOUND)
    note = (await w.chain.turn_context(w.root.id)).tools["goal_note"][1]
    answer, failed = await note(kind="progress", correct_task=1, text="Include the size of the kettle.")
    assert failed and "online check" in answer, answer
    assert "lead_corrections" not in (await runs(w))[0].metadata_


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
    w = await world(runner_env, tmp_path, [use("submit_final_report", summary=RESULT, status="question",
                                             questions=QUESTION, handoff="Check the archive")])
    assert not (await assign(w))[1]
    _, outcome = await execute(w, (await runs(w))[0])
    assert outcome.outcome == "incomplete_blocked"
    lead = tools(w, arrival_n=2)
    status, failed = await lead.team_status()
    assert not failed and QUESTION in status and "continues=1" in status
    answer = "Build a desktop archive."
    text, refused = await assign(w, OUT if online else PRIVATE, on=lead, continues=1, brief=answer)
    assert not refused, text
    last = (await rows(w))[-1]
    assert last.brief == answer and last.continues_n == 1
    assert bool(last.inputs) == (not online)
    if not online:
        folder = tmp_path / team_task.task_folder(w.root.id, last.n).path / "inputs"
        copied = " ".join(p.read_text() for p in folder.iterdir())
        assert QUESTION in copied and RESULT in copied and "Check the archive" in copied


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
    again, next_task = await rows(w)
    assert first.id == again.id and again.run_id != first.run_id and not next_task.run_id
    folder = tmp_path / team_task.task_folder(w.root.id, first.n).path / "inputs"
    assert RESULT in (folder / "input-1").read_text()
    await finish(w, (await runs(w))[-1], result="Finished archive.")
    await lead.start_ready()
    assert (await rows(w))[1].run_id


async def test_small_default_keeps_room_for_work_and_review(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import set_goal
    from test_team_review_ready_fixes import next_session

    w = await world(runner_env, tmp_path)
    await set_goal(w, day_budget=500_000, total_budget=2_000_000)
    text, error = await assign(w)
    assert not error and "Allowance reduced to 250,000" in text
    assert (await rows(w))[0].token_cap == 250_000
    assert (await runs(w))[0].metadata_["reduced_allowance"] is True
    block = (await w.chain.turn_context(w.root.id)).block
    assert "today 250,000, total 1,750,000. Keep 250,000 for review." in block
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
    from dataclasses import replace

    from test_team_review_ready_fixes import next_session
    from test_team_review_runs import answer, cycle_now, goal_now, ready, reviews, step, turns
    from test_team_review_service import service, view

    from nous.goals.review_contract import ReviewActionRefused
    from nous.goals.team_tools import TeamTools

    w = await ready(runner_env, tmp_path)
    original = TeamTools._numbers

    async def short(*args, **kwargs):
        return replace(await original(*args, **kwargs), **{limited: 197_999})

    with monkeypatch.context() as m:
        m.setattr(TeamTools, "_numbers", short)
        message = await answer(w, {"verdict": "approve"})
    [saved] = await reviews(w)
    assert await step(w) is None
    if limited == "goal_left":
        cycle = (await view(w))["cycle"]
        total = w.goal.total_budget + 2001
        assert cycle["required_total"] == total and "2,001" in cycle["held_why"]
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
