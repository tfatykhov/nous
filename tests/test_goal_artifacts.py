"""F126 PR 1: every file a team task keeps from the sandbox is indexed with where it came from, and a later member of
the goal is shown the kept files of the tasks that are done, without the coordinator naming them."""

from __future__ import annotations

import hashlib
import json
import uuid

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import select, update
from team_support import team_task as task_row
from test_box_tools import Box, Checked, posix
from test_goal_teams_assign import OUT, assign, rows, world
from test_team_member_files import _ended_session

from nous import team_task
from nous.api import box_tools
from nous.api.execution_context import ExecutionContext
from nous.api.tools import ToolDispatcher
from nous.autonomy import sandbox
from nous.box.client import BoxRefused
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


async def keep(tools_: Indexed, stamp, path: str, data: bytes, name: str | None = None) -> str:
    tools_._places = Box(data)
    answer = await tools_.keep(path, name or path.rpartition("/")[2], _box=stamp)
    text = answer["content"][0]["text"]
    assert not answer.get("is_error"), text
    return text


async def finish(tools_: Indexed, stamp, *answers) -> None:
    tools_._places = Box(*(answers or (BoxRefused("no_file"),)))
    await tools_.finish(stamp)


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
        source = path if not path.endswith("README.md") else "t1/out/README.md"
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
async def test_a_try_whose_keep_was_not_indexed_is_not_sealed(runner_env, tmp_path, monkeypatch):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    real = box_tools.BoxTools._record

    async def lost_once(self, task, files, *, seal=False):
        return False if files and files[0]["source"] == "t1/out/r.txt" else await real(self, task, files, seal=seal)

    monkeypatch.setattr(box_tools.BoxTools, "_record", lost_once)
    await finish(tools_, stamp, b"r.txt\n", b"r")
    assert (tmp_path / f"intentions/{w.root.id}/tasks/1/out/kept-1-r.txt").read_bytes() == b"r"
    assert [k.sealed_at for k in await _keeps(w)] == []
    # A file kept by hand whose record was lost holds the seal of its try back too.
    monkeypatch.setattr(box_tools.BoxTools, "_record", real)
    row2, stamp2 = await producer(w, 2)

    async def lost(self, task, files, *, seal=False):
        return False

    monkeypatch.setattr(box_tools.BoxTools, "_record", lost)
    await keep(tools_, stamp2, "t2/a.py", b"a")
    monkeypatch.setattr(box_tools.BoxTools, "_record", real)
    await finish(tools_, stamp2)
    assert [k for k in await _keeps(w) if k.task_id == row2.id] == []
    await finish(tools_, stamp2)  # a later try in this process is not held back
    assert [k.sealed_at is not None for k in await _keeps(w) if k.task_id == row2.id] == [True]


@posix  # a kept file is compared through a folder handle, which Windows has not
@pg
async def test_a_listed_file_kept_already_is_indexed_with_the_earlier_kept_file(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    tools_ = Indexed(w, Box())
    row, stamp = await producer(w, 1)
    await keep(tools_, stamp, "t1/out/r.txt", b"r")
    await finish(tools_, stamp, b"r.txt\n", b"r")  # the same name and bytes: the earlier kept file
    [entry] = await _keeps(w)
    kept = f"intentions/{w.root.id}/tasks/1/out/kept-1-r.txt"
    assert entry.sealed_at is not None
    assert sorted(p.name for p in (tmp_path / kept).parent.iterdir()) == ["kept-1-r.txt"]
    assert entry.files == [{"source": "t1/out/r.txt", "kept_as": kept, "size": 1, "sha256": digest(b"r")}] * 2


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
    assert not error and "Page 1 of 1, 2 kept files" in text, text
    assert f", of an earlier session, kept in intentions/{earlier.root_id}/tasks/2/out/:" in text
    assert digest(b"old") in text and digest(b"new") in text and '"kept-1-old.py"' in text
    # An earlier session's t2 is this session's: no sandbox path is given for its files.
    assert 'from "t2/old.py"' not in text and 'from "t2/new.py"' in text
    assert (await dispatcher.dispatch("read_goal_file", {"page": 2}, context=ctx))[1]
    assert (await dispatcher.dispatch("read_goal_file", {"page": 0}, context=ctx))[1]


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
            s.add(TeamTaskKeep(agent_id=w.agent, task_id=row.id, attempt=0, files=[entry], sealed_at=row.created_at))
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
    assert error and 'kept from ".home/logaudit/dist/logaudit.zip"' in text and digest(data) in text, text
    assert "live hint" in text and "under t1/" not in text


def test_the_block_stays_within_its_bound():
    reader = team_task.TeamTask(uuid.uuid4(), uuid.uuid4(), 25, 1000)
    long = "/".join(["d" * 60] * 5)  # SOURCE_CHARS-long paths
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
    assert "read_goal_file with no path lists them once one has" in team_work.outputs_block(
        reader, [], boxed=True, reads=True
    )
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
    assert asyncio.run(tools_._record(solo, [{"source": None}])) is True
    assert asyncio.run(tools_._record(team_task.TeamTask(uuid.uuid4(), uuid.uuid4(), 1, 1), [])) is True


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
    assert 'with different bytes, so choose one and say which in your report: ".home/p/a.py"' in block
    same = team_work.outputs_block(reader, [row(1, "a" * 64), row(2, "a" * 64)], boxed=True, reads=True)
    assert "different bytes" not in same
