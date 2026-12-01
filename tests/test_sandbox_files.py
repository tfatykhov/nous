"""F125: the files shared with the sandbox's programs: what is written and when, the request that gives the folder to a
goal, and what the status files mean. No database."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_sandbox_settings import OPEN, folders, ready, started  # noqa: F401

from nous.autonomy import sandbox_files
from nous.autonomy.sandbox_files import SandboxFiles, read_object, read_parts, session_started, status

ROOT = Path(__file__).resolve().parents[1]
posix = pytest.mark.skipif(os.name == "nt", reason="links, pipes and modes are POSIX's")


@pytest.fixture(autouse=True)
def set_up(request):
    """The box's programs have run on this server."""
    if "folders" in request.fixturenames:
        request.getfixturevalue("folders")("relay/relay.json", {"v": 1})


def owner(**over) -> SimpleNamespace:
    values = {"box_mode": "on", "box_goal": "G-0001", "box_home_mode": "open", "box_repositories": ("owner/Name",)}
    return SimpleNamespace(**{**values, **over})


def written(folders, name: str) -> dict:  # noqa: F811
    return json.loads((folders.conf / name).read_text(encoding="ascii"))


def requests(folders) -> list[Path]:  # noqa: F811
    return sorted((folders.conf / "keeper").glob("pick-*.json"))


def empty(folders, **answers) -> None:  # noqa: F811
    """A keeper whose folder has no goal, with its answers as ``id=(state, code)``."""
    now = int(time.time())
    folders("keeper/goal.json", {"v": 1, "goal": None, "state": "none", "time": now})
    rows = [{"id": name, "op": "change", "state": s, "code": c, "time": now} for name, (s, c) in answers.items()]
    folders("keeper/status.json", {"v": 1, "time": now, "goal": None, "problem": None, "answers": rows})


# ---- the settings files ------------------------------------------------------------------------------------------


async def test_the_two_files_hold_the_owners_settings(folders):  # noqa: F811
    before = datetime.now(UTC)
    files = SandboxFiles(owner())
    await files.sync()
    gate, relay = written(folders, "gate.json"), written(folders, "relay.json")
    stamp = gate.pop("written")
    at = datetime.fromisoformat(stamp)
    assert at.tzinfo is not None and abs((at - before).total_seconds()) < 5
    goals = {"g1": {"home_open": True}}
    assert gate == {"v": 2, "on": True, "home_open": True, "goals": goals, "blocked": [], "out_mb_hour": 10_000_000}
    assert relay == {"v": 2, "goals": {"g1": ["owner/Name"]}, "written": stamp}
    assert files.problem is None


@pytest.mark.parametrize("over", [{"box_mode": "off"}, {"box_goal": ""}, {"box_mode": "odd"}])
async def test_off_or_with_no_goal_the_relay_has_none_and_on_is_the_switch_alone(folders, over):  # noqa: F811
    await SandboxFiles(owner(**over)).sync()
    gate = written(folders, "gate.json")
    assert gate["on"] is ("box_mode" not in over) and bool(gate["goals"]) is ("box_goal" not in over)
    assert written(folders, "relay.json")["goals"] == {}
    assert requests(folders) == []


@pytest.mark.parametrize(("word", "is_open"), [("open", True), ("closed", False), ("odd", False)])
async def test_the_home_switch_is_written(folders, word, is_open):  # noqa: F811
    await SandboxFiles(owner(box_home_mode=word)).sync()
    assert written(folders, "gate.json")["home_open"] is is_open


@posix
async def test_the_boxs_programs_may_read_what_is_written(folders):  # noqa: F811
    old = os.umask(0o077)
    try:
        empty(folders)
        await SandboxFiles(owner()).sync()
    finally:
        os.umask(old)
    [request] = requests(folders)
    for path in (folders.conf / "gate.json", folders.conf / "relay.json", request):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE((folders.conf / "keeper").stat().st_mode) == 0o755


async def test_a_file_is_replaced_whole_and_nothing_else_stays(folders):  # noqa: F811
    (folders.conf / ".gate.json.part").write_text("rest of a write that was cut off")
    files = SandboxFiles(owner())
    await files.sync()
    files.settings = owner(box_home_mode="closed")
    await files.sync()
    assert written(folders, "gate.json")["home_open"] is False
    assert {path.name for path in folders.conf.iterdir()} == {"gate.json", "relay.json", "keeper"}


async def test_on_a_server_without_the_box_nothing_is_written(folders, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sandbox_files, "CONF", folders.conf / "none")
    files = SandboxFiles(owner())
    await files.sync()
    assert files.problem is None and list(folders.conf.iterdir()) == []


async def test_before_the_boxs_programs_have_run_nothing_is_written(folders):  # noqa: F811
    (folders.status / "relay/relay.json").unlink()
    await SandboxFiles(owner()).sync()
    assert list(folders.conf.iterdir()) == []
    folders("gate/gate.json", {"why": "settings"})
    await SandboxFiles(owner()).sync()
    assert written(folders, "gate.json")["on"] is True


async def test_an_off_is_written_also_when_no_status_can_be_read(folders):  # noqa: F811
    files = SandboxFiles(owner())
    await files.sync()
    assert written(folders, "gate.json")["on"] is True
    (folders.status / "relay/relay.json").unlink()
    files.settings = owner(box_mode="off")
    await files.sync()
    assert written(folders, "gate.json")["on"] is False and files.problem is None


async def test_a_failed_write_is_kept_with_its_first_time_until_one_works(folders, monkeypatch):  # noqa: F811
    files = SandboxFiles(owner())
    ready(folders)
    with monkeypatch.context() as m:

        def fail(*_):
            raise OSError("no")

        m.setattr(sandbox_files, "_write", fail)
        await files.sync()
        first = files.problem
        await files.sync()
    assert first is not None and files.problem == first
    line = _status(files=files)
    assert line["tone"] == "error" and line["text"] == sandbox_files.NOT_WRITTEN and line["since"]
    assert _status(files=files, mode="off")["text"] == f"{sandbox_files.NOT_WRITTEN} {sandbox_files.MAY_GO_ON}"
    for part in ("box/box.json", "gate/gate.json", "relay/relay.json", "keeper/status.json"):
        (folders.status / part).unlink()
    assert _status(files=files)["text"] == sandbox_files.NOT_WRITTEN  # also while no status can be read
    ready(folders)
    await files.sync()
    assert files.problem is None and _status(files=files)["tone"] == "ok"


async def test_it_writes_at_the_start_at_a_change_and_by_itself(folders, monkeypatch):  # noqa: F811
    files = SandboxFiles(owner())
    files.start()
    try:
        await _until(lambda: (folders.conf / "gate.json").exists())
        files.settings = owner(box_home_mode="closed")
        files.changed()
        await _until(lambda: written(folders, "gate.json")["home_open"] is False)
    finally:
        await files.close()
    monkeypatch.setattr(sandbox_files, "EVERY_S", 0.05)
    (folders.conf / "gate.json").unlink()
    files.start()
    try:
        await _until(lambda: (folders.conf / "gate.json").exists())
        (folders.conf / "gate.json").unlink()
        await _until(lambda: (folders.conf / "gate.json").exists())
    finally:
        await files.close()


async def test_one_change_is_written_once(folders, monkeypatch):  # noqa: F811
    files = SandboxFiles(owner())
    synced = []
    real = files.sync

    async def count():
        synced.append(1)
        await real()

    monkeypatch.setattr(files, "sync", count)
    files.start()
    try:
        await _until(lambda: len(synced) == 1)
        files.changed()
        await _until(lambda: len(synced) == 2)
        await asyncio.sleep(0.2)
        assert len(synced) == 2
    finally:
        await files.close()


async def test_the_writer_goes_on_after_a_failure(folders, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sandbox_files, "EVERY_S", 0.05)
    tried = []
    real = sandbox_files._write

    def fail_once(*args):
        tried.append(1)
        if len(tried) == 1:
            raise RuntimeError("no")
        real(*args)

    monkeypatch.setattr(sandbox_files, "_write", fail_once)
    files = SandboxFiles(owner())
    files.start()
    try:
        await _until(lambda: (folders.conf / "relay.json").exists())
    finally:
        await files.close()


async def _until(true) -> None:
    for _ in range(400):
        try:
            if true():
                return
        except OSError:  # the file is being replaced (Windows)
            pass
        await asyncio.sleep(0.01)
    raise AssertionError("not in time")


# ---- giving the folder to a goal ---------------------------------------------------------------------------------


async def test_an_empty_folder_is_asked_for_once(folders):  # noqa: F811
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    [path] = requests(folders)
    request = json.loads(path.read_text(encoding="ascii"))
    assert request == {"v": 1, "id": path.stem, "time": request["time"], "op": "change", "goal": "g1"}
    assert abs(request["time"] - time.time()) < 5
    await files.sync()
    await SandboxFiles(owner()).sync()  # after a restart of the application
    assert requests(folders) == [path]


async def test_an_answered_request_is_deleted_and_a_running_one_is_not(folders):  # noqa: F811
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    [path] = requests(folders)
    empty(folders, **{path.stem: ("running", None)})
    await files.sync()
    assert requests(folders) == [path]
    empty(folders, **{path.stem: ("done", None)})
    folders("keeper/goal.json", {"v": 1, "goal": "g1", "state": "ready", "time": 1})
    await files.sync()
    assert requests(folders) == []


async def test_a_refused_one_is_made_again_after_ten_minutes_with_another_id(folders):  # noqa: F811
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    [path] = requests(folders)
    empty(folders, **{path.stem: ("refused", "work_not_empty")})
    await files.sync()
    await files.sync()
    assert requests(folders) == [] and files.refused.code == "work_not_empty"
    files.refused.at -= 601
    await files.sync()
    [again] = requests(folders)
    assert again.name != path.name


async def test_another_goal_is_asked_for_at_once_after_one_was_refused(folders):  # noqa: F811
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    [path] = requests(folders)
    empty(folders, **{path.stem: ("refused", "work_not_empty")})
    await files.sync()
    files.settings = owner(box_goal="G-0002")
    await files.sync()
    [again] = requests(folders)
    assert again.stem.endswith("-g2") and files.refused is None


async def test_another_pick_takes_the_place_of_one_that_waits(folders):  # noqa: F811
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    files.settings = owner(box_goal="G-0002")
    await files.sync()
    [path] = requests(folders)
    assert path.stem.endswith("-g2")
    files.settings = owner(box_mode="off")
    await files.sync()
    assert requests(folders) == []


@pytest.mark.parametrize("state", ["ready", "changing", "error"])
async def test_a_folder_that_is_not_empty_is_not_asked_for(folders, state):  # noqa: F811
    empty(folders)
    folders("keeper/goal.json", {"v": 1, "goal": "g2" if state == "ready" else None, "state": state, "time": 1})
    await SandboxFiles(owner()).sync()
    assert requests(folders) == []


async def test_other_files_of_the_folder_are_not_touched(folders):  # noqa: F811
    empty(folders, r1=("done", None))
    (folders.conf / "keeper").mkdir()
    for name in ("r1.json", "pick-1-G1.json", "pick-1-g1.json.old"):
        (folders.conf / "keeper" / name).write_text("{}")
    await SandboxFiles(owner()).sync()
    names = {path.name for path in (folders.conf / "keeper").iterdir()}
    assert {"r1.json", "pick-1-G1.json", "pick-1-g1.json.old"} < names


async def test_the_first_goal_is_kept_and_another_store_is_asked_for_nothing(folders):  # noqa: F811
    ready(folders)
    files = SandboxFiles(owner())
    await files.sync()
    assert written(folders, "picked.json") == {"v": 1, "goal": "g1"}
    empty(folders)
    await files.sync()
    assert requests(folders) == []
    line = _status(files=files)
    assert line["tone"] == "error" and "the wrong store is mounted" in line["text"] and "G-0001" in line["text"]
    ready(folders, "g2")
    await files.sync()
    assert written(folders, "picked.json") == {"v": 1, "goal": "g1"}
    assert "the wrong store is mounted" in _status(files=files)["text"]
    ready(folders)
    assert _status(files=files)["tone"] == "ok"
    folders("keeper/goal.json", {"v": 1, "goal": None, "state": "error", "time": 1})
    assert "the folder is not ready" in _status(files=files)["text"]


async def test_the_first_goal_is_kept_also_while_the_sandbox_is_off(folders):  # noqa: F811
    ready(folders)
    await SandboxFiles(owner(box_mode="off")).sync()
    assert written(folders, "picked.json")["goal"] == "g1"
    (folders.conf / "picked.json").write_text('{"v": 1, "goal": "../x"}')
    assert read_parts().picked is None


@pytest.mark.parametrize(
    ("over", "number", "asked"),
    [({}, 1, 1), ({}, 2, 0), ({"box_mode": "off"}, 1, 0), ({"box_goal": ""}, 1, 0)],
)
def test_a_session_of_the_goal_asks_for_a_snapshot(folders, over, number, asked):  # noqa: F811
    (folders.conf / "keeper").mkdir()
    session_started(owner(**over), number, 7)
    session_started(owner(**over), number, 7)  # the start was tried again
    rows = started(folders)
    assert len(rows) == asked
    for row in rows:
        assert row == {"v": 1, "id": row["id"], "time": row["time"], "op": "session_start", "goal": "g1"}
        assert row["id"] == "start-7-g1"
        assert (folders.conf / "keeper" / f"{row['id']}.json").exists()


def test_a_session_starts_also_when_it_cannot_be_asked_for(folders, monkeypatch):  # noqa: F811
    session_started(owner(), 1, 1)  # the folder is not there
    session_started(object(), 1, 1)
    (folders.conf / "keeper").mkdir()

    def fail(*_):
        raise OSError("no")

    monkeypatch.setattr(sandbox_files, "_write", fail)
    session_started(owner(), 1, 1)
    assert started(folders) == []


async def test_an_answered_request_for_a_snapshot_is_deleted_and_never_stands_in_for_a_pick(folders):  # noqa: F811
    (folders.conf / "keeper").mkdir()
    session_started(owner(), 1, 1)
    [row] = started(folders)
    empty(folders)
    files = SandboxFiles(owner())
    await files.sync()
    assert started(folders) == [row] and len(requests(folders)) == 1
    for path in requests(folders):
        path.unlink()
    empty(folders, **{row["id"]: ("refused", "wrong_goal")})
    await files.sync()
    assert started(folders) == [] and files.refused is None


# ---- the box's programs read what is written ---------------------------------------------------------------------


def _program(name: str):
    path = ROOT / "box" / f"{name}.py"
    if not path.exists() or os.name == "nt":
        pytest.skip(f"box/{name}.py is not here or not for this system")
    spec = importlib.util.spec_from_file_location(f"box_{name}_under_test", path)
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_gate_takes_its_settings(folders):  # noqa: F811
    gate = _program("gate")
    await SandboxFiles(owner()).sync()
    taken = gate.Settings.parse((folders.conf / "gate.json").read_bytes(), time.time())
    assert (taken.on, taken.home_open, taken.blocked) == (True, True, frozenset())


async def test_a_file_that_gets_old_closes_the_home_network_and_not_the_gate(folders, monkeypatch):  # noqa: F811
    gate = _program("gate")
    await SandboxFiles(owner()).sync()
    now = [time.time()]
    g = gate.Gate.__new__(gate.Gate)
    g.conf, g.wall, g.settings, g.opened = folders.conf / "gate.json", lambda: now[0], None, True
    g.host = gate.Host.parse("192.0.2.0/24", "192.0.2.2", "22")
    g.ok, g.checked, g.clock = True, 0.0, lambda: 0.0
    assert g.closed() is None and g.home_closed() is None
    now[0] += 660
    assert g.closed() is None and g.home_closed() == "settings"


async def test_the_relay_takes_its_list_and_the_same_names(folders):  # noqa: F811
    relay = _program("relay")
    await SandboxFiles(owner()).sync()
    taken = relay.parse_list((folders.conf / "relay.json").read_bytes(), time.time())
    assert (taken.state, taken.goals) == ("ok", {"g1": frozenset({"owner/Name"})})
    assert relay.LIST_ROWS == sandbox_files.sandbox.MAX_REPOSITORIES
    for name in ("a/b", "a/b.git", "a/.", "a/..", "a/...", "-a/b", "a/b/c", "a/b\n", "A_-9/x._-", "a/" + "b" * 101):
        assert relay.is_repository(name) == sandbox_files.sandbox.is_repository(name), name


async def test_the_keeper_takes_the_request(folders):  # noqa: F811
    keeper = _program("keeper")
    (folders.conf / "keeper").mkdir()
    session_started(owner(), 1, 1)
    [row] = started(folders)
    [path] = (folders.conf / "keeper").glob("start-*.json")
    assert keeper.read_request(path.read_bytes(), path.stem) == row


# ---- reading -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"[]",
        b"1",
        b'{"v": NaN}',
        b"\xff",
        b"[" * 100_000,
        b'{"a": "' + b"x" * 70_000 + b'"}',
        b"{}" + b" " * 70_000,
    ],
    ids=["empty", "cut", "list", "number", "nan", "bytes", "deep", "large", "padded"],
)
def test_anything_but_a_small_object_is_not_read(tmp_path, raw):
    path = tmp_path / "f.json"
    path.write_bytes(raw)
    assert read_object(path) is None and read_object(tmp_path / "none") is None and read_object(tmp_path) is None
    path.write_bytes(b'{"v": 1}')
    assert read_object(path) == {"v": 1}


@posix
def test_a_link_and_a_pipe_are_not_read(tmp_path):
    (tmp_path / "real").write_text('{"v": 1}')
    (tmp_path / "link").symlink_to(tmp_path / "real")
    os.mkfifo(tmp_path / "pipe")
    assert read_object(tmp_path / "real") == {"v": 1}
    assert read_object(tmp_path / "link") is None and read_object(tmp_path / "pipe") is None


def _status(now: float | None = None, files: SandboxFiles | None = None, **over) -> dict:
    values = {"mode": "on", "goal": "G-0001", "goal_state": "active", "repositories": 0, **over}
    return status(read_parts(), files=files, now=now or time.time(), **values)


def test_the_sentence_while_all_is_well(folders):  # noqa: F811
    ready(folders)
    text = f"On for G-0001. All checks pass. {OPEN} 2 commands running."
    assert _status() == {"tone": "ok", "text": text, "since": None}


def test_the_owners_own_reasons_come_before_the_programs(folders):  # noqa: F811
    (folders.status / "relay/relay.json").unlink()
    assert _status()["text"] == sandbox_files.NOT_INSTALLED
    folders("gate/gate.json", {})
    assert _status(mode="off") == {"tone": "off", "text": "Off. No command can run.", "since": None}
    assert _status(goal="", goal_state=None)["text"] == "Closed: no goal is picked."
    assert "is not there any more" in _status(goal_state=None)["text"]
    assert "is finished" in _status(goal_state="failed")["text"]
    assert _status(goal_state="paused")["text"].startswith("Closed: the command server and the web gate")


@pytest.mark.parametrize(
    ("path", "key", "words"),
    [
        ("box/box.json", "written", "the command server does not report"),
        ("gate/gate.json", "written", "the web gate does not report"),
        ("keeper/status.json", "time", "the snapshot keeper does not report"),
    ],
)
def test_a_part_whose_status_is_old_is_said_with_its_last_time(folders, path, key, words):  # noqa: F811
    ready(folders)
    value = json.loads((folders.status / path).read_text())
    at = int(time.time()) - 200
    value[key] = datetime.fromtimestamp(at, UTC).isoformat() if path.startswith("gate") else at
    folders(path, value)
    line = _status()
    assert line["tone"] == "error" and words in line["text"]
    assert line["since"] == datetime.fromtimestamp(at, UTC).isoformat()
    for odd in (None, True, "soon", 1e9, int(time.time()) + 500, -1, 1 << 70):
        folders(path, {**value, key: odd})
        assert words in _status()["text"], odd


def test_commands_that_still_run_are_said_while_it_is_off_or_the_goal_is_finished(folders):  # noqa: F811
    ready(folders)
    assert _status(mode="off") == {"tone": "warn", "text": "Off. 2 commands still running.", "since": None}
    assert _status(goal_state="done")["text"].endswith("2 commands still running.")
    value = json.loads((folders.status / "box/box.json").read_text())
    folders("box/box.json", {**value, "written": int(time.time()) - 200})
    assert _status(mode="off")["text"] == "Off. No command can run."
    assert _status(goal_state="done")["text"].endswith("No command runs for it.")


@pytest.mark.parametrize("activity", ["old", "missing", "bad", None, "<b>"])
def test_a_box_that_cannot_record_its_commands_is_not_a_plain_ready(folders, activity):  # noqa: F811
    ready(folders)
    value = json.loads((folders.status / "keeper/status.json").read_text())
    folders("keeper/status.json", {**value, "activity": activity})
    line = _status()
    assert line["tone"] == "warn" and "All checks pass" not in line["text"] and "may be refused" in line["text"]


def test_a_box_that_is_not_open_names_its_checks(folders):  # noqa: F811
    ready(folders)
    now = int(time.time())
    folders("box/box.json", {"v": 1, "open": False, "why": ["public", "work"], "commands": 0, "written": now})
    text = _status()["text"]
    assert "direct way out" in text and "work folder" in text
    for why in (["<b>x</b>"], "public", None, [["public"]], [{}], 5):
        folders("box/box.json", {"v": 1, "open": False, "why": why, "commands": 0, "written": now})
        assert _status()["text"] == "Closed: this version does not know the reason."
    folders("box/box.json", {"v": 1, "open": 1, "why": [], "commands": 0, "written": now})
    assert _status()["tone"] == "error"


@pytest.mark.parametrize("count", [0, 1, "3", True, -1, None])
def test_the_commands_are_a_count(folders, count):  # noqa: F811
    ready(folders)
    value = json.loads((folders.status / "box/box.json").read_text())
    folders("box/box.json", {**value, "commands": count})
    text = _status()["text"]
    assert text.endswith("1 command running." if count == 1 and type(count) is int else "No command is running.")


def test_the_gate_closed_is_said_with_its_reason(folders):  # noqa: F811
    ready(folders, home="closed", why="starting")
    assert "the web gate is closed (it has not been checked yet)" in _status()["text"]


def test_what_the_gate_says_of_the_home_network_is_one_sentence_each(folders):  # noqa: F811
    texts = set()
    for state, tone in (
        ("open", "ok"),
        ("closed_by_owner", "ok"),
        ("closed_by_check", "warn"),
        ("closed_by_settings", "warn"),
        ("closed_by_host", "warn"),
        ("odd", "warn"),
        (["open"], "warn"),
        ("<b>", "warn"),
    ):
        ready(folders, home=state, never=3)
        line = _status()
        assert line["tone"] == tone and line["text"].startswith("On for G-0001.") and "<b>" not in line["text"]
        assert ("All checks pass." in line["text"]) is (tone == "ok"), state
        assert bool(line["since"]) is (isinstance(state, str) and state.startswith("closed_by_") and tone == "warn")
        texts.add(line["text"])
    assert len(texts) == 6


def test_an_empty_never_list_is_said_while_it_is_open(folders):  # noqa: F811
    ready(folders)
    assert OPEN in _status()["text"]
    for never in (3, None, False, "0"):
        ready(folders, never=never)
        assert "never list" not in _status()["text"], never
    ready(folders, home="closed_by_owner")
    assert "never list" not in _status()["text"]


def test_an_old_check_is_not_called_open(folders):  # noqa: F811
    old = datetime.fromtimestamp(time.time() - 700, UTC).isoformat()
    for checked in (old, None):
        ready(folders, checked=checked)
        line = _status()
        assert (
            line["tone"] == "warn" and "last check is too old" in line["text"] and bool(line["since"]) is bool(checked)
        )
        ready(folders, checked=checked, home="closed_by_check")
        line = _status()
        assert "closed by a failed check" in line["text"] and line["since"]


def test_the_folder(folders):  # noqa: F811
    ready(folders, "g2")
    assert "the folder belongs to G-0002" in _status()["text"]
    ready(folders)
    empty(folders)
    assert "is being given to G-0001" in _status()["text"]
    files = SandboxFiles(owner(), refused=sandbox_files.Refused("g1", "work_not_empty", time.time()))
    line = _status(files=files)
    assert "the folder is not empty" in line["text"] and line["tone"] == "error" and line["since"]
    for state in ("error", "changing", "odd", None):
        folders("keeper/goal.json", {"v": 1, "goal": None, "state": state, "time": 1})
        assert "the folder is not ready" in _status()["text"]
    folders("keeper/goal.json", {"v": 1, "goal": "<b>", "state": "ready", "time": 1})
    assert "<b>" not in _status()["text"] and "not ready" in _status()["text"]


def test_a_problem_of_the_snapshots_is_said_beside_the_rest(folders):  # noqa: F811
    ready(folders)
    value = json.loads((folders.status / "keeper/status.json").read_text())
    folders("keeper/status.json", {**value, "problem": {"code": "store_full", "since": 1_790_000_000}})
    line = _status()
    assert line["tone"] == "warn" and line["text"].endswith(
        "No new snapshot is made: the disk of the snapshots is full."
    )
    assert line["since"] == datetime.fromtimestamp(1_790_000_000, UTC).isoformat()


def test_the_relay_matters_once_there_is_a_repository(folders):  # noqa: F811
    ready(folders)
    relay = json.loads((folders.status / "relay/relay.json").read_text())
    old = datetime.fromtimestamp(time.time() - 700, UTC).isoformat()
    for value, words in (
        ({**relay, "why": "not_configured"}, "a value of the server is missing"),
        ({**relay, "why": "odd"}, "does not know the reason"),
        ({**relay, "checked": old}, "its last check is too old"),
        ({**relay, "checked": None}, "its last check is too old"),
        ({**relay, "written": old}, "the relay does not report"),
    ):
        folders("relay/relay.json", value)
        assert _status(repositories=1)["text"].endswith(f"The repositories cannot be reached: {_sentence(words)}.")
        assert _status()["tone"] == "ok"
    (folders.status / "relay/relay.json").unlink()
    assert "the relay has not been started" in _status(repositories=1)["text"]


def _sentence(words: str) -> str:
    return "this version does not know the reason" if words.startswith("does not") else words
