"""F126 PR 1: every file a team task keeps from the sandbox is indexed with where it came from, and a later member of
the goal is shown the kept files of the tasks that are done, without the coordinator naming them."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from team_support import team_task as task_row
from test_box_tools import Box, Checked, posix, ran
from test_goal_teams_assign import OUT, assign, rows, world
from test_team_member_files import _ended_session

from nous import team_task
from nous.api import box_tools
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher
from nous.autonomy import sandbox
from nous.box.client import BoxDown, BoxRefused
from nous.brain.intentions import AUTHORITY_INTERNAL
from nous.goals import team_work
from nous.goals.team_work import outputs_loader, register_goal_file_tool, task_loader
from nous.storage.models import Subtask, TeamTask, TeamTaskKeep

pg = pytest.mark.postgres_only
BOXED = ("box_keep", "box_run", "read_goal_file", "write_file")

# G-0021 (2026-12-15): six members built one package in the goal's shared .home tree and kept their files from there;
# QA flattened the names by hand. Task 1 also kept one file through t1/out/ and its .list.
G21 = {
    1: (
        "Lead scaffold checker",
        "Scaffold the package",
        [
            ".home/logaudit/pyproject.toml",
            ".home/logaudit/src/logaudit/__init__.py",
            ".home/logaudit/README.md",
        ],
    ),
    2: ("Parser worker", "Write the parser", [".home/logaudit/src/logaudit/parser.py"]),
    3: (
        "Rules worker",
        "Write the rules",
        [
            ".home/logaudit/src/logaudit/rules.py",
            ".home/logaudit/src/logaudit/severity.py",
        ],
    ),
    4: (
        "Report worker",
        "Write the report",
        [
            ".home/logaudit/src/logaudit/report.py",
            ".home/logaudit/src/logaudit/formats.py",
        ],
    ),
    5: (
        "CLI worker",
        "Write the command line",
        [
            ".home/logaudit/src/logaudit/cli.py",
            ".home/logaudit/src/logaudit/__main__.py",
            ".home/logaudit/src/logaudit/config.py",
        ],
    ),
    6: (
        "QA worker",
        "Test the package",
        [
            ".home/logaudit/tests/test_parser.py",
            ".home/logaudit/tests/test_rules.py",
            ".home/logaudit/tests/test_report.py",
            ".home/logaudit/tests/test_cli.py",
        ],
    ),
}


class Indexed(Checked):
    """The tools with the world's database and settings, the goal's check replaced."""

    def __init__(self, w, box: Box) -> None:
        super().__init__(box, workspace_dir=w.env.settings.workspace_dir)
        self._db, self._settings = w.db, w.env.settings
        self.folder = sandbox.folder_name(sandbox.goal_ref(w.goal.short_id))
        self.goal_id = str(w.goal.id)

    async def access(self, task):
        return box_tools.Access(self.folder, self.goal_id, 3600.0)


async def producer(w, n, member="Worker", title="Work", *, session=None, side="out", tools=BOXED, lost_runs=0):
    """A task of the session (the world's, unless ``session``) whose run is running; its row and stamp."""
    session = session or w.row
    run = Subtask(agent_id=w.agent, task="t", status="running")
    async with w.db.session() as s:
        s.add(run)
        await s.flush()
        row = task_row(
            w,
            w.goal,
            session,
            run.id,
            n,
            member=member,
            title=title,
            side=side,
            tools=list(tools),
            lost_runs=lost_runs,
            assign_key=f"k:{uuid.uuid4().hex}",
        )
        s.add(row)
        await s.commit()
    return row, team_task.TeamTask(row.id, row.root_id, n, row.token_cap)


async def ended(w, row, status="completed", outcome="completed") -> None:
    async with w.db.session() as s:
        await s.execute(update(Subtask).where(Subtask.id == row.run_id).values(status=status, final_outcome=outcome))
        await s.commit()


async def begin(tools_: Indexed, stamp) -> str:
    """A start of the stamp's run here: a try of its own, pinned to the task's run and lost_runs now. Its key."""
    tools_._places = Box()
    await tools_.start(stamp, [])
    return tools_._tries[stamp.task_id].key


async def keep(tools_: Indexed, stamp, path: str, data: bytes, name: str | None = None) -> str:
    if stamp.task_id not in tools_._tries:
        await begin(tools_, stamp)
    tools_._places = Box(data)
    run = tools_._tries[stamp.task_id].run
    answer = await tools_.keep(path, name or path.rpartition("/")[2], _box=stamp, _run_id=run)
    text = answer["content"][0]["text"]
    assert not answer.get("is_error"), text
    return text


async def finish(tools_: Indexed, stamp, *answers) -> None:
    if stamp.task_id not in tools_._tries:
        await begin(tools_, stamp)
    run = tools_._tries[stamp.task_id].run
    tools_._places = Box(*(answers or (b"",)))  # by default the empty list its start made
    await tools_.finish(stamp, run)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content(path: str) -> bytes:
    return f"# {path}\n".encode() * 40


async def g21(w):
    """Tasks 1-6 of G-0021, done, and the Packager's stamp: no after, no inputs."""
    tools_ = Indexed(w, Box())
    for n, (member, title, paths) in G21.items():
        row, stamp = await producer(w, n, member, title)
        for path in paths:
            name = path.rpartition("/")[2]
            if n == 6:
                name = path.removeprefix(".home/logaudit/").replace("/", "_")  # as QA named them
            if n == 1 and name == "README.md":
                continue  # kept at the end, through out/
            await keep(tools_, stamp, path, content(path), name)
        if n == 1:
            tools_.readme = f"t1/out/{tools_._tries[stamp.task_id].key}/README.md"  # the try's own folder
            await finish(tools_, stamp, b"README.md\n", content(".home/logaudit/README.md"))
        else:
            await finish(tools_, stamp)
        await ended(w, row)
    packager, stamp = await producer(w, 7, "Packager", "Package and ship")
    assert packager.after == [] and packager.inputs == []
    return tools_, stamp


def all_g21_paths() -> list[str]:
    return [path for _member, _title, paths in G21.values() for path in paths]


@pg
async def test_the_packager_of_g21_is_shown_every_kept_file_with_its_path_and_digest(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_, stamp = await g21(w)
    block = await outputs_loader(w.db, w.agent)(stamp, True, True)
    folder = f"/work/{tools_.folder}/files"
    paths = all_g21_paths()
    assert len(paths) == 15  # QA's four tests and eleven files of the package
    for path in paths:
        source = path if not path.endswith("README.md") else tools_.readme
        assert f"sha256 {digest(content(path))}, {len(content(path))} bytes, " in block, path
        assert f", from {json.dumps(source)}" in block, path
    assert f"below {folder}/" in block and "live hint" in block and "sha256sum -c" in block and "cp --parents" in block
    assert "never type out again" in block and "more kept files" not in block
    for n, (member, title, _paths) in G21.items():
        heading = f"Task {n}, {json.dumps(member)}, {json.dumps(title)}, kept in intentions/{w.root.id}/tasks/{n}/out/:"
        assert heading in block
    assert '"kept-1-tests_test_parser.py", from ".home/logaudit/tests/test_parser.py"' in block
    assert len(block) <= team_work.KEPT_CHARS, len(block)
    # Whatever a member copies of a line, its digest follows "sha256": the brief check lets it through.
    from nous.goals.team_tools import secret_found

    assert secret_found(block) is None
    plain = await outputs_loader(w.db, w.agent)(stamp, False, True)
    assert (
        "/work/" not in plain and "from " not in plain.split("Done tasks", 1)[1] and digest(content(paths[0])) in plain
    )
    print(f"\nG-0021 block without the sandbox: {len(plain)} characters")
    print(f"\nG-0021 block: {len(block)} characters\n{block}")
    # The kept bytes are those of the box, at the path the index names.
    [entry] = [e for row in await _keeps(w) for e in row.files if e["source"] == paths[3]]
    assert (tmp_path / entry["kept_as"]).read_bytes() == content(paths[3]) and entry["size"] == len(content(paths[3]))


async def _keeps(w) -> list[TeamTaskKeep]:
    async with w.db.session() as s:
        return list((await s.execute(select(TeamTaskKeep).where(TeamTaskKeep.agent_id == w.agent))).scalars())


@pg
async def test_a_rerun_that_drops_a_file_does_not_list_it(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/a.py", b"a")
    await keep(tools_, stamp, "t1/b.py", b"b")
    # A restart cut the run off before its final collection; it was put back in the queue as the same row.
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
        await s.commit()
    await begin(tools_, stamp)  # the rerun starts
    await keep(tools_, stamp, "/work/" + tools_.folder + "/files/./t1/a.py", b"a2")
    _reader_row, reader = await producer(w, 2)
    load = outputs_loader(w.db, w.agent)
    assert await load(reader, True, False) == ""  # the rerun's try is not sealed and its run not done
    await finish(tools_, stamp)
    assert await load(reader, True, False) == ""  # sealed, not done yet
    await ended(w, row)
    block = await load(reader, True, True)
    assert ', from "t1/a.py"' in block and digest(b"a2") in block
    assert "b.py" not in block and digest(b"a") not in block
    # Both tries stay in the index: the first unsealed, the second sealed.
    keeps = sorted(await _keeps(w), key=lambda k: k.attempt)
    assert [(k.attempt, k.sealed_at is not None, len(k.files)) for k in keeps] == [(0, False, 2), (1, True, 1)]
    # A run that failed lists nothing.
    await ended(w, row, status="failed", outcome="errored")
    assert await load(reader, True, False) == ""


@pg
async def test_a_try_whose_keep_was_not_indexed_is_partial_and_never_sealed(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    real = box_tools.BoxTools._record

    async def lost_once(self, task, try_, statement, files=None):
        if files and files[0]["source"].endswith("/r.txt"):
            return False
        return await real(self, task, try_, statement, files)

    monkeypatch.setattr(box_tools.BoxTools, "_record", lost_once)
    await finish(tools_, stamp, b"r.txt\n", b"r")
    assert (tmp_path / f"intentions/{w.root.id}/tasks/1/out/kept-1-r.txt").read_bytes() == b"r"
    assert [(k.partial, k.sealed_at, k.files) for k in await _keeps(w)] == [(True, None, [])]
    # A file kept by hand whose record was lost, and whose mark could not be written either, holds the seal back too:
    # finish writes the mark, and a second end of the same try does not seal it.
    monkeypatch.setattr(box_tools.BoxTools, "_record", real)
    row2, stamp2 = await producer(w, 2)

    async def lost(self, task, try_, statement, files=None):
        return False

    monkeypatch.setattr(box_tools.BoxTools, "_record", lost)
    await keep(tools_, stamp2, "t2/a.py", b"a")
    assert [k for k in await _keeps(w) if k.task_id == row2.id] == []
    monkeypatch.setattr(box_tools.BoxTools, "_record", real)
    await finish(tools_, stamp2)
    await finish(tools_, stamp2)  # its run's end once more: a new start of the same run and lost_runs
    mine = [k for k in await _keeps(w) if k.task_id == row2.id]
    assert [(k.partial, k.sealed_at) for k in mine] == [(True, None)]
    await ended(w, row2)
    _reader_row, reader = await producer(w, 3)
    assert await outputs_loader(w.db, w.agent)(reader, True, False) == ""


@posix  # a kept file is compared through a folder handle, which Windows has not
@pg
async def test_a_listed_file_kept_already_is_indexed_with_the_earlier_kept_file(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    key = await begin(tools_, stamp)
    await keep(tools_, stamp, f"t1/out/{key}/r.txt", b"r")
    await finish(tools_, stamp, b"r.txt\n", b"r")  # the same name and bytes: the earlier kept file
    [entry] = await _keeps(w)
    kept = f"intentions/{w.root.id}/tasks/1/out/kept-1-r.txt"
    assert entry.sealed_at is not None
    assert sorted(p.name for p in (tmp_path / kept).parent.iterdir()) == ["kept-1-r.txt"]
    # The exact repeat is recorded once; the second line is the same file under the path the list named.
    same = {"source": f"t1/out/{key}/r.txt", "kept_as": kept, "size": 1, "sha256": digest(b"r")}
    assert entry.files == [same]


@pg
async def test_a_task_number_of_a_new_session_lists_that_sessions_files(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    earlier = await _ended_session(w, w.goal, w.row.n + 1)
    old, old_stamp = await producer(w, 2, "Old worker", session=earlier)
    await keep(tools_, old_stamp, "t2/old.py", b"old")
    await finish(tools_, old_stamp)
    await ended(w, old)
    new, new_stamp = await producer(w, 2, "New worker")
    await keep(tools_, new_stamp, "t2/new.py", b"new")
    await finish(tools_, new_stamp)
    await ended(w, new)
    _reader_row, reader = await producer(w, 3)
    block = await outputs_loader(w.db, w.agent)(reader, True, True)
    assert '"New worker"' in block and digest(b"new") in block and f"intentions/{w.root.id}/tasks/2/out/" in block
    assert "old.py" not in block and "(1 more kept files" in block and "read_goal_file with no path" in block
    dispatcher, ctx = _reading(w, reader, boxed=True)
    text, error = await dispatcher.dispatch("read_goal_file", {}, context=ctx)
    assert not error and "2 of 2 kept files" in text and " more: " not in text, text
    assert f", of an earlier session, kept in intentions/{earlier.root_id}/tasks/2/out/:" in text
    assert digest(b"old") in text and digest(b"new") in text and '"kept-1-old.py"' in text
    # An earlier session's t2 is this session's: no sandbox path is given for its files.
    assert 'from "t2/old.py"' not in text and 'from "t2/new.py"' in text
    assert (await dispatcher.dispatch("read_goal_file", {"after": "2"}, context=ctx))[1]
    assert (await dispatcher.dispatch("read_goal_file", {"after": f"{uuid.uuid4().hex}-2-0"}, context=ctx))[1]


def _reading(w, stamp, *, boxed: bool):
    dispatcher = ToolDispatcher()
    register_goal_file_tool(dispatcher, w.env.settings, w.db)
    tools_ = {"read_goal_file", *(("box_run",) if boxed else ())}
    return dispatcher, ExecutionContext(
        kind="subtask",
        session_id="subtask-1",
        intention_id=stamp.root_id,
        root_intention_id=stamp.root_id,
        authority=AUTHORITY_INTERNAL,
        worker_tools=frozenset(tools_),
        team_task=stamp,
    )


@pg
async def test_a_producer_that_reads_private_things_is_never_listed_nor_read(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    for n, side, tools in ((1, "private", ["read_file"]), (2, "out", ["mcp__mail__read"]), (3, "out", list(BOXED))):
        row, stamp = await producer(w, n, side=side, tools=tools)
        kept = f"intentions/{w.root.id}/tasks/{n}/out/kept-1-x.md"
        (tmp_path / kept).parent.mkdir(parents=True)
        (tmp_path / kept).write_text(f"secret {n}", encoding="utf-8")
        entry = {"source": f"t{n}/x.md", "kept_as": kept, "size": 8, "sha256": digest(f"secret {n}".encode())}
        async with w.db.session() as s:
            s.add(
                TeamTaskKeep(
                    agent_id=w.agent,
                    task_id=row.id,
                    run_id=row.run_id,
                    attempt=0,
                    files=[entry],
                    sealed_at=row.created_at,
                )
            )
            await s.commit()
        await ended(w, row)
    # Whoever reads, an online member or one of the private side, is shown the same: the rule asks the producer only,
    # so what one member of the goal (and of its sandbox) may read, every member may.
    online, online_stamp = await producer(w, 4, tools=["web_search", "read_goal_file"])
    _private, private_stamp = await producer(w, 5, side="private", tools=["read_file", "read_goal_file"])
    load = outputs_loader(w.db, w.agent)
    for stamp in (online_stamp, private_stamp):
        block = await load(stamp, False, True)
        assert "tasks/3/out/:" in block and '"kept-1-x.md"' in block, block
        assert "tasks/1/" not in block and "tasks/2/" not in block, block
    dispatcher, ctx = _reading(w, online_stamp, boxed=False)
    text, _error = await dispatcher.dispatch("read_goal_file", {}, context=ctx)
    assert "tasks/3/" in text and "tasks/1/" not in text and "tasks/2/" not in text
    for n in (1, 2):
        text, error = await dispatcher.dispatch(
            "read_goal_file", {"path": f"intentions/{w.root.id}/tasks/{n}/out/kept-1-x.md"}, context=ctx
        )
        assert error and f"secret {n}" not in text, text
    assert online.side == "out"


@pg
async def test_a_member_without_the_sandbox_is_given_store_paths(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1, "Parser worker")
    await keep(tools_, stamp, ".home/logaudit/src/logaudit/parser.py", b"def parse(): ...\n")
    await finish(tools_, stamp)
    await ended(w, row)
    text, error = await assign(w, {**OUT, "tools": ["web_search", "read_goal_file"]})
    assert not error, text
    reader = next(r for r in await rows(w) if r.n != 1)
    run = await _run(w, reader.run_id)
    monkeypatch.setattr(team_task, "_task_loader", task_loader(w.db, w.agent))
    monkeypatch.setattr(team_task, "_outputs_loader", outputs_loader(w.db, w.agent))
    prompt = await team_task.run_block(
        w.env.settings, run, team_task.TeamTask(reader.id, w.root.id, reader.n, reader.token_cap)
    )
    kept = f"intentions/{w.root.id}/tasks/1/out/kept-1-parser.py"
    data = b"def parse(): ...\n"
    folder = f"intentions/{w.root.id}/tasks/1/out/"
    assert "### Files earlier tasks kept" in prompt and f"kept in {folder}:" in prompt
    assert f'sha256 {digest(data)}, {len(data)} bytes, "{kept.removeprefix(folder)}"\n' in prompt + "\n"
    assert "/work/" not in prompt and ".home/" not in prompt and "sha256sum" not in prompt
    assert "read_goal_file reads one that is text" in prompt

    async def broken(*_):
        raise TimeoutError

    monkeypatch.setattr(team_task, "_outputs_loader", broken)
    prompt = await team_task.run_block(
        w.env.settings, run, team_task.TeamTask(reader.id, w.root.id, reader.n, reader.token_cap)
    )
    assert "was not read now. read_goal_file with no path lists them." in prompt


async def _run(w, run_id) -> Subtask:
    async with w.db.session() as s:
        return (await s.execute(select(Subtask).where(Subtask.id == run_id))).scalar_one()


@pg
async def test_read_goal_file_names_where_a_kept_binary_file_came_from(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    data = b"\x00PK" + bytes(50)
    await keep(tools_, stamp, ".home/logaudit/dist/logaudit.zip", data)
    await finish(tools_, stamp)
    await ended(w, row)
    _reader_row, reader = await producer(w, 2)
    dispatcher, ctx = _reading(w, reader, boxed=True)
    path = f"intentions/{w.root.id}/tasks/1/out/kept-1-logaudit.zip"
    text, error = await dispatcher.dispatch("read_goal_file", {"path": path}, context=ctx)
    assert error and '| ".home/logaudit/dist/logaudit.zip"' in text and digest(data) in text, text
    assert "live hint" in text and "under t1/" not in text


def test_the_block_stays_within_its_bound():
    reader = team_task.TeamTask(uuid.uuid4(), uuid.uuid4(), 25, 1000)
    long = "/".join(["p" * 60] * 5)  # SOURCE_CHARS-long paths, of no hexadecimal letter
    rows_ = [
        type(
            "Row",
            (),
            {
                "root_id": reader.root_id,
                "n": n,
                "member": "M" * 200,
                "title": "T" * 300,
                "short_id": 21,
                "files": [
                    {
                        "source": f"{long}/{i}",
                        "kept_as": f"intentions/{reader.root_id}/tasks/{n}/out/kept-{i}-" + "x" * 80,
                        "size": 50 * 1024 * 1024,
                        "sha256": "f" * 64,
                    }
                    for i in range(1, 21)
                ],
            },
        )
        for n in range(1, 25)
    ]
    block = team_work.outputs_block(reader, rows_, boxed=True, reads=True)
    assert len(block) <= team_work.KEPT_CHARS and "more kept files" in block
    assert "M" * 81 not in block and "T" * 121 not in block
    assert team_work.outputs_block(reader, [], boxed=True, reads=False) == ""
    assert "No completed outputs are available to list" in team_work.outputs_block(reader, [], boxed=True, reads=True)
    # Ten paths kept twice with different bytes, each 300 characters: the line that names them counts too.
    twice = [
        type(
            "Row",
            (),
            {
                "root_id": reader.root_id,
                "n": n,
                "member": "M",
                "title": "T",
                "short_id": 21,
                "files": [
                    {"source": f"{long[:290]}/{i}", "kept_as": f"x/kept-{i}-a", "size": 1, "sha256": str(n) * 64}
                    for i in range(10)
                ],
            },
        )
        for n in (1, 2)
    ]
    block = team_work.outputs_block(reader, twice * 3, boxed=True, reads=True)
    assert len(block) <= team_work.KEPT_CHARS and "different bytes" in block and "more kept files" in block


@pytest.mark.parametrize(
    ("path", "source"),
    [
        (".home/logaudit/src/logaudit/parser.py", ".home/logaudit/src/logaudit/parser.py"),
        ("/work/g21/files/t3/./a//report.md", "t3/a/report.md"),
        ("./t3/report.md", "t3/report.md"),
        ("/work/g20/files/t3/report.md", None),
        ("/etc/passwd", None),
        ("t3/../t4/x", None),
        ("t3/a\nb", None),
        ("x/" * 200, None),
        ("", None),
    ],
)
def test_the_source_of_a_keep_is_read_as_the_box_reads_it(path, source):
    assert box_tools.source_of("g21", path) == source


def test_a_solo_run_and_tools_without_a_database_index_nothing():
    import asyncio

    tools_ = Checked(Box())
    solo = team_task.SoloBox(uuid.uuid4(), uuid.uuid4())
    assert asyncio.run(tools_._record(solo, None, box_tools._APPEND, [{"source": None}])) is True
    stamp = team_task.TeamTask(uuid.uuid4(), uuid.uuid4(), 1, 1)
    assert asyncio.run(tools_._record(stamp, None, box_tools._SEAL)) is True


def test_two_tasks_that_kept_different_bytes_at_one_path_are_named():
    reader = team_task.TeamTask(uuid.uuid4(), uuid.uuid4(), 9, 1000)

    def row(n, sha):
        entry = {
            "source": ".home/p/a.py",
            "kept_as": f"intentions/x/tasks/{n}/out/kept-1-a.py",
            "size": 1,
            "sha256": sha,
        }
        return type(
            "Row",
            (),
            {"root_id": reader.root_id, "n": n, "member": "M", "title": "T", "short_id": 21, "files": [entry]},
        )

    block = team_work.outputs_block(reader, [row(1, "a" * 64), row(2, "b" * 64)], boxed=True, reads=True)
    assert 'Kept from one path with different bytes: ".home/p/a.py"' in block and "choose one" in block
    same = team_work.outputs_block(reader, [row(1, "a" * 64), row(2, "a" * 64)], boxed=True, reads=True)
    assert "different bytes" not in same


# ---- Codex review of 4a044481: each try its own, and a seal that is whole and final ---------------------------------


@pg
async def test_a_rerun_collects_only_its_own_list_and_a_late_keep_of_the_old_try_writes_nothing(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    first = await begin(tools_, stamp)
    old = tools_._tries[stamp.task_id]
    async with w.db.session() as s:  # a restart cut the run off; it was put back in the queue as the same row
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
        await s.commit()
    # A keep of the first try that comes late is not counted as the rerun's: no row is written, the try is partial.
    tools_._places = Box(b"late")
    assert await tools_._keep_output(stamp, old, "t1/late.txt", "late.txt", float("inf")) == (
        f"intentions/{w.root.id}/tasks/1/out/kept-1-late.txt",
        4,
    )
    assert old.partial and await _keeps(w) == []
    second = await begin(tools_, stamp)
    assert second != first
    # Once the rerun started here, the first try takes no keep at all: refused before anything is written.
    tools_._places = Box(b"later")
    with pytest.raises(box_tools._NotAllowed):
        await tools_._keep_output(stamp, old, "t1/later.txt", "later.txt", float("inf"))
    assert not list((tmp_path / f"intentions/{w.root.id}/tasks/1/out").glob("*later*"))
    # The first try's list and files are left in t1/out/<first>; the rerun's end reads its own list only.
    await finish(tools_, stamp, b"new.txt\n", b"new")
    assert [c[0] for c in tools_._places.calls] == [f"t1/out/{second}.list", f"t1/out/{second}/new.txt"]
    await ended(w, row)
    _reader_row, reader = await producer(w, 2)
    block = await outputs_loader(w.db, w.agent)(reader, True, True)
    assert digest(b"new") in block and "late" not in block
    [kept] = await _keeps(w)
    assert (kept.attempt, kept.run_id, kept.sealed_at is not None) == (1, row.run_id, True)


@pg
async def test_a_task_the_coordinator_gives_again_is_a_new_try(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/dropped.py", b"dropped")
    await finish(tools_, stamp)
    await ended(w, row, status="failed", outcome="errored")
    # The same task row, a new run, the same lost_runs.
    async with w.db.session() as s:
        run = Subtask(agent_id=w.agent, task="t", status="running")
        s.add(run)
        await s.flush()
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(run_id=run.id))
        await s.commit()
    row.run_id = run.id
    await keep(tools_, stamp, "t1/kept.py", b"kept")
    await finish(tools_, stamp)
    await ended(w, row)
    keeps = await _keeps(w)
    assert sorted((k.attempt, len(k.files), k.sealed_at is not None) for k in keeps) == [(0, 1, True), (0, 1, True)]
    _reader_row, reader = await producer(w, 2)
    block = await outputs_loader(w.db, w.agent)(reader, True, True)
    assert digest(b"kept") in block and digest(b"dropped") not in block


@pg
@pytest.mark.parametrize("landed", [False, True])
async def test_a_keep_cancelled_at_its_record_marks_the_try_partial_unless_it_landed(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    landed,
):
    import asyncio

    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/a.py", b"a")
    try_ = tools_._tries[stamp.task_id]
    real, started, release = box_tools.BoxTools._record, asyncio.Event(), asyncio.Event()

    async def held(self, task, try_, statement, files=None):
        if statement is box_tools._APPEND and files[0]["source"] == "t1/b.py":
            started.set()
            await release.wait()
            if not landed:
                return False  # the write never landed
        return await real(self, task, try_, statement, files)

    monkeypatch.setattr(box_tools.BoxTools, "_record", held)
    tools_._places = Box(b"b")
    call = asyncio.create_task(tools_.keep("t1/b.py", "b.py", _box=stamp, _run_id=row.run_id))
    await asyncio.wait_for(started.wait(), 5)
    call.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert try_.partial and not call.done()  # marked before the cancellation goes on, while the record is open
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert (tmp_path / f"intentions/{w.root.id}/tasks/1/out/kept-2-b.py").read_bytes() == b"b"
    assert try_.partial is not landed
    monkeypatch.setattr(box_tools.BoxTools, "_record", real)
    await finish(tools_, stamp)
    [k] = await _keeps(w)
    assert (k.partial, k.sealed_at is not None, len(k.files)) == (not landed, landed, 1 + landed)
    await ended(w, row)
    _reader_row, reader = await producer(w, 2)
    assert (digest(b"b") in await outputs_loader(w.db, w.agent)(reader, True, False)) is landed


@pg
async def test_an_earlier_run_that_ends_late_leaves_the_later_runs_try_alone(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    first_run = row.run_id
    await begin(tools_, stamp)
    async with w.db.session() as s:  # the coordinator gave the task again while the first run was still ending
        run = Subtask(agent_id=w.agent, task="t", status="running")
        s.add(run)
        await s.flush()
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(run_id=run.id))
        await s.commit()
    key = await begin(tools_, stamp)
    tools_._places = Box(b"x")
    await tools_.finish(stamp, first_run)  # the first run's end: the second's try is not its own
    answer = await tools_.keep("t1/late.py", "late.py", _box=stamp, _run_id=first_run)
    assert answer.get("is_error") and "did not start here" in answer["content"][0]["text"]
    assert not (tmp_path / f"intentions/{w.root.id}/tasks/1/out").exists()  # refused before anything was written
    assert await _keeps(w) == [] and not tools_._tries[stamp.task_id].partial
    tools_._places = Box(b"b")
    assert not (await tools_.keep("t1/b.py", "b.py", _box=stamp, _run_id=run.id)).get("is_error")
    tools_._places = Box(b"c.py\n", b"c")
    await tools_.finish(stamp, run.id)
    assert [c[0] for c in tools_._places.calls] == [f"t1/out/{key}.list", f"t1/out/{key}/c.py"]
    [k] = await _keeps(w)
    assert (k.run_id, k.sealed_at is not None, [e["source"] for e in k.files]) == (
        run.id,
        True,
        ["t1/b.py", f"t1/out/{key}/c.py"],
    )


@pg
async def test_nothing_is_added_after_the_seal_and_a_seal_again_changes_nothing(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    _row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/a.py", b"a")
    try_ = tools_._tries[stamp.task_id]
    await finish(tools_, stamp)
    [before] = await _keeps(w)
    entry = {"source": "t1/b.py", "kept_as": "x/kept-2-b.py", "size": 1, "sha256": digest(b"b")}
    assert await tools_._record(stamp, try_, box_tools._APPEND, [entry]) is False
    assert await tools_._record(stamp, try_, box_tools._PARTIAL) is False
    assert await tools_._record(stamp, try_, box_tools._SEAL) is True
    [after] = await _keeps(w)
    assert (after.files, after.sealed_at, after.partial) == (before.files, before.sealed_at, False)
    assert len(after.files) == 1


@pg
async def test_an_exact_repeat_is_recorded_once_and_another_source_is_kept(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    _row, stamp = await producer(w, 1)
    await begin(tools_, stamp)
    try_ = tools_._tries[stamp.task_id]
    entry = {"source": "t1/r.txt", "kept_as": "x/kept-1-r.txt", "size": 1, "sha256": digest(b"r")}
    alias = {**entry, "source": "t1/out/k/r.txt"}
    for files in ([entry], [entry], [alias], [entry]):
        assert await tools_._record(stamp, try_, box_tools._APPEND, files) is True
    [k] = await _keeps(w)
    assert k.files == [entry, alias]


@pg
@pytest.mark.parametrize(
    ("listed", "answers", "complete"),
    [
        (b"a.txt\nmissing.txt\n", (b"a", BoxRefused("no_file")), False),  # a named file is not there
        (b"a.txt\n../x\n", (b"a",), False),  # a name that cannot be kept
        (b"a.txt\n\n", (b"a",), True),
    ],
)
async def test_a_named_file_that_was_not_kept_makes_the_try_partial(runner_env, tmp_path, listed, answers, complete):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await finish(tools_, stamp, listed, *answers)
    assert (tmp_path / f"intentions/{w.root.id}/tasks/1/out/kept-1-a.txt").read_bytes() == b"a"
    [k] = await _keeps(w)
    assert (k.partial, k.sealed_at is not None, len(k.files)) == (not complete, complete, 1)
    await ended(w, row)
    _reader_row, reader = await producer(w, 2)
    assert (digest(b"a") in await outputs_loader(w.db, w.agent)(reader, True, False)) is complete


@pg
async def test_an_empty_list_seals_empty_and_one_that_cannot_be_read_never_seals(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    _row, stamp = await producer(w, 1)
    key = await begin(tools_, stamp)
    assert tools_._places.calls[-1][0] == f"mkdir -p t1/out/{key} && : > t1/out/{key}.list"  # its start made it
    await finish(tools_, stamp)  # the empty list
    [k] = await _keeps(w)
    assert (k.partial, k.sealed_at is not None, k.files) == (False, True, [])
    # A list the box could not read (it answers no_file for that too) after a keep by hand: never sealed.
    row2, stamp2 = await producer(w, 2)
    await keep(tools_, stamp2, "t2/a.py", b"a")
    await finish(tools_, stamp2, BoxRefused("no_file"))
    [k2] = [k for k in await _keeps(w) if k.task_id == row2.id]
    assert (k2.partial, k2.sealed_at, len(k2.files)) == (True, None, 1)
    # A list whose transfer failed: the end raises, and the try is marked partial all the same.
    row3, stamp3 = await producer(w, 3)
    await keep(tools_, stamp3, "t3/a.py", b"a")
    with pytest.raises(BoxRefused):
        await finish(tools_, stamp3, BoxRefused("transfer"))
    [k3] = [k for k in await _keeps(w) if k.task_id == row3.id]
    assert (k3.partial, k3.sealed_at) == (True, None) and stamp3.task_id not in tools_._tries
    # A start whose list could not be made (no room): its try is partial from the start.
    row4, stamp4 = await producer(w, 4)
    tools_._places = Box(ran(), ran(), ran(ended="disk"))
    await tools_.start(stamp4, [])
    await finish(tools_, stamp4)
    [k4] = [k for k in await _keeps(w) if k.task_id == row4.id]
    assert (k4.partial, k4.sealed_at) == (True, None)
    # One whose list command failed: the run starts all the same, and its try is partial.
    row5, stamp5 = await producer(w, 5)
    tools_._places = Box(ran(), ran(), ran(1))
    prompt = await tools_.start(stamp5, [])
    assert "could not make that list, so this try is partial" in prompt and "which is there, empty" not in prompt
    await finish(tools_, stamp5)
    [k5] = [k for k in await _keeps(w) if k.task_id == row5.id]
    assert (k5.partial, k5.sealed_at) == (True, None)


@pg
async def test_box_keep_through_the_dispatcher_takes_the_runs_own_subtask_id(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await begin(tools_, stamp)
    dispatcher = ToolDispatcher()
    dispatcher.register("box_keep", tools_.keep, box_tools.BOX_KEEP_SCHEMA)

    def ctx(run_id):
        return ExecutionContext(
            kind="subtask",
            session_id="subtask-1",
            intention_id=stamp.root_id,
            root_intention_id=stamp.root_id,
            authority=AUTHORITY_INTERNAL,
            worker_tools=frozenset({"box_keep", "box_run"}),
            team_task=stamp,
            subtask_id=run_id,
        )

    tools_._places = Box(b"x")
    text, error = await dispatcher.dispatch("box_keep", {"path": "t1/x.py"}, context=ctx(uuid.uuid4()))
    assert error and "did not start here" in text, text
    assert not (tmp_path / f"intentions/{w.root.id}/tasks/1/out").exists()
    tools_._places = Box(b"x")
    text, error = await dispatcher.dispatch("box_keep", {"path": "t1/x.py"}, context=ctx(row.run_id))
    assert not error, text
    [k] = await _keeps(w)
    assert [e["source"] for e in k.files] == ["t1/x.py"]


@pg
async def test_a_requeued_run_starting_here_again_keeps_the_old_runs_end_out_of_its_try(runner_env, tmp_path):  # noqa: F811
    import asyncio

    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    first_started, second_started = asyncio.Event(), asyncio.Event()

    async def first_run():  # its own asyncio task, as a worker runs it
        await begin(tools_, stamp)
        first_started.set()
        await second_started.wait()
        tools_._places = Box(b"")
        await tools_.finish(stamp, row.run_id)  # the same run id, but not its try any more

    async def second_run():
        await first_started.wait()
        async with w.db.session() as s:  # _settle put the same row back in the queue
            await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
            await s.commit()
        await begin(tools_, stamp)
        second_started.set()

    await asyncio.gather(asyncio.create_task(first_run()), asyncio.create_task(second_run()))
    assert stamp.task_id in tools_._tries and await _keeps(w) == []  # the old end neither ended nor sealed it

    async def second_end():
        box_tools._MINE.set({stamp.task_id: tools_._tries[stamp.task_id]})  # the second run's task, as it had it
        await keep(tools_, stamp, "t1/a.py", b"a")
        await finish(tools_, stamp)

    await asyncio.create_task(second_end())
    [k] = await _keeps(w)
    assert (k.attempt, k.sealed_at is not None, len(k.files)) == (1, True, 1)


@pg
async def test_each_try_has_the_keep_limits_of_its_own(runner_env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(box_tools, "KEPT_FILES", 2)
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/a", b"a")
    await finish(tools_, stamp, b"b\nc\n", b"b", b"c")  # c is one too many for this try
    [k] = await _keeps(w)
    assert (k.partial, len(k.files)) == (True, 2)
    async with w.db.session() as s:  # the rerun after a restart builds its files again
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
        await s.commit()
    await begin(tools_, stamp)
    await finish(tools_, stamp, b"b2\nc2\n", b"b2", b"c2")
    rerun = next(k for k in await _keeps(w) if k.attempt == 1)
    assert (rerun.partial, rerun.sealed_at is not None, len(rerun.files)) == (False, True, 2)
    folder = tmp_path / f"intentions/{w.root.id}/tasks/1/out"
    assert len(list(folder.iterdir())) == 4  # both tries' files stay


def _hashed_by_reading(monkeypatch) -> None:
    """The dedupe digest of a kept file read plainly, as the artifact reader is POSIX's."""
    read = lambda path, ws, limit, sink=None: digest((Path(ws) / path).read_bytes())  # noqa: E731
    monkeypatch.setattr(team_task, "copy_artifact", read)


async def _a_rerun_after(w, tools_, monkeypatch, *, files: int, size: int):
    """Try 0 of task 1 keeps ``a`` (3 bytes), then the restart's rerun begins. Its row and stamp."""
    monkeypatch.setattr(box_tools, "KEPT_FILES", files)
    monkeypatch.setattr(box_tools, "KEPT_BYTES", size)
    _hashed_by_reading(monkeypatch)
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/a", b"abc")
    await finish(tools_, stamp)
    async with w.db.session() as s:
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
        await s.commit()
    await begin(tools_, stamp)
    return row, stamp


@pg
@pytest.mark.parametrize(
    ("files", "size", "by_hand"),
    [(2, 1000, [("b", b"b"), ("c", b"c")]), (1000, 5, [("b", b"xyz")])],
    ids=["count", "bytes"],
)
async def test_an_earlier_tries_file_listed_again_counts_against_this_tries_limits(
    runner_env,  # noqa: F811
    tmp_path,
    monkeypatch,
    files,
    size,
    by_hand,
):
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    _row, stamp = await _a_rerun_after(w, tools_, monkeypatch, files=files, size=size)
    for name, data in by_hand:
        await keep(tools_, stamp, f"t1/{name}", data)
    await finish(tools_, stamp, b"a\n", b"abc")  # try 0's a, the same name and bytes: over this try's limit
    rerun = next(k for k in await _keeps(w) if k.attempt == 1)
    assert (rerun.partial, rerun.sealed_at) == (True, None)
    assert {f["kept_as"].rpartition("-")[2] for f in rerun.files} == {name for name, _ in by_hand}
    folder = tmp_path / f"intentions/{w.root.id}/tasks/1/out"
    assert len(list(folder.iterdir())) == 1 + len(by_hand)  # nothing written for it either


@pg
async def test_a_file_this_try_kept_listed_again_at_its_limits_is_free(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    _row, stamp = await _a_rerun_after(w, tools_, monkeypatch, files=2, size=5)
    await keep(tools_, stamp, "t1/b", b"xyz")
    await keep(tools_, stamp, "t1/c", b"de")  # two files, five bytes: both limits reached
    await finish(tools_, stamp, b"b\nc\n", b"xyz", b"de")
    rerun = next(k for k in await _keeps(w) if k.attempt == 1)
    assert (rerun.partial, rerun.sealed_at is not None) == (False, True)
    assert len({f["kept_as"] for f in rerun.files}) == 2  # each kept once, from two sources


@pg
async def test_a_new_start_ends_the_earlier_runs_keeps_before_its_box_commands(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await begin(tools_, stamp)
    run = tools_._tries[stamp.task_id].run
    async with w.db.session() as s:  # requeued: the next start is a new try of the same run
        await s.execute(update(TeamTask).where(TeamTask.id == row.id).values(lost_runs=1))
        await s.commit()
    tools_._places = Box(BoxDown("down"))  # its commands never run
    with pytest.raises(team_task.TeamTaskError):
        await tools_.start(stamp, [])
    tools_._places = Box(b"late")
    answer = await tools_.keep("t1/late", "late", _box=stamp, _run_id=run)
    assert answer.get("is_error") and "ended" in answer["content"][0]["text"]
    assert not (tmp_path / f"intentions/{w.root.id}/tasks/1/out").exists()
