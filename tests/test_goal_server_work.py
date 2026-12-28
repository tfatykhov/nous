"""Server permissions are checked at approval, assignment and dispatch."""

import asyncio
import os
from functools import partial
from types import SimpleNamespace

import pytest
from f099_support import claim, env_factory, record, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from test_goal_commands_store import _draft, _store
from test_goal_teams_assign import OUT, assign, rows, runs
from test_goal_teams_tools import allowed, registry  # noqa: F401

from nous.api.builtin_tools import bash_tool
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher
from nous.goals import server_work as server
from nous.goals.grants import GoalToolGrants
from nous.goals.store import GoalRefused
from nous.storage.models import Goal, Subtask, TeamMessage


@pytest.fixture
def released(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "account", lambda: SimpleNamespace(pw_uid=os.getuid()))
    folder = tmp_path / "secrets"
    folder.mkdir()
    (folder / "paint.env").write_text("PAINT_KEY=chosen-demo-value")
    (folder / "paper.env").write_text("PAPER_TOKEN=unused-demo-value")
    (folder / "folder.env").mkdir()
    (folder / "alias.env").symlink_to(folder / "paint.env")
    return folder


async def test_explicit_environment_and_redaction(released, tmp_path, monkeypatch, caplog):
    assert server.released(tmp_path, os.getuid()) == ["paint", "paper"]
    assert server.released(tmp_path, os.getuid() + 1) == []
    for k in ("GITHUB_TOKEN", "GH_TOKEN", "NOUS_READER_DB_PASSWORD", "DB_PASSWORD", "PAPER_TOKEN"):
        monkeypatch.setenv(k, "unused-demo-value")
    request = server.Request(keys=["paint"], cents=0).model_dump()
    assert server.environment(tmp_path, request) == {"PAINT_KEY": "chosen-demo-value"}
    result = await bash_tool(
        'printf "%s" "$PAINT_KEY"; printf "%s" "$PAINT_KEY" >&2; '
        'test -z "$PGPASSWORD$GH_TOKEN$GITHUB_TOKEN$PAPER_TOKEN"',
        _lineage=True,
        _goal_commands=True,
        _server_access=request,
        _workspace_dir=str(tmp_path),
    )
    assert "Exit code: 0" in str(result) and str(result).count("[redacted]") == 2
    assert "demo-value" not in str(result) + caplog.text
    (released / "paint.env").unlink()
    (released / "paint.env").symlink_to(released / "paper.env")
    with pytest.raises(OSError):
        server.environment(tmp_path, request)


def test_key_files_as_people_write_them(released, tmp_path):
    (released / "lower.env").write_text("lower_key=demo-a\n")
    (released / "home.env").write_text("# note\nHOME_URL=http://demo\nHOME_TOKEN=demo-b\nLD_KEY=demo-c\nBASH_ENV=x\n")
    for name, text in dict(blank="BLANK_KEY=", plain="PLAIN_URL=x", loader="ld_key=x", twice="A_KEY=1\nA_KEY=2").items():
        (released / f"{name}.env").write_text(text)
    assert server.released(tmp_path, os.getuid()) == ["home", "lower", "paint", "paper"]
    request = server.Request(keys=["home", "lower"], cents=0).model_dump()
    assert server.environment(tmp_path, request) == {"HOME_TOKEN": "demo-b", "lower_key": "demo-a"}


@pytest.mark.postgres_only
async def test_new_approval_needs_a_separate_account_and_current_revision(db, monkeypatch, tmp_path):
    store = _store(db, workspace_dir=str(tmp_path))
    draft = await _draft(store)
    req = server.Request(cents=0)
    monkeypatch.setattr(server, "account", lambda: None)
    with pytest.raises(GoalRefused, match="separate"):
        await store.approve(draft.id, actor="owner", proof="owner", server=req, revision=draft.updated_at)
    monkeypatch.setattr(server, "account", lambda: SimpleNamespace(pw_uid=os.getuid()))
    await store.extend_deadline(draft.id, actor="owner", days=1)
    with pytest.raises(GoalRefused, match="changed"):
        await store.approve(draft.id, actor="owner", proof="owner", server=req, revision=draft.updated_at)
    for item in (await store.get(draft.id), await _draft(store)):
        active = await store.approve(item.id, actor="owner", proof="owner", server=req, revision=item.updated_at)
        assert active.mode_until == active.deadline_at and active.server_access["generation"]


@pytest.mark.postgres_only
@pytest.mark.parametrize("timing", [{}, {"minutes": 180}])
async def test_server_member_uses_only_its_goal_and_returns_to_its_lead(runner_env, released, tmp_path, timing):  # noqa: F811
    w = await allowed(
        runner_env,
        tmp_path,
        goal_commands_enabled=True,
        owner_entry_mode="enforce",
        mcp_client_ui_secret_sha256="ab" * 32,
    )
    task = {k: v for k, v in OUT.items() if k != "tools"} | {"type": "Server"}
    why, error = await assign(w, task)
    assert error and server.OFF in why, why
    goal = await w.store.get(w.goal.id)
    req = server.Request(keys=["paint"], needed=["ink"], cents=500)
    active = await w.store.allow_server(goal.id, req, actor="owner", proof="proxy", revision=goal.updated_at)
    assert active.mode_until == active.deadline_at
    assert (await assign(w, task, tools=["bash", "read_file"]))[1]
    said, error = await assign(w, task, **timing)
    assert not error, said
    [member] = await rows(w)
    [run] = await runs(w)
    assert run.timeout_seconds == (10800 if timing else w.env.settings.subtask_default_timeout)
    ctx = ExecutionContext.for_subtask(run, "server-task")
    assert ctx.worker_tools == frozenset(server.TOOLS)
    assert ctx.root_intention_id == w.root.id == member.root_id
    assert member.side == "out" and "demo-value" not in run.task
    from nous import team_task
    from nous.goals.team_work import task_loader

    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == run.id).values(status="running"))
        await s.commit()
    team_task.set_task_loader(task_loader(w.db, w.agent, w.env.settings))
    try:
        prompt = await team_task.run_block(w.env.settings, run, ctx.team_task)
        assert ("You have 180 minutes" in prompt) == bool(timing)
        assert "Missing keys: ink" in prompt and "demo-value" not in prompt
    finally:
        team_task.set_task_loader(None)
    view = GoalToolGrants(w.db, w.env.settings, commands=True)
    assert await view.refresh()
    assert view.commands_for(ctx).goal_id == goal.id
    dispatcher = ToolDispatcher()
    dispatcher.server_authorize = partial(server.authorize, w.db, w.env.settings)
    dispatcher.register("bash", partial(bash_tool, _workspace_dir=str(tmp_path)), {"type": "object", "properties": {}})

    async def invoke():
        return await dispatcher.dispatch(
            "bash", {"command": 'printf "%s" "$PAINT_KEY"'}, context=ctx, goal_commands=True
        )

    result, error = await invoke()
    assert not error and "[redacted]" in result, result
    async with w.db.session() as s:
        lines = await s.scalars(select(TeamMessage.body).where(TeamMessage.goal_id == goal.id))
        assert any(active.server_access["generation"] in line and "demo-value" not in line for line in lines)
    if timing:
        from nous.handlers.subtask_executor import _timed_turn

        async def command():
            return await dispatcher.dispatch(
                "bash", {"command": "echo $$ > running.pid; sleep 60"}, context=ctx, goal_commands=True
            )

        running = asyncio.create_task(_timed_turn(w.env.heart.subtasks, run.id, command))
        async with asyncio.timeout(5):
            while not (tmp_path / "running.pid").exists():
                await asyncio.sleep(0.02)
    await w.store.pause(goal.id, actor="owner")
    if timing:
        with pytest.raises(team_task.TeamTaskError, match="goal stopped"):
            await asyncio.wait_for(running, 10)
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "running.pid").read_text()), 0)
    assert (await invoke())[1]
    await w.store.resume(goal.id, actor="owner")
    assert not (await invoke())[1]
    async with w.db.session() as s:
        await s.execute(update(Goal).where(Goal.id == goal.id).values(memory_companies=["Claude"]))
        await s.commit()
    assert await server.model_allowed(w.db, w.env.settings, w.root.id, "claude-background")
    assert not await server.model_allowed(w.db, w.env.settings, w.root.id, "OtherServer/model")
    await w.store.return_to_contained(goal.id, actor="owner")
    assert not await server.model_allowed(w.db, w.env.settings, w.root.id, "OtherServer/model")
    assert (await invoke())[1]
    from f099_support import intention_of

    child = await intention_of(w.env, "subtask", run.id)
    await record(w.env, child, body="Report finished")
    assert child.id in {i.id for i in (await claim(w.env, w.root.id)).intentions}


@pytest.mark.postgres_only
async def test_server_form_rechecks_revision_keys_and_live_limit(db, released, tmp_path):
    from test_goal_commands_routes import _env

    w = _env(db, workspace_dir=str(tmp_path))
    offer = (await w.call("GET", "/goals/options")).json()["server"]
    assert offer["keys"] == ["paint", "paper"] and "demo-value" not in str(offer)
    goal = await _draft(w.store)
    path = f"/goals/{goal.id}"
    choice = {"keys": ["paint"], "needed": ["ink"], "cents": 100}
    data = {"server": choice, "revision": goal.updated_at.isoformat()}
    assert (await w.call("POST", path + "/approve", json={"server": choice})).status_code == 409
    response = await w.call("POST", path + "/approve", json=data)
    assert response.status_code == 200, response.text
    active = response.json()
    assert active["server"]["keys"] == ["paint"] and "demo-value" not in str(active)
    assert active["server_cost"]["known"] == 0 and "contained" in active["actions"]
    assert (await w.call("POST", path + "/contained", json={})).status_code == 200
    assert (await w.call("POST", path + "/commands", json=data)).status_code == 409
    data["revision"] = (await w.store.get(goal.id)).updated_at.isoformat()
    released.joinpath("paint.env").unlink()
    assert (await w.call("POST", path + "/commands", json=data)).status_code == 409
    choice["keys"] = []
    assert (await w.call("POST", path + "/commands", json=data)).status_code == 200
    w.settings.goal_server_max_goals = 1
    other = await _draft(w.store)
    with pytest.raises(GoalRefused, match="already allowed"):
        await w.store.approve(
            other.id, actor="owner", proof="proxy", server=server.Request(cents=0), revision=other.updated_at
        )


async def test_backup_company_is_checked_before_retry(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    from nous.llm import chat
    from nous.llm.router import ProviderError, Router
    from nous.observability.model_calls import CallContext

    directory = Mock(revision=1)
    router = Router(directory, Mock(call=AsyncMock(side_effect=TimeoutError())))
    ctx = CallContext(goal_root=uuid4(), purpose="subtask")
    router.goal_model_allowed = AsyncMock(side_effect=[True, False])
    router._turns = lambda *args: [
        ({"model": "claude-example"}, ctx, "elsewhere/model"),
        ({"model": "elsewhere/model"}, ctx, None),
    ]
    backup = AsyncMock()
    monkeypatch.setattr(chat, "complete_turn", backup)
    with pytest.raises(ProviderError, match="company"):
        await router.call({"model": "claude-example"}, call_context=ctx)
    assert router.goal_model_allowed.await_count == 2
    backup.assert_not_called()


@pytest.mark.postgres_only
async def test_server_card_states_the_scope_before_start(db, released, tmp_path):
    from test_goal_chat_drafts import PLAN, chat
    from test_goal_commands_routes import _env

    from nous.goals import chat_drafts

    w = _env(db, workspace_dir=str(tmp_path), companion_chat_enabled=True)
    prepare = await chat(db, w)
    result, error = await prepare(**PLAN, server={"keys": ["paint"], "cents": 420})
    assert not error, result
    [draft] = await w.store.list()
    assert draft.server_access is None
    summary = chat_drafts.summary(draft)
    for required in (server.RULES, server.MONEY, server.STOP, server.KEYS, "paint", "$4.20"):
        assert required in summary
    assert "demo-value" not in summary
    await chat_drafts.choose(
        db, w.settings, draft.chat_offer["nonce"], "start", proof="companion", session=draft.chat_offer["session"]
    )
    assert (await w.store.get(draft.id)).server_access["keys"] == ["paint"]


async def test_missing_requested_key_can_arrive_later_and_reader_output_is_preserved(released, tmp_path, monkeypatch):
    access = server.Request(needed=["ink"], cents=0, memories=True, companies=["Claude"]).model_dump()
    monkeypatch.setattr(
        server.utils,
        "agent_command_env",
        lambda: {
            "PGUSER": "nous",
            "PGDATABASE": "notes",
            "PGHOST": "local",
            "PGPORT": "5432",
            "PGPASSWORD": "reader-demo",
        },
    )

    async def command():
        return str(
            await bash_tool(
                'echo "$PGUSER $PGDATABASE $PGHOST $PGPORT $PGPASSWORD $INK_KEY"',
                _lineage=True,
                _goal_commands=True,
                _server_access=access,
                _workspace_dir=str(tmp_path),
            )
        )

    assert "nous notes local 5432 [redacted]" in await command()
    (released / "ink.env").write_text("INK_KEY=new-demo")
    assert "5432 [redacted] [redacted]" in await command()
    (released / "ink.env").write_text("BAD=private-demo")
    message = await command()
    assert "ink" in message and "private-demo" not in message
    (released / "ink.env").write_text("INK_KEY=new-demo\nBad entry !")
    assert "ink" in await command()
    (released / "ink.env").unlink()
    (released / "ink.env").symlink_to(released / "absent.env")
    assert "ink" in await command()


def test_server_refusals_follow_command_setting():
    from nous.api import tool_policy

    for on in (True, False):
        settings = SimpleNamespace(goal_commands_enabled=on)
        for message in (tool_policy.server_path(settings), tool_policy.team_proposal_refusal("bash", settings)):
            assert ("goal page" in message) is on
            assert ("does not allow" in message) is not on


@pytest.mark.postgres_only
async def test_chat_draft_on_goal_page_uses_reviewed_settings_and_old_contained_update(db, released, tmp_path):
    from test_goal_chat_drafts import PLAN, chat
    from test_goal_commands_routes import _env

    from nous.goals import chat_drafts

    w = _env(db, workspace_dir=str(tmp_path), companion_chat_enabled=True, subtask_hardening_enabled=True)
    w.settings._coordinator_mode = w.settings._worker_options_mode = "on"
    prepare = await chat(db, w)
    result, error = await prepare(
        **PLAN, team=True, sandbox=True, internet="open", server={"keys": ["paint"], "cents": 50}
    )
    assert not error, result
    [draft] = await w.store.list()
    await chat_drafts.choose(
        db, w.settings, draft.chat_offer["nonce"], "later", proof="companion", session=draft.chat_offer["session"]
    )
    path = f"/goals/{draft.id}"
    detail = (await w.call("GET", path)).json()
    choices = detail["chat_choices"]
    assert choices["team"] and choices["sandbox"] and choices["internet"] == "open"
    server_body = choices.pop("server")
    assert server_body["keys"] == ["paint"] and draft.chat_offer["nonce"] not in str(detail)
    server_body["cents"] = 100
    choices["internet"] = "off"
    data = dict(chat_choices=choices, revision=detail["updated_at"], server=server_body)
    assert (
        await w.call("POST", path + "/approve", json={**data, "revision": draft.updated_at.isoformat()})
    ).status_code == 409
    response = await w.call("POST", path + "/approve", json=data)
    assert response.status_code == 200, response.text
    goal = await w.store.get(draft.id)
    assert goal.team and goal.sandbox_net == "off" and goal.server_access["cents"] == 100
    with pytest.raises(GoalRefused):
        await w.store.extend_deadline(goal.id, actor="agent", days=1)
    extended = await w.store.extend_deadline(goal.id, actor="owner", days=1)
    assert extended.mode_until == extended.deadline_at > goal.deadline_at
    async with db.session() as s:
        await s.execute(
            update(Goal).where(Goal.id == goal.id).values(mode="contained", mode_until=None, mode_hours=None)
        )
        await s.commit()
    assert "server" not in (await w.call("GET", path)).json()


@pytest.mark.postgres_only
async def test_draft_defaults_and_rechecks_model_companies(db, released, tmp_path, monkeypatch):
    from test_goal_chat_drafts import PLAN, chat
    from test_goal_commands_routes import _env

    w = _env(db, workspace_dir=str(tmp_path), companion_chat_enabled=True, subtask_hardening_enabled=True)
    w.settings._coordinator_mode = w.settings._worker_options_mode = "on"
    monkeypatch.setenv("NOUS_READER_DB_PASSWORD", "reader-demo")
    monkeypatch.setattr(server, "override", lambda s, job, default: "Lead/model")
    monkeypatch.setattr(server.worker_options, "model_for", lambda s, difficulty: "claude-example")
    prepare = await chat(db, w)
    result, error = await prepare(**PLAN, team=True, server={"memories": True, "cents": 0})
    assert not error, result
    [draft] = await w.store.list()
    assert draft.chat_offer["server"]["companies"] == ["Claude", "Lead"] == server.options(w.settings)["team"]
    for company, missing in [("Claude", "Lead"), ("Lead", "Claude")]:
        with pytest.raises(GoalRefused, match=missing):
            await w.store.approve(
                draft.id,
                actor="owner",
                proof="proxy",
                revision=draft.updated_at,
                chat_choices={"team": True, "sandbox": False, "internet": "off"},
                server=server.Request(memories=True, companies=[company], cents=0),
            )


@pytest.mark.postgres_only
async def test_helper_companies_are_named_and_brief_check_inherits_the_goal(
    runner_env, tmp_path, released, monkeypatch,  # noqa: F811
):  # noqa: F811
    from unittest.mock import AsyncMock

    from test_goal_teams_assign import Client

    from nous.judge import brief_judge
    from nous.llm.directory import Directory
    from nous.llm.jobs import Choice
    from nous.llm.router import Router
    from nous.observability.model_calls import CallContext, goal_scope, scoped_call

    w = await allowed(runner_env, tmp_path)
    settings = w.env.settings
    directory = Directory(settings, w.db)
    directory.revision, directory.claude = 1, True
    settings._model_providers = directory
    settings._goal_review_enabled = True
    mapping = {"brief_judge": "Proof", "file_analysis": "Reading", "goal_help": "Main", "goal_review": "Review"}
    original = server.override
    monkeypatch.setattr(server, "override", lambda s, job, default: mapping[job] + "/small" if job in mapping
                        else original(s, job, default))
    monkeypatch.setenv("NOUS_READER_DB_PASSWORD", "test-reader")
    companies = server.required(settings, True)
    assert set(mapping.values()).issubset(companies)
    with pytest.raises(ValueError, match="Proof"):
        server.approved(server.Request(memories=True, cents=0, companies=[v for v in companies if v != "Proof"]),
                        settings, team=True)
    server.approved(server.Request(memories=True, cents=0, companies=companies), settings, team=True)
    directory.profile.choices["brief_judge"] = Choice(model="claude-check")
    client = Client()
    router = Router(directory, client)
    router.goal_model_allowed = AsyncMock(return_value=False)
    payload = brief_judge.BriefPayload("Build", "Checked", "Editor", "List", "Ready", "Inspect the output")
    async with goal_scope(w.root.id):
        refused = await brief_judge.check_brief(router, "claude-check", payload)
        assert refused.result == "unavailable" and not client.payloads
        router.goal_model_allowed.assert_awaited_with(w.root.id, "claude-check")
        router.goal_model_allowed.return_value = True
        assert (await brief_judge.check_brief(router, "claude-check", payload)).result == "clean"
    assert scoped_call(CallContext()).goal_root is None
