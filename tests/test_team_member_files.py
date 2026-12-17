"""F124/F125: a sandbox member's files. Its write_file writes its notes only, within a cap; read_goal_file reads its own
task's folder and the folders of its goal's tasks that go online, of any of its sessions, and nothing else."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import active, reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from team_support import team_task as task_row
from test_box_tools import BOX, NO_LISTS, ROOT_ID, TASK, boxed, member, posix
from test_goal_teams_assign import OUT, PRIVATE, assign, rows, tools, world
from test_team_goal_files import _pdf, _png

from nous import team_task, worker_options
from nous.api import tool_policy
from nous.api.builtin_tools import write_file_tool
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals import attachments, team_tools
from nous.goals.team_work import register_goal_file_tool
from nous.heart.subtasks import SubtaskQueueFull
from nous.storage.models import GoalSession, TeamTask

pg = pytest.mark.postgres_only


def test_a_sandbox_list_may_hold_write_file_and_read_goal_file():
    assert worker_options.list_problem(["box_run", "write_file"]) is None
    assert {"read_goal_file", "write_file"} <= set(worker_options.resolve_tools(["set:box"], NO_LISTS, box=True))
    for private in ("read_file", "recall_deep"):
        assert "one list cannot both read private things" in worker_options.list_problem(["box_run", private])
    with pytest.raises(worker_options.WorkerOptionsError, match="only a member of a team"):
        worker_options.resolve_tools(["read_goal_file"], NO_LISTS)


def test_beside_a_relay_or_a_service_stand_member_tools_that_read_nothing_private():
    # Pinned: a tool added to TEAM_TOOLS reaches a relay member only by changing this set.
    assert {name for name in team_tools.TEAM_TOOLS if team_tools.beside_relay((name,))} == {
        "box_keep", "box_run", "cache_retrieve", "read_goal_file", "read_skill", "web_fetch", "web_search", "write_file"
    }
    # Fails closed: a name nobody classified, and any tool of a connected service, is refused.
    for other in ("not_a_tool", "browser_task", "read_file", "recall_deep", "mcp__mail__send", "mcp__-svc__x", "bash"):
        assert not team_tools.beside_relay(("box_run", other)), other


def test_a_sandbox_member_writes_only_its_notes(tmp_path):
    workspace = str(tmp_path)
    base = f"intentions/{ROOT_ID}/tasks/{TASK.n}"
    boxed_member = member(("box_run", "write_file"))
    plain = member(("web_search", "write_file"))
    for path, allowed in (
        (f"{base}/notes/a.md", True),
        (f"{base}/notes/x/b.md", True),
        (f"{base}/out/a.md", False),
        (f"{base}/a.md", False),
        (f"{base}/inputs/a.md", False),
        (f"{base}/notes/../out/a.md", False),
    ):
        assert tool_policy._write_path_allowed(boxed_member, {"path": path}, workspace) is allowed, path
    assert tool_policy._write_path_allowed(plain, {"path": f"{base}/out/a.md"}, workspace)
    assert boxed_member.write_folder.path == f"{base}/notes" and boxed_member.write_folder.max_bytes
    assert plain.write_folder.max_bytes is None


async def test_the_notes_of_a_task_hold_at_most_their_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(team_task, "NOTES_BYTES", 10)
    folder = member(("box_run", "write_file")).write_folder
    workspace = str(tmp_path)
    assert not (await write_file_tool(f"{folder.path}/a.md", "12345", _workspace_dir=workspace, _folder=folder)).get(
        "is_error"
    )
    # A file written again counts once.
    replaced = await write_file_tool(f"{folder.path}/a.md", "1234567", _workspace_dir=workspace, _folder=folder)
    assert not replaced.get("is_error"), replaced
    refused = await write_file_tool(f"{folder.path}/x/b.md", "1234", _workspace_dir=workspace, _folder=folder)
    assert refused.get("is_error") and "nothing was written" in refused["content"][0]["text"]
    assert not (tmp_path / folder.path / "x" / "b.md").exists()


def test_a_sandbox_members_prompt_names_its_notes_and_box_run():
    block = team_task.render_block(TASK, ("box_run", "read_goal_file", "write_file"), [])
    assert f"`{TASK.notes.path}/`" in block and "box_run" in block and "read_goal_file" in block
    assert "There is no bash tool." in block
    assert f"`{TASK.folder.path}/`" in team_task.render_block(TASK, ("web_search", "write_file"), [])


def test_read_goal_file_is_offered_to_a_team_tasks_run_only():
    assert tool_policy.internal_only_allowed("read_goal_file", ctx=member(("read_goal_file",)))
    assert not tool_policy.internal_only_allowed("read_goal_file", ctx=member(("read_goal_file",), task=None))


async def _read(dispatcher, ctx, path):
    return await dispatcher.dispatch("read_goal_file", {"path": path}, context=ctx)


async def _three_tasks(w, tmp_path):
    """Tasks 1 and 3 go online, task 2 is private; each has a note. The dispatcher, and the context of task 1's run."""
    for n, (base, member_name) in enumerate(((OUT, "Researcher 1"), (PRIVATE, "Reader 1"), (OUT, "Researcher 2"))):
        text, error = await assign(w, {**base, "member": member_name}, on=tools(w, arrival_n=n + 1))
        assert not error, text
    own, private, other = await rows(w)
    assert (own.side, private.side, other.side) == ("out", "private", "out")
    for row in (own, private, other):
        notes = tmp_path / TASKS.format(root=w.root.id) / str(row.n) / "notes"
        notes.mkdir(parents=True)
        (notes / "a.md").write_text(f"text of task {row.n}", encoding="utf-8")
    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    ctx = ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset({"read_goal_file"}),
        team_task=team_task.TeamTask(own.id, w.root.id, own.n, own.token_cap),
    )
    return dispatcher, ctx, (own, private, other)


TASKS = "intentions/{root}/tasks"


@pg
async def test_read_goal_file_reads_its_own_folder_and_online_tasks_folders_only(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (own, private, other) = await _three_tasks(w, tmp_path)
    tasks = TASKS.format(root=w.root.id)
    (tmp_path / f"intentions/{w.root.id}/plan.md").write_text("the coordinator's", encoding="utf-8")
    for row in (own, other):
        text, error = await _read(dispatcher, ctx, f"{tasks}/{row.n}/notes/a.md")
        assert not error and f"text of task {row.n}" in text, text
    for path in (
        f"{tasks}/{private.n}/notes/a.md",
        f"{tasks}/{own.n}/../{private.n}/notes/a.md",
        f"{tasks}/0{other.n}/notes/a.md",
        f"{tasks}/9/notes/a.md",
        f"intentions/{uuid.uuid4()}/tasks/{own.n}/notes/a.md",
        f"intentions/{w.root.id}/plan.md",
        str(tmp_path / tasks / str(private.n) / "notes" / "a.md"),
        "../outside.md",
    ):
        text, error = await _read(dispatcher, ctx, path)
        assert error and "text of task" not in text, (path, text)
    nobody = ExecutionContext(kind="subtask", session_id="s", worker_tools=frozenset({"read_goal_file"}))
    text, error = await _read(dispatcher, nobody, f"{tasks}/{own.n}/notes/a.md")
    assert error and "text of task" not in text
    # A connected service's member goes online and reads the owner's account: its folder is as private as task 2's.
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == other.id).values(tools=["mcp__mail__read", "write_file"]))
        await s.commit()
    text, error = await _read(dispatcher, ctx, f"{tasks}/{other.n}/notes/a.md")
    assert error and "text of task" not in text, text


async def _ended_session(w, goal, n: int) -> GoalSession:
    """A session of ``goal`` that ended, with a root of its own."""
    row = GoalSession(
        agent_id=w.agent,
        goal_id=goal.id,
        n=n,
        trigger="timer",
        first_subtask_id=uuid.uuid4(),
        root_id=uuid.uuid4(),
        ended_at=datetime.now(UTC),
        outcome="no_step",
    )
    async with w.db.session() as s:
        s.add(row)
        await s.commit()
    return row


@pg
async def test_read_goal_file_reads_earlier_sessions_of_its_goal_only(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (own, _private, _other) = await _three_tasks(w, tmp_path)
    earlier = await _ended_session(w, w.goal, w.row.n + 1)
    elsewhere = await _ended_session(w, await active(w, team=True, title="Another goal"), 1)
    # The earlier session's private task has the reader's own number: numbers restart in each session.
    found = {
        "earlier out": task_row(w, w.goal, earlier, uuid.uuid4(), 2),
        "earlier private": task_row(w, w.goal, earlier, uuid.uuid4(), own.n, side="private", tools=["read_file"]),
        "earlier service": task_row(w, w.goal, earlier, uuid.uuid4(), 3, tools=["mcp__mail__read"]),
        "earlier never ran": task_row(w, w.goal, earlier, None, 4, not_started="waiting"),
        "other goal": task_row(w, w.goal, elsewhere, uuid.uuid4(), own.n, goal_id=elsewhere.goal_id),
    }
    async with w.db.session() as s:
        s.add_all(found.values())
        await s.commit()
    for name, row in found.items():
        notes = tmp_path / TASKS.format(root=row.root_id) / str(row.n) / "notes"
        notes.mkdir(parents=True)
        (notes / "a.md").write_text(f"text of {name}", encoding="utf-8")
    for name, row in found.items():
        text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=row.root_id)}/{row.n}/notes/a.md")
        if name == "earlier out":
            assert not error and "text of earlier out" in text, text
        else:
            assert error and "text of" not in text, (name, text)
    text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=w.root.id)}/{own.n}/notes/a.md")
    assert not error and f"text of task {own.n}" in text, text
    # The reader's own row gone: its goal is not known, so no other task's folder is read.
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == own.id).values(agent_id="someone-else", cycle_n=None))
        await s.commit()
    text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=earlier.root_id)}/2/notes/a.md")
    assert error and "text of" not in text, text


@pg
async def test_read_goal_file_names_a_binary_file_and_where_a_sandbox_member_finds_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (_own, _private, other) = await _three_tasks(w, tmp_path)
    out = tmp_path / TASKS.format(root=w.root.id) / str(other.n) / "out"
    out.mkdir()
    (out / "kept-1-clip.mp4").write_bytes(b"\x00\x00\x00 ftyp" + bytes(100_000))
    path = f"{TASKS.format(root=w.root.id)}/{other.n}/out/kept-1-clip.mp4"
    text, error = await _read(dispatcher, ctx, path)
    assert error and "is a binary file (100,008 bytes); read_goal_file reads text only." in text, text
    assert "sandbox" not in text and "longer than" not in text, text
    text, error = await _read(dispatcher, replace(ctx, worker_tools=frozenset({"box_run", "read_goal_file"})), path)
    assert error and f"under t{other.n}/ of the goal's files folder" in text, text


@posix
@pg
async def test_read_goal_file_follows_no_link(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (own, private, _other) = await _three_tasks(w, tmp_path)
    folder = tmp_path / TASKS.format(root=w.root.id)
    os.symlink(folder / str(private.n) / "notes" / "a.md", folder / str(own.n) / "notes" / "l.md")
    text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=w.root.id)}/{own.n}/notes/l.md")
    assert error and "text of task" not in text, text


_LINEAGE = {"intention_id": ROOT_ID, "root_intention_id": ROOT_ID, "authority": AUTHORITY_INTERNAL}
OTHER_TURNS = {
    "chat": lambda: ExecutionContext(kind="interactive"),
    "coordinator": lambda: ExecutionContext(kind="continuation", coordinator=True, **_LINEAGE),
    "dag_node": lambda: ExecutionContext(kind="dag_node", session_id="dag-1", dag_id=uuid.uuid4()),
    "scheduled": lambda: ExecutionContext(kind="scheduled", session_id="schedule-1"),
    "solo_box": lambda: ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        worker_tools=frozenset({"box_keep", "box_run", "read_goal_file"}),
        solo_box=team_task.SoloBox(uuid.uuid4(), ROOT_ID),
        **_LINEAGE,
    ),
}


@pg
@pytest.mark.parametrize("turn", [*OTHER_TURNS, "member"])
async def test_only_a_team_tasks_run_is_offered_read_goal_file(runner_env, tmp_path, turn):  # noqa: F811
    w = await world(runner_env, tmp_path)
    register_goal_file_tool(w.env.dispatcher, w.env.settings, w.db)
    runner = w.env.runner
    ctx = member(("read_goal_file",)) if turn == "member" else OTHER_TURNS[turn]()
    given = runner._offered_tools(ctx, "task", is_subtask=False, tool_filter=None, refuse_active=False)
    assert ("read_goal_file" in {t["name"] for t in given}) is (turn == "member")
    refusal = runner._authorize_tool_call(ctx, "read_goal_file", frozenset({"read_goal_file"}), "s", {})
    assert (refusal is None) is (turn == "member"), refusal


@pg
async def test_a_relay_member_has_its_notes_and_read_goal_file_but_nothing_private(
    runner_env, tmp_path, monkeypatch  # noqa: F811
):
    w = await boxed(runner_env, tmp_path)
    descriptor = SimpleNamespace(
        name="media", revision="v1", relay_key_env="MEDIA_TOKEN", relay_base_env="MEDIA_URL",
        relay_paths=["/v1/media"], relay_allow_get=False,
    )
    monkeypatch.setattr(team_task, "_relay_credentials", AsyncMock(return_value=[descriptor]))
    text, error = await assign(w, BOX, relay="media", tools=["set:box"])
    assert not error, text
    [row] = await rows(w)
    assert {"read_goal_file", "write_file"} <= set(row.tools)
    later = tools(w, arrival_n=2)  # the same step tried again would be answered as the task it gave out
    text, error = await assign(
        w, {**BOX, "member": "Researcher 2"}, on=later, relay="media", tools=["box_run", "recall_deep"]
    )
    assert error and "read private things" in text, text


async def test_the_notes_of_a_task_hold_at_most_so_many_files(tmp_path, monkeypatch):
    monkeypatch.setattr(team_task, "NOTES_FILES", 2)
    folder = member(("box_run", "write_file")).write_folder
    for name, refused in (("a.md", False), ("b.md", False), ("a.md", False), ("c.md", True)):
        answer = await write_file_tool(f"{folder.path}/{name}", "x", _workspace_dir=str(tmp_path), _folder=folder)
        assert bool(answer.get("is_error")) is refused, (name, answer)


@pg
async def test_read_goal_file_refuses_a_hard_linked_file(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (own, _private, _other) = await _three_tasks(w, tmp_path)
    secret = tmp_path / "secret.md"
    secret.write_text("text of the owner", encoding="utf-8")
    os.link(secret, tmp_path / TASKS.format(root=w.root.id) / str(own.n) / "notes" / "l.md")
    text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=w.root.id)}/{own.n}/notes/l.md")
    assert error and "text of the owner" not in text, text


@pg
async def test_a_start_that_failed_leaves_no_input_for_the_next_task_of_its_number(
    runner_env, tmp_path, monkeypatch  # noqa: F811
):
    w = await world(runner_env, tmp_path)
    (tmp_path / "private.md").write_text("text of the owner", encoding="utf-8")
    queue_full = AsyncMock(side_effect=SubtaskQueueFull("full"))
    with monkeypatch.context() as patched:
        patched.setattr(w.env.heart.subtasks, "create", queue_full)
        text, error = await assign(w, PRIVATE, inputs=["private.md"])
    assert error and "queue is full" in text and queue_full.await_count == 1, text
    text, error = await assign(w, OUT, on=tools(w, arrival_n=2))
    assert not error, text
    [row] = await rows(w)
    assert row.side == "out"
    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    ctx = ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset({"read_goal_file"}),
        team_task=team_task.TeamTask(row.id, w.root.id, row.n, row.token_cap),
    )
    text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=w.root.id)}/{row.n}/inputs/input-1")
    assert error and "text of the owner" not in text, text


async def test_a_task_that_starts_by_itself_replaces_what_was_left_in_its_inputs(runner_env, tmp_path):  # noqa: F811
    from test_goal_teams_assign import finish, runs

    w = await world(runner_env, tmp_path)
    t = tools(w)
    assert not (await assign(w, PRIVATE, on=t))[1]
    assert not (await assign(w, PRIVATE, member="Bo", after=[1], on=t))[1]
    stale = tmp_path / "intentions" / str(w.root.id) / "tasks/2/inputs/input-1"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("text of an earlier try", encoding="utf-8")
    await finish(w, (await runs(w))[0])
    assert "Task 2 (Bo) was started" in await tools(w, arrival_n=2).start_ready()
    # input-1 is now what task 1 handed on, not what the earlier try left
    assert stale.read_text(encoding="utf-8").startswith("The final report of task 1:")


@pg
async def test_a_waiting_online_task_leaves_nothing_to_read_of_a_failed_start_and_none_of_its_own(  # noqa: F811
    runner_env, tmp_path, monkeypatch
):
    w = await world(runner_env, tmp_path)
    (tmp_path / "private.md").write_text("text of the owner", encoding="utf-8")
    assert not (await assign(w, OUT))[1]  # task 1 goes online and works
    queue_full = AsyncMock(side_effect=SubtaskQueueFull("full"))
    with monkeypatch.context() as patched:
        patched.setattr(w.env.heart.subtasks, "create", queue_full)
        text, error = await assign(w, PRIVATE, inputs=["private.md"], on=tools(w, arrival_n=2))
    assert error and "queue is full" in text and queue_full.await_count == 1, text
    text, error = await assign(w, OUT, member="Dee", after=[1], on=tools(w, arrival_n=3))
    assert not error and "waits for task 1" in text, text
    one, two = await rows(w)
    assert (two.n, two.side, two.not_started) == (2, "out", "waiting")
    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    ctx = ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset({"read_goal_file"}),
        team_task=team_task.TeamTask(one.id, w.root.id, one.n, one.token_cap),
    )
    folder = tmp_path / TASKS.format(root=w.root.id) / "2"
    (folder / "out").mkdir(parents=True, exist_ok=True)
    (folder / "out" / "draft.md").write_text("never run", encoding="utf-8")
    for name in ("inputs/input-1", "out/draft.md"):
        text, error = await _read(dispatcher, ctx, f"{TASKS.format(root=w.root.id)}/2/{name}")
        assert error and "text of the owner" not in text and "never run" not in text, text
    assert not (folder / "inputs" / "input-1").exists()  # the waiting task's own start replaced the copies


# ---- the goal's attachments and the owner's listed folders (team permissions PR 2) -----------------------------------


async def _attach(w, name: str, raw: bytes, goal_id=None) -> dict:
    return await attachments.add(w.db, w.env.settings, goal_id or w.goal.id, name, raw)


@pg
async def test_read_goal_file_reads_an_attachment_of_its_own_goal_only(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, _rows = await _three_tasks(w, tmp_path)
    text_item = await _attach(w, "notes.md", b"the owner's notes on kettles")
    pdf_item = await _attach(w, "spec.pdf", _pdf("kettle spec sheet"))
    image_item = await _attach(w, "photo.png", _png())
    other = await active(w, team=True, title="Another goal")
    elsewhere = await _attach(w, "theirs.md", b"another goal's notes", goal_id=other.id)
    text, error = await _read(dispatcher, ctx, text_item["path"])
    assert not error and "the owner's notes on kettles" in text, text
    text, error = await _read(dispatcher, ctx, pdf_item["path"])
    assert not error and "kettle spec sheet" in text, text
    text, error = await _read(dispatcher, ctx, image_item["path"])
    assert error and "reads text only" in text, text
    text, error = await _read(dispatcher, ctx, elsewhere["path"])
    assert error and "another goal's notes" not in text, text


@pg
async def test_read_goal_file_reads_a_listed_folder_live_and_the_block_names_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, _rows = await _three_tasks(w, tmp_path)
    for name in ("sites/x/index.html", "sitesx/a.md", "sites/.git/config", "attachments/a.md"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(f"text of {name}")
    text, error = await _read(dispatcher, ctx, "sites/x/index.html")
    assert error and "text of" not in text, text
    w.env.settings._team_shareable_folders = ("sites", "attachments")
    for path in ("sites/x/index.html", str(tmp_path / "sites" / "x" / "index.html")):
        text, error = await _read(dispatcher, ctx, path)
        assert not error and "text of sites/x/index.html" in text, (path, text)
    # Hidden, beside the folder, and a protected folder (asked again at the read, whatever the list says).
    for path in ("sitesx/a.md", "sites/.git/config", "attachments/a.md", f"intentions/{w.root.id}/plan.md"):
        text, error = await _read(dispatcher, ctx, path)
        assert error and "text of" not in text, (path, text)
    block = team_task.render_block(TASK, ("read_goal_file",), [], folders=w.env.settings.team_shareable_folders)
    assert "`sites/`" in block and "attached to this goal" in block
    w.env.settings._team_shareable_folders = ()
    text, error = await _read(dispatcher, ctx, "sites/x/index.html")
    assert error and "text of" not in text, text
    assert "`sites/`" not in team_task.render_block(TASK, ("read_goal_file",), [], folders=())


def test_the_block_names_at_most_ten_attachment_paths_each_cut_as_data():
    paths = [f"goals/g/attachments/{n}.md" for n in range(11)]
    paths[0] = "goals/g/attachments/" + "x" * 200 + ".md"
    block = team_task.render_block(TASK, ("read_goal_file",), [], attachments=paths)
    assert json.dumps(paths[0][:120]) in block and "x" * 101 not in block
    assert all(json.dumps(path) in block for path in paths[1:10]) and paths[10] not in block
    assert "1 more" in block
    assert "goals/g/attachments" not in team_task.render_block(TASK, ("web_search",), [], attachments=paths)
    assert "attachments/" not in team_task.render_block(TASK, ("read_goal_file",), [], attachments=())


def test_a_listed_folder_of_nous_own_work_is_skipped_whatever_its_case():
    for listed in ("Goals", "INTENTIONS", "Claude-Jobs", "attachments", "Attachments", "Secrets", "health"):
        assert team_task.listed_folder((listed, "x", "a.md"), (listed,), ()) is None, listed
    assert team_task.listed_folder(("sites", "a.md"), ("Goals", "sites"), ()) == "sites"


CLOSED_WORDS = "closed to members that go online"


def test_star_opens_a_loose_top_file_and_a_deep_one_and_no_closed_one_whatever_its_case():
    star, closed = ("*",), ("email-drafts",)
    assert team_task.listed_folder(("notes.md",), star, closed) == "*"
    assert team_task.listed_folder(("a", "b", "c", "d", "e", "deep.md"), star, closed) == "*"
    assert team_task.listed_folder(("email-drafts-old", "a.md"), star, closed) == "*"
    for parts in (
        ("secrets", "k.txt"),
        ("Health", "2026", "a.md"),
        ("HEALTH-DATA", "a.md"),
        ("identity", "me.md"),
        ("intentions", "r", "plan.md"),
        ("email-drafts", "d.md"),
        ("Email-Drafts", "x", "d.md"),
    ):
        with pytest.raises(team_task.PathRefused, match=CLOSED_WORDS):
            team_task.listed_folder(parts, star, closed)


def test_a_listed_folder_below_an_owner_closed_one_is_skipped():
    with pytest.raises(team_task.PathRefused, match=CLOSED_WORDS):
        team_task.listed_folder(("clients", "acme", "a.md"), ("clients/acme",), ("Clients",))
    folders = ("clients/acme", "clients/other")
    assert team_task.listed_folder(("clients", "other", "a.md"), folders, ("clients/acme",)) == "clients/other"


def test_the_block_with_star_names_every_closed_folder_at_most_twenty_each_cut():
    closed = ["email-drafts", "x" * 100, *(f"c{n}" for n in range(15))]
    block = team_task.render_block(TASK, ("read_goal_file",), [], folders=("*", "sites"), closed=closed)
    assert "every workspace folder except: " in block and "`sites/`" not in block
    built_in = ("secrets", "health", "health-data", "identity", "intentions", "goals", ".nous-undo", "skills")
    for name in (*built_in, "email-drafts"):
        assert f"`{name}/`" in block, name
    assert "x" * 80 in block and "x" * 81 not in block
    assert "`c7/`" in block and "`c8/`" not in block and "7 more" in block  # 10 built in, then the owner's 10
    plain = team_task.render_block(TASK, ("read_goal_file",), [], folders=("sites",), closed=closed)
    assert "`sites/`" in plain and "except" not in plain and "email-drafts" not in plain


@pg
async def test_read_goal_file_with_star_reads_open_files_and_refuses_closed_live(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, _rows = await _three_tasks(w, tmp_path)
    item = await _attach(w, "notes.md", b"the owner's notes on kettles")
    names = ("top.md", "a/b/c/d/deep.md", "secrets/k.txt", "Health/2026/a.md", "intentions/x/plan.md")
    for name in (*names, "email-drafts/d.md", "email-drafts-old/d.md", "clients/acme/a.md", ".env"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(f"text of {name}")
    w.env.settings._team_shareable_folders = ("*",)
    for path in ("top.md", "a/b/c/d/deep.md", "email-drafts/d.md", "clients/acme/a.md"):
        text, error = await _read(dispatcher, ctx, path)
        assert not error and f"text of {path}" in text, (path, text)
    text, error = await _read(dispatcher, ctx, item["path"])  # the goal's attachments are no listed folder
    assert not error and "the owner's notes on kettles" in text, text
    for path in ("secrets/k.txt", "Health/2026/a.md", "intentions/x/plan.md"):
        text, error = await _read(dispatcher, ctx, path)
        assert error and CLOSED_WORDS in text and "text of" not in text, (path, text)
    text, error = await _read(dispatcher, ctx, ".env")
    assert error and "text of" not in text, text
    w.env.settings._team_closed_folders = ("email-drafts",)  # read at the next call, no restart
    text, error = await _read(dispatcher, ctx, "email-drafts/d.md")
    assert error and CLOSED_WORDS in text and "text of" not in text, text
    text, error = await _read(dispatcher, ctx, "email-drafts-old/d.md")
    assert not error and "text of email-drafts-old/d.md" in text, text
    w.env.settings._team_shareable_folders = ("clients/acme",)
    w.env.settings._team_closed_folders = ("Clients",)
    text, error = await _read(dispatcher, ctx, "clients/acme/a.md")
    assert error and CLOSED_WORDS in text and "text of" not in text, text


@pg
async def test_read_goal_file_refuses_a_secret_in_a_listed_folder_with_its_kind(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, _rows = await _three_tasks(w, tmp_path)
    w.env.settings._team_shareable_folders = ("sites",)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    (tmp_path / "sites").mkdir()
    (tmp_path / "sites" / "env.txt").write_text(f"aws key {secret}")
    text, error = await _read(dispatcher, ctx, "sites/env.txt")
    assert error and secret not in text and "looks like a password or a key" in text, text


@posix
@pg
async def test_read_goal_file_follows_no_link_in_a_listed_folder(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    dispatcher, ctx, (_own, private, _other) = await _three_tasks(w, tmp_path)
    w.env.settings._team_shareable_folders = ("sites",)
    (tmp_path / "sites").mkdir()
    os.symlink(tmp_path / TASKS.format(root=w.root.id) / str(private.n) / "notes" / "a.md", tmp_path / "sites" / "l.md")
    text, error = await _read(dispatcher, ctx, "sites/l.md")
    assert error and "text of task" not in text, text
