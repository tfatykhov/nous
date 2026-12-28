"""Goal help uses the session's normal worker and delivery paths."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_server_work import released  # noqa: F401
from test_goal_teams_ask import ASK, proposals, turn
from test_goal_teams_assign import Client, rows, runs, tools
from test_goal_teams_tools import MAKE, allowed, registry  # noqa: F401

from nous.api.execution_context import ExecutionContext
from nous.goals import assistance as helpdesk
from nous.goals import server_work
from nous.goals.store import GoalRefused
from nous.storage.models import GoalNeed, Subtask

pytestmark = pytest.mark.postgres_only
APPROVAL = dict(goal_commands_enabled=True, owner_entry_mode="enforce", mcp_client_ui_secret_sha256="ab" * 32)
REQUEST = dict(step="Make a map", need="Render the route and upload the image.", why="The map must be delivered.")
TARGET = {"action": "publish", "where": "demo.example.org"}


async def needs(w):
    async with w.db.session() as s:
        return list(await s.scalars(select(GoalNeed).where(GoalNeed.goal_id == w.goal.id)))


async def permit(w):
    goal = await w.store.get(w.goal.id)
    await w.store.allow_server(
        goal.id, server_work.Request(cents=0), actor="owner", proof="proxy", revision=goal.updated_at
    )


@pytest.mark.parametrize(
    ("example", "spec", "group", "solver"),
    [
        ("inventory", dict(tool=MAKE), 1, "code"),
        ("research", dict(tool="web_search"), 1, "code"),
        ("test package", dict(tool="box_run"), 2, "owner"),
        ("prepare thumbnails", dict(tool="bash"), 2, "owner"),
        ("missing argument", dict(fault=True), 3, "Nous"),
        ("cut report", dict(fault=True), 3, "Nous"),
        ("release", dict(tool=MAKE, target=TARGET), 4, "owner"),
        ("send", dict(tool=MAKE, target={"action": "send", "where": "post@example.org"}), 4, "owner"),
    ],
)
async def test_needs_are_counted_and_never_ask_twice(
    runner_env,
    tmp_path,
    released,
    monkeypatch,
    example,
    spec,
    group,
    solver,  # noqa: F811
):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, **APPROVAL)
    lead = tools(w)
    lead.ask_owner = AsyncMock(return_value=uuid4())
    consult = AsyncMock(return_value=("advice", "Try a smaller batch."))
    monkeypatch.setattr(helpdesk, "consult", consult)
    for _ in range(2):
        answer, err = await lead.ask_nous(**{**REQUEST, "step": example, **spec})
        assert not err, answer
    [item] = await needs(w)
    assert item.category == group
    assert ("owner" if item.asked else item.solver) == solver
    assert lead.ask_owner.await_count == int(solver == "owner")
    assert consult.await_count == int(solver == "Nous")


async def test_server_and_approved_service_in_a_single_helper(runner_env, tmp_path, released, monkeypatch):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, **APPROVAL)
    await permit(w)
    monkeypatch.setattr(helpdesk, "consult", AsyncMock(return_value=("help", "Approved build")))
    lead = tools(w)
    message, failed = await lead.ask_nous(**REQUEST, tool=MAKE, server=True)
    assert not failed, message
    [task] = await rows(w)
    [run] = await runs(w)
    assert task.help_id and task.side == "out" and set(task.tools) == {*server_work.TOOLS, MAKE}
    ctx = ExecutionContext.for_subtask(run, "helper")
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status="running"))
        await s.commit()
    assert await server_work.authorize(w.db, w.env.settings, ctx, "echo ok")
    await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {})
    from test_goal_teams_tools import _another_server

    await _another_server(w)
    with pytest.raises(GoalRefused, match="service"):
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {})
    await w.store.pause(w.goal.id, actor="owner")
    with pytest.raises(GoalRefused):
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {})


@pytest.mark.parametrize("standing", [False, True])
async def test_target_approval_starts_work_and_pins_the_destination(runner_env, tmp_path, standing):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, steps=([use("ask_nous", **REQUEST, tool=MAKE, target=TARGET)], [ASK]))
    await turn(w, client=Client())
    assert len(await proposals(w)) == 1, str(w.model.calls)[-600:]
    [proposal] = await proposals(w)
    assert proposal.state == "pending" and not await runs(w)
    result = await w.cont.decide_proposal(proposal.id, approve=True, actor="owner", standing=standing)
    assert result.state == "executed", result
    [run] = await runs(w)
    ctx = ExecutionContext.for_subtask(run, "helper")
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status="running"))
        await s.commit()
    assert bool((await w.store.get(w.goal.id)).targets) == standing

    async def call(site):
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {"site": site})

    with pytest.raises(GoalRefused):
        await call("wrong.example.org")
    await call(TARGET["where"])
    if standing:
        await call(TARGET["where"])
    else:
        with pytest.raises(GoalRefused):
            await call(TARGET["where"])
    await w.cont.decide_proposal(proposal.id, approve=True, actor="owner", standing=True)
    assert len(await runs(w)) == 1 and bool((await w.store.get(w.goal.id)).targets) == standing


async def test_consults_with_live_inventory_and_charges_the_session(runner_env, tmp_path, monkeypatch):  # noqa: F811
    from nous.goals.spend import session_spent

    w = await allowed(runner_env, tmp_path, MAKE, **APPROVAL)
    await w.store.add_note(w.goal.id, "Check the railway timetable", actor="owner")
    monkeypatch.setattr(
        w.env.heart, "list_job_lessons", AsyncMock(return_value=[SimpleNamespace(lesson="Check the date")])
    )
    client = Client({"decision": "advice", "reason": "Use a smaller batch."})
    lead = tools(w, client=client)
    lead.dispatcher = w.env.dispatcher
    lead.dispatcher.register(MAKE, AsyncMock(), {"type": "object", "properties": {}})

    async def spent():
        async with w.db.session() as s:
            return (await session_spent(s, w.agent, [w.root.id]))[w.root.id]

    before = await spent()
    for n in range(4):
        text, error = await lead.ask_nous(**{**REQUEST, "step": f"Check {n}"}, fault=True)
        assert not error, text
        assert "smaller batch" in text if n < 3 else "independent" in text, text
    assert len(client.payloads) == 3
    for part in ("railway timetable", "Check the date", MAKE, "allowed"):
        assert part in client.texts
    assert await spent() == before + 3 * 940
    assert len(await needs(w)) == 3


async def test_permission_starts_the_requested_server_step_once(runner_env, tmp_path, released):  # noqa: F811
    w = await allowed(runner_env, tmp_path, **APPROVAL, steps=([use("ask_nous", **REQUEST, tool="bash")], [ASK]))
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    assert not await runs(w) and not (await w.store.get(w.goal.id)).server_access
    result = await w.cont.decide_proposal(proposal.id, approve=True, actor="owner")
    assert result.state == "executed", result
    [run] = await runs(w)
    [task] = await rows(w)
    [item] = await needs(w)
    active = await w.store.get(w.goal.id)
    assert task.help_id == item.id and task.run_id == run.id
    assert task.server_run["generation"] == active.server_access["generation"]
    assert item.state == "started" and item.asked
    await w.cont.decide_proposal(proposal.id, approve=True, actor="owner")
    assert len(await runs(w)) == 1


async def test_answer_explains_pause_and_resume_only_applies_to_that_pause(runner_env):  # noqa: F811
    from test_goal_teams_limits import _asked, team_world

    from nous.goals.awaiting import resume_current

    w = await team_world(runner_env)
    goal, _, _, qid = await _asked(w, given=0, pause=True)
    reply = await w.cont.answer_question(qid, text="Check Friday", actor="companion")
    assert "still paused" in reply.hold and reply.pause_id
    assert (await resume_current(w.db, w.env.settings, reply.pause_id)).state == "active"
    await w.store.pause(goal.id, actor="owner")
    with pytest.raises(GoalRefused):
        await resume_current(w.db, w.env.settings, reply.pause_id)
    assert (await w.store.get(goal.id)).state == "paused"


def test_fixed_targets_cannot_cover_an_extra_recipient_or_a_purchase():
    address = {"action": "send", "where": "help@example.org"}
    helpdesk.check_targets([address], {"to": address["where"]})
    with pytest.raises(GoalRefused):
        helpdesk.check_targets([address], {"to": address["where"], "mail": {"bcc": ["elsewhere@example.org"]}})
    with pytest.raises(GoalRefused):
        helpdesk.check_targets([TARGET], {"site": "wrong.example.org"})
    assert helpdesk.requires_exact_approval("mcp__sample__buy", {})
    assert helpdesk.requires_exact_approval("mcp__sample__request", {"action": "trade"})
    assert not helpdesk.requires_exact_approval("mcp__sample__publish", {})


@pytest.mark.parametrize("button", ["start", "allow"])
async def test_chat_targets_remain_optional(db, button):
    from goal_routes_support import PACING_ON, make_env
    from test_goal_chat_drafts import PLAN, chat

    from nous.goals import chat_drafts

    w = make_env(db, **PACING_ON, companion_chat_enabled=True)
    prepare = await chat(db, w)
    message, failed = await prepare(**PLAN, targets=[TARGET])
    assert not failed, message
    [draft] = await w.store.list()
    assert TARGET["where"] in chat_drafts.summary(draft)
    offer = draft.chat_offer
    await chat_drafts.choose(db, w.settings, offer["nonce"], button, proof="companion", session=offer["session"])
    assert ((await w.store.get(draft.id)).targets or []) == ([TARGET] if button == "allow" else [])


@pytest.mark.parametrize("decision", ["approve", "deny", "changed"])
async def test_one_owner_decision_for_build_and_upload(runner_env, tmp_path, released, decision):  # noqa: F811
    from test_goal_teams_tools import _another_server

    from nous.brain.continuation import standing_choice

    request = {**REQUEST, "tool": MAKE, "target": TARGET, "server": True}
    w = await allowed(runner_env, tmp_path, **APPROVAL, steps=([use("ask_nous", **request)], [ASK]))
    w.chain._dispatcher = w.env.dispatcher
    w.env.dispatcher.register(MAKE, AsyncMock(), {"type": "object", "properties": {}})
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    assert standing_choice(proposal.arguments)
    assert set(proposal.arguments["scope"]) == {"server", "service", "target"}
    if decision == "changed":
        await _another_server(w)
    result = await w.cont.decide_proposal(
        proposal.id, approve=decision != "deny", actor="owner", standing=decision == "approve"
    )
    goal = await w.store.get(w.goal.id)
    if decision == "approve":
        assert result.state == "executed", result
        [task] = await rows(w)
        assert task.help_id and task.side == "out" and set(task.tools) == {*server_work.TOOLS, MAKE}
        assert goal.targets == [TARGET] and goal.server_access
        assert [g.tool for g in await w.store.tool_grants(goal.id)] == [MAKE]
    else:
        assert not goal.targets and not goal.server_access and not await runs(w)
        [need] = await needs(w)
        assert need.state == ("refused" if decision == "deny" else "held")
        assert not await w.store.tool_grants(goal.id)
        lead = tools(w)
        lead.ask_owner = AsyncMock()
        await lead.ask_nous(**request)
        lead.ask_owner.assert_not_awaited()


@pytest.mark.parametrize("word", ["payment", "payments", "order", "book", "subscribe", "transfer", "swap"])
def test_exact_actions_are_whole_words(word):
    assert helpdesk.requires_exact_approval("mcp__shop__make_" + word, {})
    for field in ("method", "operation", "action"):
        assert helpdesk.requires_exact_approval("request", {field: word.upper()})
    assert not helpdesk.requires_exact_approval("mcp__shop__not" + word, {})


def test_actions_and_destinations():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        helpdesk.Target(action="publish", where="exаmple.org")  # Cyrillic a
    helpdesk.check_targets([TARGET], {"url": "https://demo.example.org/"})
    repo = {"action": "merge", "where": "desk/project"}
    helpdesk.check_targets([repo], {"owner": "desk", "repo": "project"})
    with pytest.raises(GoalRefused):
        helpdesk.check_targets([repo], {"owner": "other", "repo": "project"})
    assert not helpdesk.actions("mcp__shop__read", {"url": "unrelated.org"})


@pytest.mark.parametrize("used", [True, False])
async def test_once_is_only_for_the_helper_and_never_enters_goal_grants(runner_env, tmp_path, used):  # noqa: F811
    from test_goal_teams_assign import assign
    from test_goal_teams_tools import MAKES

    from nous.goals.grants import GoalToolGrants
    from nous.goals.team_work import task_loader

    req = {**REQUEST, "tool": MAKE, "target": TARGET, "fault": True}
    w = await allowed(runner_env, tmp_path, **APPROVAL, steps=([use("ask_nous", **req)], [ASK]))
    w.chain._dispatcher = w.env.dispatcher
    w.env.dispatcher.register(MAKE, AsyncMock(), {"type": "object", "properties": {}})
    view = w.chain._tool_grants = GoalToolGrants(w.db, w.env.settings)
    assert await view.refresh()
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    assert proposal.arguments["scope"].keys() == {"target", "service"}
    await w.store.add_note(w.goal.id, "Keep a copy.", actor="owner")
    result = await w.cont.decide_proposal(proposal.id, approve=True, actor="owner")
    assert result.state == "executed", result
    [run] = await runs(w)
    [task] = await rows(w)
    ctx = ExecutionContext.for_subtask(run, "helper")
    assert not await w.store.tool_grants(w.goal.id)
    assert view.grant(w.root.id, MAKE) is None
    assert view.lifts(ctx, MAKE)
    assert (await task_loader(w.db, w.agent, w.env.settings)(task.id)).bound
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status="running" if used else "failed"))
        await s.commit()
    if used:
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {"url": TARGET["where"]})
    with pytest.raises(GoalRefused):
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {"url": TARGET["where"]})
    assert await view.refresh() and not view.lifts(ctx, MAKE)
    assert not await w.store.tool_grants(w.goal.id)
    message, failed = await assign(w, MAKES, member="Other", tools=[MAKE])
    assert failed and "only when the owner allowed" in message, message


async def test_consultation_routes_to_chat_with_thinking_room_and_explicit_override(
    runner_env, tmp_path,  # noqa: F811
):  # noqa: F811
    from nous.llm.directory import Directory
    from nous.llm.jobs import Choice
    from nous.llm.router import Router

    w = await allowed(runner_env, tmp_path, MAKE)
    directory = Directory(w.env.settings, w.db)
    directory.claude, directory.revision = True, 1
    directory.profile.choices["chat"] = Choice(model="claude-chat")
    directory.profile.choices["subtask"] = Choice(model="claude-worker")
    calls = []

    class Thinking(Client):
        async def call(self, payload, call_context=None):
            calls.append((payload["model"], payload["max_tokens"], call_context))
            reply = await super().call(payload, call_context)
            reply.usage["output_tokens"] += 600
            if payload["max_tokens"] < 640:
                reply.stop_reason = "max_tokens"
            return reply

    lead = tools(w, client=Router(directory, Thinking({"decision": "advice", "reason": "Check the size."})))
    text, error = await lead.ask_nous(**REQUEST, fault=True)
    assert not error and "Check the size." in text, text
    [(model, maximum, context)] = calls
    assert model == directory.selected("chat") == "claude-chat"
    assert maximum == 4000 and context.job == "goal_help" and context.effort == "low"
    assert context.goal_root == w.root.id and (await needs(w))[0].tokens == 1540
    directory.profile.choices["goal_help"] = Choice(model="claude-other", effort="medium")
    assert directory.selected("goal_help") == "claude-other"


async def test_a_reported_fault_is_not_answered_with_the_same_tool(
    runner_env, tmp_path, released, monkeypatch,  # noqa: F811
):  # noqa: F811
    w = await allowed(runner_env, tmp_path, MAKE, **APPROVAL)
    await permit(w)
    lead = tools(w)
    consult = AsyncMock(return_value=("advice", "Report the key file and go on without it."))
    monkeypatch.setattr(helpdesk, "consult", consult)
    req = {**REQUEST, "tool": "bash", "server": True}
    text, _ = await lead.ask_nous(**req)
    assert "type Server" in text and not consult.await_count
    for _ in range(2):
        text, error = await lead.ask_nous(**req, fault=True)
        assert not error and "key file" in text, text
    assert consult.await_count == 1


async def test_refusal_cannot_be_reworded(runner_env, tmp_path):  # noqa: F811
    req = {**REQUEST, "tool": MAKE, "target": TARGET}
    w = await allowed(runner_env, tmp_path, MAKE, steps=([use("ask_nous", **req)], [ASK]))
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    await w.cont.decide_proposal(proposal.id, approve=False, actor="owner")
    lead = tools(w, arrival_n=2)
    lead.ask_owner = AsyncMock()
    text, _ = await lead.ask_nous(**{**req, "step": "Try again", "need": "Upload", "fault": True})
    assert "declined" in text
    lead.ask_owner.assert_not_awaited()


async def test_standing_destination_allows_a_later_version_but_not_a_duplicate(
    runner_env, tmp_path, monkeypatch,  # noqa: F811
):  # noqa: F811
    from test_goal_teams_assign import finish

    req = {**REQUEST, "tool": MAKE, "target": TARGET}
    w = await allowed(runner_env, tmp_path, MAKE, steps=([use("ask_nous", **req)], [ASK]))
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    await w.cont.decide_proposal(proposal.id, approve=True, actor="owner", standing=True)
    lead = tools(w, arrival_n=2)
    lead.ask_owner = AsyncMock()
    monkeypatch.setattr(helpdesk, "consult", AsyncMock(return_value=("help", "Ready")))
    await lead.ask_nous(**req)
    assert len(await runs(w)) == 1
    await finish(w, (await runs(w))[0])
    text, error = await lead.ask_nous(**{**req, "step": "Second version"})
    assert not error and len(await runs(w)) == 2, text
    lead.ask_owner.assert_not_awaited()


async def test_unrelated_read_and_existing_owner_grant_keep_working(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_tools import FIND

    req = {**REQUEST, "tool": MAKE, "target": TARGET}
    w = await allowed(runner_env, tmp_path, MAKE, FIND, steps=([use("ask_nous", **req)], [ASK]))
    await turn(w, client=Client())
    [proposal] = await proposals(w)
    await w.cont.decide_proposal(proposal.id, approve=True, actor="owner", standing=True)
    ctx = SimpleNamespace(root_intention_id=w.root.id, team_task=None)
    assert (await w.store.get(w.goal.id)).targets
    await helpdesk.check_service(w.db, w.env.settings, ctx, FIND, {"url": "another.example.org"})
    await helpdesk.check_service(w.db, w.env.settings, ctx, FIND, {"action": "payment"})
    with pytest.raises(GoalRefused):
        await helpdesk.check_service(w.db, w.env.settings, ctx, MAKE, {"url": "another.example.org"})
    with pytest.raises(GoalRefused):
        await helpdesk.check_service(w.db, w.env.settings, ctx, FIND, {"action": "deploy", "site": "other.example.org"})


async def test_two_different_open_cards_survive_the_first_approval(runner_env, tmp_path):  # noqa: F811
    steps = [
        [use("ask_nous", **REQUEST, tool=MAKE, target={**TARGET, "where": site})]
        for site in ("first.example.org", "second.example.org")
    ]
    w = await allowed(runner_env, tmp_path, MAKE, steps=(*steps, [ASK]))
    await turn(w, client=Client())
    cards = await proposals(w)
    assert len(cards) == 2
    for card in cards:
        result = await w.cont.decide_proposal(card.id, approve=True, actor="owner", standing=True)
        assert result.state == "executed", result
    assert len((await w.store.get(w.goal.id)).targets) == len(await runs(w)) == 2


@pytest.mark.parametrize("helper", [False, True])
async def test_standing_browser_and_revocation(runner_env, tmp_path, helper):  # noqa: F811
    from test_goal_teams_assign import OUT, assign, set_goal

    from nous.storage.models import TeamTask

    w = await allowed(runner_env, tmp_path)
    w.env.settings._goal_resource_mode = "on"
    await set_goal(w, mode="contained", standing_resources=True, mix_private_web=False)
    name = "browser_task"
    message, failed = await assign(w, OUT, tools=[name])
    assert not failed, message
    [run] = await runs(w)
    ctx = ExecutionContext.for_subtask(run, "browser")
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status="running"))
        if helper:
            need = GoalNeed(agent_id=w.agent, goal_id=w.goal.id, session_id=w.row.id, fingerprint="browser",
                            category=1, spec={"tool": name}, state="started")
            s.add(need)
            await s.flush()
            await s.execute(update(TeamTask).where(TeamTask.run_id == run.id).values(help_id=need.id))
        await s.commit()
    await helpdesk.check_service(w.db, w.env.settings, ctx, name, {})
    await w.store.grant_tool(w.goal.id, name, None, actor="owner", proof="owner")
    await w.store.revoke_tool(w.goal.id, name, actor="owner", proof="owner")
    with pytest.raises(GoalRefused, match="browser"):
        await helpdesk.check_service(w.db, w.env.settings, ctx, name, {})
