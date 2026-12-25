"""Synthetic calls only. SMTP is replaced before the dispatcher is built."""

import asyncio
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text

from nous.api.builtin_tools import register_builtin_tools
from nous.api.call_outcome import CallOutcome
from nous.api.email_tools import register_email_tools
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher, create_programmatic_tools
from nous.autonomy.store import AutonomyStore
from nous.config import Settings
from nous.observability.action_check_report import report
from nous.observability.action_checks import ActionWatch, Attempt
from nous.observability.deletions import deletion
from nous.observability.recording import BoundedWriter
from nous.observability.tool_calls import ToolCallRecorder

MARK = "private-marker"
OWNER = MARK + "@example.org"
MAIL = {"subject": MARK, "body": MARK, "to": OWNER}
CTX = ExecutionContext(kind="interactive", session_id="test")


@pytest.mark.parametrize(
    "code,expected",
    [
        ("rm 'tmp/has spaces'", ("allow", "temp_folder")),
        ("rm -f tmp/a 2>/dev/null", ("allow", "temp_folder")),
        ("rm -rf tmp/a > /dev/null 2>&1", ("allow", "temp_folder")),
        ("rm tmp/a >> log 2> errors < input", ("allow", "temp_folder")),
        ("rm 'tmp/a > b' 2>>log", ("allow", "temp_folder")),
        ("rm tmp/a # x\nls /", ("allow", "temp_folder")),
        ("cat <<'EOF'\nrm /\nEOF", None),
        ("cat <<-EOF\nrm /\nEOF\nrm tmp/a", ("allow", "temp_folder")),
        ("for f in a; do rm tmp/a; done", ("allow", "temp_folder")),
        ("if ok; then rm tmp/a; fi", ("allow", "temp_folder")),
        ("if ok; then true; else rm tmp/a; fi", ("allow", "temp_folder")),
        ("{ rm tmp/a; }", ("allow", "temp_folder")),
        ("(rm tmp/a)", ("allow", "temp_folder")),
        ("timeout 5 rm tmp/a", ("allow", "temp_folder")),
        ("nohup rm tmp/a", ("allow", "temp_folder")),
        ("env VAR=1 rm tmp/a", ("allow", "temp_folder")),
        ("sudo -u user rm tmp/a", ("allow", "temp_folder")),
        ("VAR=1 rm tmp/a", ("allow", "temp_folder")),
        ("xargs rm", ("cannot_tell", "dynamic_target")),
        ("xargs -I{} rm tmp/{}", ("cannot_tell", "dynamic_target")),
        ("rm /tmp/example", ("allow", "system_temp")),
        ("rm -rf /tmp", ("stop", "protected_folder")),
        ("rm /tmp/example*", ("stop", "wide_pattern")),
        ("cd tmp && rm a", ("allow", "temp_folder")),
        ("cd tmp; rm a; unlink ../b", ("stop", "outside")),
        ("rmdir tmp/stale", ("allow", "temp_folder")),
        ("rm -rf .", ("stop", "protected_folder")),
        ("rm -rf /", ("stop", "protected_folder")),
        ("rm -rf ~", ("stop", "protected_folder")),
        ("rm -rf tmp/project", ("stop", "protected_folder")),
        ("rm -rf tmp/project/.git", ("stop", "protected_folder")),
        ("rm tmp/link/child", ("stop", "link_outside")),
        ("rm tmp/*", ("stop", "wide_pattern")),
        ('rm "$file"', ("cannot_tell", "dynamic_target")),
        ("find . -type f -delete", ("stop", "wide_pattern")),
        ("find tmp -exec rm {} \\;", ("stop", "wide_pattern")),
        ("git clean -fd", ("stop", "wide_pattern")),
        ("git -C tmp/project clean -fd", ("stop", "wide_pattern")),
        ("git clean -nd", None),
        ("Remove-Item -Recurse -Force 'tmp/old files'", ("allow", "temp_folder")),
        ("pwsh -Command 'Remove-Item /'", ("stop", "protected_folder")),
        ("bash run.sh", ("cannot_tell", "script")),
        ("python run.py", ("cannot_tell", "script")),
        ("docker run --rm image", None),
        ("git rm --cached a", None),
        ("grep rm file", None),
        ("echo 'rm /' # rm a", None),
        ("printf 'rm a'", None),
    ],
)
def test_commands(tmp_path, code, expected):
    (tmp_path / "tmp/project/.git").mkdir(parents=True)
    (tmp_path / "tmp/link").symlink_to(tmp_path.parent)
    assert deletion(code, tmp_path, CTX) == expected


@pytest.mark.parametrize(
    "code,expected",
    [
        ("os.remove('/etc/example')", ("stop", "outside")),
        ("shutil.rmtree('/')", ("stop", "protected_folder")),
        ("from os import unlink as drop; drop(target)", ("cannot_tell", "dynamic_target")),
        ("import os as x; x.rmdir(path='/')", ("stop", "protected_folder")),
        ("Path('/').unlink()", ("stop", "protected_folder")),
        ("sys.path.remove('x')", None),
        ("self.items.remove('a')", None),
        ("subprocess.run(['rm', '/'])", ("cannot_tell", "dynamic_target")),
        ("from subprocess import call as go; go(cmd)", ("cannot_tell", "dynamic_target")),
        ("import subprocess as sub; sub.Popen(cmd)", ("cannot_tell", "dynamic_target")),
        ("things.remove('rm')", None),
        ("print('os.remove(x)')", None),
    ],
)
def test_python(tmp_path, code, expected):
    assert deletion(code, tmp_path, CTX, python=True) == expected


def test_system_temp_link_out_and_workspace_boundaries():
    with tempfile.TemporaryDirectory(dir="/tmp") as base:
        link = Path(base) / "link"
        link.symlink_to("/")
        assert deletion(f"rm {link}/example", "/workspace", CTX) == ("stop", "link_outside")
        assert deletion("rm important", base, CTX) == ("stop", "outside")
        assert deletion("rm tmp/file", base, CTX) == ("allow", "temp_folder")


def test_job_and_box(tmp_path):
    root = uuid4()
    ctx = ExecutionContext(kind="subtask", root_intention_id=root)
    assert deletion(f"rm intentions/{root}/out", tmp_path, ctx) == ("allow", "job_folder")
    for command in ("rm file", "rm -rf /", "rm *", "git clean -fd", "find . -delete"):
        assert deletion(command, tmp_path, ctx, remote=True) == ("cannot_tell", "remote_target")


def test_team_job_excludes_inputs_and_other_members(tmp_path):
    from tests.test_box_tools import member

    for ctx in (member(()), member()):
        folder = ctx.write_folder
        assert deletion(f"rm {folder.path}/out", tmp_path, ctx) == ("allow", "job_folder")
        assert deletion(f"rm {folder.path}/../other/out", tmp_path, ctx) == ("stop", "outside")
        if folder.closed:
            assert deletion(f"rm {folder.path}/{folder.closed}/in", tmp_path, ctx) == ("stop", "outside")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr("nous.api.email_tools._send_email_sync", lambda *args: sent.append(args) or {})
    settings = Settings(
        _env_file=None,
        workspace_dir=str(tmp_path),
        agent_id=str(uuid4()),
        action_check_mode="watch_only",
        email=OWNER,
        email_user=OWNER,
        email_password="dummy",
        email_allowlist=f"{OWNER},cc@example.org",
        email_content_gate="off",
        email_max_per_hour=100,
        tool_call_log_enabled=False,
    )
    settings._owner_addresses = (OWNER,)
    dispatcher = ToolDispatcher()
    register_builtin_tools(dispatcher, settings)
    register_email_tools(dispatcher, settings)
    python = create_programmatic_tools(None, None, settings)["run_python"]
    dispatcher.register("run_python", python, {"type": "object", "properties": {"code": {"type": "string"}}})
    return dispatcher, settings, sent


async def rows(db, watch):
    await watch.writer.drain(3)
    async with db.session() as session:
        return (
            (
                await session.execute(
                    text("SELECT * FROM nous_system.action_checks WHERE agent_id=:a ORDER BY checked_at"),
                    {"a": watch.settings.agent_id},
                )
            )
            .mappings()
            .all()
        )


@pytest.mark.postgres_only
async def test_live_switch_privacy_and_report(db, tools, tmp_path, capsys):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    store = AutonomyStore(None, settings)
    store._set("action_check_mode", "off")
    assert not (await d.dispatch("send_email", MAIL))[1]
    assert not await rows(db, watch)
    store._set("action_check_mode", "watch_only")
    for args in [MAIL, dict(MAIL, cc="cc@example.org")]:
        assert not (await d.dispatch("send_email", args))[1]
    for name in ("bash", "run_python"):
        target = tmp_path / MARK
        target.write_text(MARK)
        args = {"command": "rm " + MARK} if name == "bash" else {"code": f"import os; os.remove({str(target)!r})"}
        result = await d.dispatch(name, args)
        assert not result[1], result
        assert not target.exists()
    found = await rows(db, watch)
    assert len(sent) == 3
    assert [r.reason for r in found] == ["owner", "recipient_list", "outside", "outside"]
    assert all(r.tool_call_id is None and r.outcome == "ran" for r in found)
    assert MARK not in str(found) and "cc@example.org" not in str(found)
    await report(db, settings.agent_id, 14)
    output = capsys.readouterr().out
    assert MARK not in output and "outside" in output and f"{found[-1].id}/-" in output


@pytest.mark.postgres_only
async def test_report_counts_without_scripts(db, capsys):
    agent = str(uuid4())
    async with db.session() as session:
        for kind, verdict, reason, tool in [
            ("deletion", "stop", "outside", "bash"),
            ("deletion", "stop", "outside", "run_python"),
            ("deletion", "stop", "outside", None),  # no linked call
            ("deletion", "cannot_tell", "script", "bash"),
            ("email", "allow", "owner", None),
        ]:
            call = uuid4() if tool else None
            if tool:
                await session.execute(
                    text("""
                        INSERT INTO nous_system.tool_call_log
                        (id, agent_id, call_index, work_kind, tool_name, tool_name_called, outcome)
                        VALUES (:id, :a, 0, 'conversation', :tool, :tool, 'ok')
                    """),
                    {"id": call, "a": agent, "tool": tool},
                )
            await session.execute(
                text("""
                    INSERT INTO nous_system.action_checks
                    (agent_id, checked_at, kind, verdict, reason, work_kind, outcome, duration_ms, tool_call_id)
                    VALUES (:a, now(), :kind, :verdict, :reason, 'conversation', 'ran', 1, :call)
                """),
                {"a": agent, "kind": kind, "verdict": verdict, "reason": reason, "call": call},
            )
        await session.commit()
    await report(db, agent, 14)
    _, *lines, unknown = capsys.readouterr().out.splitlines()
    assert [line.split("  ")[:6] for line in lines] == [
        ["deletion", "cannot_tell", "script", "conversation", "1", "0"],
        ["deletion", "stop", "outside", "conversation", "3", "2"],
        ["email", "allow", "owner", "conversation", "1", "1"],
    ]
    assert unknown.endswith(": 1")


@pytest.mark.postgres_only
@pytest.mark.parametrize("failure", ["exception", "timeout"])
async def test_observer_failure_preserves_the_call(db, tools, monkeypatch, failure):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    settings.action_check_mode = "off"
    monkeypatch.setattr("nous.api.email_tools.make_msgid", lambda **kw: "<test@example.org>")
    baseline = await d.dispatch("send_email", MAIL)
    settings.action_check_mode = "watch_only"

    async def fail(*args):
        if failure == "timeout":
            await asyncio.sleep(5)
        raise RuntimeError(MARK)

    monkeypatch.setattr(Attempt, "email", fail)
    start = time.monotonic()
    assert await d.dispatch("send_email", MAIL) == baseline
    assert time.monotonic() - start < 0.2
    assert len(sent) == 2
    assert sent[0][1] == sent[1][1] and sent[0][2].as_bytes() == sent[1][2].as_bytes()
    [note] = await rows(db, watch)
    assert note.verdict == "check_failed" and note.duration_ms < 100
    assert note.reason == ("timeout" if failure == "timeout" else "error")
    assert MARK not in str(note)


@pytest.mark.postgres_only
async def test_retry_counts_real_attempts_and_only_remembers_success(db, tools, monkeypatch):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    ctx = ExecutionContext(kind="subtask", subtask_id=uuid4())

    def smtp(*args):
        sent.append(args)
        if len(sent) == 1:
            raise OSError("unavailable")
        return {}

    monkeypatch.setattr("nous.api.email_tools._send_email_sync", smtp)
    for failed in (True, False, False):
        assert (await d.dispatch("send_email", MAIL, context=ctx))[1] is failed
    assert len(sent) == 3
    assert [(r.reason, r.outcome) for r in await rows(db, watch)] == [
        ("owner", "error"),
        ("owner", "ran"),
        ("duplicate", "ran"),
    ]


@pytest.mark.postgres_only
async def test_work_status_and_duplicate(db, tools):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    job = uuid4()
    ctx = ExecutionContext(kind="subtask", subtask_id=job)
    for _ in range(2):
        assert not (await d.dispatch("send_email", MAIL, context=ctx))[1]
    async with db.session() as session:
        await session.execute(
            text("""
            INSERT INTO brain.commitments (agent_id, source_kind, detected_by, promise_text, what, due_at,
                                           status, artifact_kind, artifact_id, dedupe_key)
            VALUES (:a, 'manual', 'manual', 'example', 'example', now(), 'deferred', 'subtask', :job, :job)
        """),
            {"a": settings.agent_id, "job": str(job)},
        )
        await session.commit()
    assert not (await d.dispatch("send_email", dict(MAIL, subject="second"), context=ctx))[1]
    found = await rows(db, watch)
    assert [r.reason for r in found] == ["owner", "duplicate", "commitment_closed"]
    assert len(sent) == 3


@pytest.mark.postgres_only
@pytest.mark.parametrize("path", ["run_turn", "stream_chat", "approved"])
async def test_runner_links_exact_attempt(db, tools, path):
    from tests.test_tool_call_recording import _approved, _drive, _runner

    d, settings, sent = tools
    settings.tool_call_log_enabled = True
    writer = BoundedWriter("test")
    runner, _ = _runner(recorder=ToolCallRecorder(writer, db, settings.agent_id, settings))
    runner.set_dispatcher(d)
    d.action_watch = watch = ActionWatch(db, settings)
    if path == "approved":
        result = await runner.execute_single_call(_approved("send_email"), "send_email", MAIL)
        assert not result.is_error, result
        count = 1
    else:
        await _drive(
            runner, path, [[("first", "send_email", MAIL), ("second", "send_email", dict(MAIL, subject="two"))]]
        )
        count = 2
    await writer.drain(5)
    found = await rows(db, watch)
    assert len(sent) == len(found) == count
    async with db.session() as session:
        ids = await session.scalars(
            text("SELECT id FROM nous_system.tool_call_log WHERE agent_id=:a ORDER BY call_index"),
            {"a": settings.agent_id},
        )
        assert [r.tool_call_id for r in found] == list(ids)
    assert all(r.tool_call_id and r.outcome == "ran" for r in found)


@pytest.mark.postgres_only
async def test_system_temp_reason_is_stored(db, tools):
    d, settings, _ = tools
    d.action_watch = watch = ActionWatch(db, settings)
    with tempfile.TemporaryDirectory(dir="/tmp") as base:
        target = Path(base) / MARK
        target.touch()
        assert not (await d.dispatch("bash", {"command": f"rm {target}"}))[1]
        assert not target.exists()
    [note] = await rows(db, watch)
    assert (note.verdict, note.reason) == ("allow", "system_temp")
    assert MARK not in str(note)


@pytest.mark.postgres_only
async def test_connected_and_team_calls(db, tools):
    from nous.api.box_tools import BOX_RUN_SCHEMA
    from tests.test_box_tools import Box, Checked, member
    from tests.test_mcp_client_manager import _alpha, _manager, _tool

    d, settings, _ = tools
    d.action_watch = watch = ActionWatch(db, settings)
    box = Box()
    d.register("box_run", Checked(box).run, BOX_RUN_SCHEMA)
    assert not (await d.dispatch("box_run", {"command": f"rm {MARK}"}, context=member()))[1]
    assert len(box.calls) == 1
    names = ("list", "delete_file", "delete_profile", "removeFolder", "trash_documents")
    mgr, _, fake = await _manager([_alpha(*(_tool("alpha", name) for name in names))], dispatcher=d)
    try:
        for name in names:
            assert not (await d.dispatch(f"mcp__alpha__{name}", {"q": MARK}))[1]
        assert len(fake.calls) == len(names)
    finally:
        await mgr.close()
    found = await rows(db, watch)
    assert [r.work_kind for r in found] == ["team_member", "conversation", "conversation", "conversation"]
    assert all(r.reason == "remote_target" and r.verdict == "cannot_tell" for r in found)
    assert MARK not in str(found)


@pytest.mark.postgres_only
async def test_scheduled_job_and_retention(db, tools):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    schedule = uuid4()
    async with db.session() as session:
        await session.execute(
            text("""
            INSERT INTO heart.schedules (id, agent_id, task, schedule_type, active, interval_seconds)
            VALUES (:id, :agent, 'example', 'recurring', false, 60)
        """),
            {"id": schedule, "agent": settings.agent_id},
        )
        await session.commit()
    context = ExecutionContext(kind="scheduled", subtask_id=uuid4(), schedule_id=str(schedule))
    assert not (await d.dispatch("send_email", MAIL, context=context))[1]
    [note] = await rows(db, watch)
    assert (note.reason, note.work_kind, len(sent)) == ("schedule_closed", "scheduled", 1)
    async with db.session() as session:
        await session.execute(
            text("""
            UPDATE nous_system.action_checks SET checked_at=now()-interval '61 days' WHERE id=:id
        """),
            {"id": note.id},
        )
        await session.commit()
    assert not (await d.dispatch("send_email", MAIL))[1]
    await watch.writer.drain(3)
    await watch.sweep()
    [recent] = await rows(db, watch)
    assert recent.reason == "owner"


@pytest.mark.postgres_only
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_missing_table_and_failed_file_check_do_not_change_actions(db, tools, tmp_path, monkeypatch, failure):
    import nous.observability.action_checks as checks

    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    original = checks._INSERT
    monkeypatch.setattr(checks, "_INSERT", text("INSERT INTO nous_system.no_such_table DEFAULT VALUES"))
    assert not (await d.dispatch("send_email", MAIL))[1]
    await watch.writer.drain(3)
    assert watch.writer.stats.dropped_error == len(sent) == 1
    monkeypatch.setattr(checks, "_INSERT", original)

    def fail(*args, **kwargs):
        if failure == "timeout":
            time.sleep(0.3)
        raise ValueError(MARK)

    monkeypatch.setattr(checks, "deletion", fail)
    for name, args in [
        ("bash", {"command": f"rm {MARK}"}),
        ("run_python", {"code": f"import os; os.remove({str(tmp_path / MARK)!r})"}),
    ]:
        results = []
        for mode in ("off", "watch_only"):
            settings.action_check_mode = mode
            (tmp_path / MARK).write_text(MARK)
            results.append(await d.dispatch(name, args))
            assert not (tmp_path / MARK).exists()
        assert results[0] == results[1]
    notes = await rows(db, watch)
    assert [(r.verdict, r.reason) for r in notes] == [("check_failed", failure)] * 2
    assert MARK not in str(notes)


@pytest.mark.postgres_only
async def test_setting_is_live_and_logged(db):
    from nous.autonomy.store import AutonomyRefused
    from tests.test_settings_store import _log, _store

    settings, store = await _store(db, str(uuid4()))
    key = "action_check_mode"
    assert settings.action_check_mode == "off"
    assert await store.set_setting(key, "watch_only", "owner")
    assert settings.action_check_mode == "watch_only"
    with pytest.raises(AutonomyRefused):
        await store.set_setting(key, "unknown", "owner")
    assert await store.clear_setting(key, "owner")
    assert settings.action_check_mode == "off"
    assert await _log(db, settings.agent_id) == [(key, None, "watch_only"), (key, "watch_only", None)]


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, "approved"),
        ({"body": "different"}, "changed"),
        ({"to": "cc@example.org"}, "changed"),
        ({"cc": "cc@example.org"}, "changed"),
        ({"attachments": True}, "files_unknown"),
    ],
)
async def test_mail_compared_with_stored_proposal(db, tools, change, expected, tmp_path):
    import json

    from tests.test_tool_call_recording import _approved

    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    ctx = _approved("send_email")
    approved = MAIL.copy()
    if "attachments" in change:
        f = tmp_path / MARK
        f.write_text(MARK)
        approved["attachments"] = change["attachments"] = [str(f)]
    async with db.session() as s:
        await s.execute(
            text("""
            INSERT INTO brain.intentions (id, agent_id, root_id, source_kind, source_id, intent,
                                          origin_kind, wake_policy)
            VALUES (:root,:a,:root,'subtask','test','test','subtask','none')
        """),
            {"a": settings.agent_id, "root": ctx.root_intention_id},
        )
        await s.execute(
            text("""
            INSERT INTO brain.intention_proposals
            (id,agent_id,intention_id,root_id,tool,arguments,rationale,claim_token,state)
            VALUES (:id,:a,:root,:root,'send_email',CAST(:args AS jsonb),'test',gen_random_uuid(),'executing')
        """),
            {
                "id": ctx.proposal_id,
                "a": settings.agent_id,
                "root": ctx.root_intention_id,
                "args": json.dumps(approved),
            },
        )
        await s.commit()
    result = await d.dispatch("send_email", dict(MAIL, **change), context=ctx)
    assert not result[1] and len(sent) == 1
    [note] = await rows(db, watch)
    assert note.reason == expected and MARK not in str(note)


@pytest.mark.postgres_only
async def test_goal_grant_and_cancellation(db, tools):
    d, settings, sent = tools
    d.action_watch = watch = ActionWatch(db, settings)
    root = uuid4()
    ctx = ExecutionContext(kind="subtask", subtask_id=uuid4(), root_intention_id=root)
    async with db.session() as s:
        goal = await s.scalar(
            text("""
            INSERT INTO brain.goals (agent_id,title,objective,done_when,preset,total_budget,day_budget,
               deadline_days,sessions_per_day,min_interval_seconds,jobs_per_day,proposed_by,state,deadline_at)
            VALUES (:a,'test','test','test','small',100,50,1,1,120,1,'owner','active',now()+interval '1 day')
            RETURNING id
        """),
            {"a": settings.agent_id},
        )
        await s.execute(
            text("""
            INSERT INTO brain.goal_sessions (agent_id,goal_id,n,trigger,first_subtask_id,root_id)
            VALUES (:a,:g,1,'timer',:task,:root)
        """),
            {"a": settings.agent_id, "g": goal, "task": ctx.subtask_id, "root": root},
        )
        await s.commit()
    for n in range(2):
        result = await d.dispatch(
            "send_email",
            dict(MAIL, subject=str(n), cc="cc@example.org"),
            context=ctx,
            outcome=CallOutcome(goal_granted=True),
        )
        assert not result[1]
        async with db.session() as s:
            await s.execute(text("UPDATE brain.goals SET state='cancelled' WHERE id=:g"), {"g": goal})
            await s.commit()
    found = await rows(db, watch)
    assert [r.reason for r in found] == ["tool_grant", "goal_closed"]
    assert len(sent) == 2
