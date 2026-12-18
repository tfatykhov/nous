"""F125: the files shared with the sandbox's programs: what is written and when, the snapshot a session asks for, and
what the status files mean. No database."""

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
from nous.autonomy.sandbox import GoalSandbox
from nous.autonomy.sandbox_files import (
    SandboxFiles,
    goal_status,
    goals_changed,
    read_object,
    read_parts,
    session_started,
    status,
)

ROOT = Path(__file__).resolve().parents[1]
posix = pytest.mark.skipif(os.name == "nt", reason="links, pipes and modes are POSIX's")


@pytest.fixture(autouse=True)
def set_up(request):
    """The box's programs have run on this server."""
    if "folders" in request.fixturenames:
        request.getfixturevalue("folders")("relay/relay.json", {"v": 1})


def owner(**over) -> SimpleNamespace:
    return SimpleNamespace(**{"box_mode": "on", "box_home_mode": "open", **over})


GOALS = {"g1": GoalSandbox(True, True, ("owner/Name",)), "g2": GoalSandbox(True, False)}


def files_of(goals=GOALS, **over) -> SandboxFiles:
    """The writer, with the goals that may use the sandbox."""

    async def read():
        if isinstance(goals, Exception):
            raise goals
        return goals

    return SandboxFiles(owner(**over), read)


def goal(**over) -> SimpleNamespace:
    values = {"short_id": 1, "sandbox": True, "state": "active", "team": True, "mix_private_web": False}
    return SimpleNamespace(**{**values, **over})


def written(folders, name: str) -> dict:  # noqa: F811
    return json.loads((folders.conf / name).read_text(encoding="ascii"))


# ---- the settings files ------------------------------------------------------------------------------------------


async def test_the_two_files_hold_the_owners_settings_and_each_goals(folders):  # noqa: F811
    before = datetime.now(UTC)
    files = files_of()
    await files.sync()
    gate, relay = written(folders, "gate.json"), written(folders, "relay.json")
    stamp = gate.pop("written")
    at = datetime.fromisoformat(stamp)
    assert at.tzinfo is not None and abs((at - before).total_seconds()) < 5
    goals = {"g1": {"home_open": True}, "g2": {"home_open": False}}
    assert gate == {"v": 2, "on": True, "home_open": True, "goals": goals, "blocked": [], "out_mb_hour": 10_000_000}
    assert relay == {"v": 2, "goals": {"g1": ["owner/Name"], "g2": []}, "written": stamp}
    assert files.problem is None


@pytest.mark.parametrize("word", ["on", "off", "odd"])
async def test_on_is_the_switch_alone_and_no_goal_is_named_while_it_is_off(folders, word):  # noqa: F811
    await files_of({}, box_mode="on").sync()
    assert written(folders, "gate.json")["on"] is True and written(folders, "relay.json")["goals"] == {}
    await files_of(box_mode=word).sync()
    gate, relay = written(folders, "gate.json"), written(folders, "relay.json")
    assert gate["on"] is (word == "on")
    assert set(gate["goals"]) == set(relay["goals"]) == (set(GOALS) if word == "on" else set())


async def test_an_off_arrives_while_the_goals_cannot_be_read(folders):  # noqa: F811
    files = files_of()
    await files.sync()
    assert written(folders, "gate.json")["on"] is True
    files.settings, files.goals = owner(box_mode="off"), files_of(RuntimeError("no")).goals
    await files.sync()
    assert written(folders, "gate.json")["on"] is False and written(folders, "relay.json")["goals"] == {}
    assert files.problem is None


async def test_the_goals_are_read_only_where_there_is_a_sandbox_that_is_on(folders):  # noqa: F811
    reads = []

    async def read():
        reads.append(1)
        return GOALS

    for over in ({"box_mode": "off"}, {}):
        await SandboxFiles(owner(**over), read).sync()
    assert len(reads) == 1
    for path in (folders.conf / "gate.json", folders.status / "relay/relay.json"):
        path.unlink()
    assert not read_parts().installed
    files = SandboxFiles(owner(), read)
    await files.sync()
    assert len(reads) == 1 and files.problem is None


async def test_goals_that_cannot_be_read_write_nothing_and_are_said(folders):  # noqa: F811
    files = files_of(RuntimeError("no"))
    await files.sync()
    assert files.problem is not None and list(folders.conf.iterdir()) == []
    files.goals = files_of().goals
    await files.sync()
    assert files.problem is None and written(folders, "gate.json")["goals"]


@pytest.mark.parametrize(("word", "is_open"), [("open", True), ("closed", False), ("odd", False)])
async def test_the_home_switch_is_written(folders, word, is_open):  # noqa: F811
    await files_of(box_home_mode=word).sync()
    assert written(folders, "gate.json")["home_open"] is is_open


@posix
async def test_the_boxs_programs_may_read_what_is_written(folders):  # noqa: F811
    old = os.umask(0o077)
    try:
        await files_of().sync()
        session_started(owner(), goal(), 1)
    finally:
        os.umask(old)
    [request] = (folders.conf / "keeper").glob("start-*.json")
    for path in (folders.conf / "gate.json", folders.conf / "relay.json", request):
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert stat.S_IMODE((folders.conf / "keeper").stat().st_mode) == 0o755


async def test_a_file_is_replaced_whole_and_nothing_else_stays(folders):  # noqa: F811
    (folders.conf / ".gate.json.part").write_text("rest of a write that was cut off")
    files = files_of()
    await files.sync()
    files.settings = owner(box_home_mode="closed")
    await files.sync()
    assert written(folders, "gate.json")["home_open"] is False
    assert {path.name for path in folders.conf.iterdir()} == {"gate.json", "relay.json", "keeper"}


async def test_on_a_server_without_the_box_nothing_is_written(folders, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sandbox_files, "CONF", folders.conf / "none")
    files = files_of()
    await files.sync()
    assert files.problem is None and list(folders.conf.iterdir()) == []


async def test_before_the_boxs_programs_have_run_nothing_is_written(folders):  # noqa: F811
    (folders.status / "relay/relay.json").unlink()
    await files_of().sync()
    assert list(folders.conf.iterdir()) == []
    folders("gate/gate.json", {"why": "settings"})
    await files_of().sync()
    assert written(folders, "gate.json")["on"] is True


async def test_an_off_is_written_also_when_no_status_can_be_read(folders):  # noqa: F811
    files = files_of()
    await files.sync()
    assert written(folders, "gate.json")["on"] is True
    (folders.status / "relay/relay.json").unlink()
    files.settings = owner(box_mode="off")
    await files.sync()
    assert written(folders, "gate.json")["on"] is False and files.problem is None


async def test_a_failed_write_is_kept_with_its_first_time_until_one_works(folders, monkeypatch):  # noqa: F811
    files = files_of()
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
    for part in ("box1/box.json", "box2/box.json", "gate/gate.json", "relay/relay.json", "keeper/status.json"):
        (folders.status / part).unlink()
    assert _status(files=files)["text"] == sandbox_files.NOT_WRITTEN  # also while no status can be read
    ready(folders)
    await files.sync()
    assert files.problem is None and _status(files=files)["tone"] == "ok"


async def test_it_writes_at_the_start_at_a_change_and_by_itself(folders, monkeypatch):  # noqa: F811
    files = files_of()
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


async def test_a_goal_that_changes_is_written_at_once(folders):  # noqa: F811
    goals_changed()  # nobody writes yet
    files = files_of({})
    files.start()
    try:
        await _until(lambda: (folders.conf / "gate.json").exists())
        files.goals = files_of().goals
        goals_changed()
        await _until(lambda: "g1" in written(folders, "gate.json")["goals"])
    finally:
        await files.close()
    assert sandbox_files._running_files is None


async def test_one_change_is_written_once(folders, monkeypatch):  # noqa: F811
    files = files_of()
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
    files = files_of()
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


# ---- a snapshot when a session starts ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("over", "which", "asked"),
    [
        ({}, {}, 1),
        ({}, {"sandbox": False}, 0),
        ({}, {"state": "paused"}, 0),
        ({}, {"team": False}, 0),
        ({}, {"short_id": 10_000}, 0),
        ({"box_mode": "off"}, {}, 0),
    ],
)
def test_a_session_of_a_goal_asks_for_a_snapshot(folders, over, which, asked):  # noqa: F811
    (folders.conf / "keeper").mkdir()
    session_started(owner(**over), goal(**which), 7)
    session_started(owner(**over), goal(**which), 7)  # the start was tried again
    rows = started(folders)
    assert len(rows) == asked
    for row in rows:
        assert row == {"v": 1, "id": row["id"], "time": row["time"], "op": "session_start", "goal": "g1"}
        assert row["id"] == "start-7-g1"
        assert (folders.conf / "keeper" / f"{row['id']}.json").exists()


def test_a_session_starts_also_when_it_cannot_be_asked_for(folders, monkeypatch):  # noqa: F811
    session_started(owner(), goal(), 1)  # the folder is not there
    session_started(object(), goal(), 1)
    (folders.conf / "keeper").mkdir()

    def fail(*_):
        raise OSError("no")

    monkeypatch.setattr(sandbox_files, "_write", fail)
    session_started(owner(), goal(), 1)
    assert started(folders) == []


@pytest.mark.parametrize(("state", "stays"), [("running", 1), (None, 1), ("done", 0), ("refused", 0), ("failed", 0)])
async def test_an_answered_request_is_deleted_and_no_other_file(folders, state, stays):  # noqa: F811
    (folders.conf / "keeper").mkdir()
    session_started(owner(), goal(), 1)
    [row] = started(folders)
    others = ("r1.json", "start-x-g1.json", "start-1-g1.json.old", "start-1-g10000.json")
    for name in others:
        (folders.conf / "keeper" / name).write_text("{}")
    answers = [{"id": name, "state": state} for name in (row["id"], "r1", "start-x-g1", "start-1-g10000")]
    folders("keeper/status.json", {"v": 2, "answers": answers if state else []})
    await files_of().sync()
    names = {path.name for path in (folders.conf / "keeper").iterdir()}
    assert names == {*others, *([f"{row['id']}.json"] if stays else [])}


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
    await files_of().sync()
    taken = gate.Settings.parse((folders.conf / "gate.json").read_bytes(), time.time())
    assert (taken.on, taken.home_open, taken.blocked) == (True, True, frozenset())
    assert taken.goals == {"g1": True, "g2": False}


async def test_a_file_that_gets_old_closes_the_home_network_and_not_the_gate(folders, monkeypatch):  # noqa: F811
    gate = _program("gate")
    await files_of().sync()
    now = [time.time()]
    g = gate.Gate.__new__(gate.Gate)
    g.conf, g.wall, g.settings, g.opened = folders.conf / "gate.json", lambda: now[0], None, True
    g.host = gate.Host.parse("192.0.2.0/24", "192.0.2.2", "22")
    g.ok, g.checked, g.clock = True, 0.0, lambda: 0.0
    assert g.closed() is None and g.home_closed() is None
    now[0] += 660
    assert g.closed() is None and g.home_closed() == "settings"


MERGING = {**GOALS, "g3": GoalSandbox(True, True, ("o/Site", "o/b"), ("o/Site",))}


async def test_the_relays_list_is_of_version_3_only_while_a_goal_may_merge(folders):  # noqa: F811
    await files_of().sync()
    assert written(folders, "relay.json")["v"] == 2 and "merge" not in written(folders, "relay.json")
    await files_of(MERGING).sync()
    told = written(folders, "relay.json")
    assert (told["v"], told["merge"]) == (3, {"g3": ["o/Site"]})
    assert told["goals"]["g3"] == ["o/Site", "o/b"]


MADE = {**MERGING, "g4": GoalSandbox(True, False, ("o/site", "o/b"), ("o/site",), made=("o/site", "o/old"))}


async def test_the_relays_list_is_of_version_4_only_while_a_goal_has_a_made_repository(folders):  # noqa: F811
    relay = _program("relay")
    await files_of(MERGING).sync()
    assert "made" not in written(folders, "relay.json")
    await files_of(MADE).sync()
    told = written(folders, "relay.json")
    # o/old left the lists, so it is not named: a made name is always one of the goal's repositories.
    assert (told["v"], told["made"], told["goals"]["g4"]) == (4, {"g4": ["o/site"]}, ["o/site", "o/b"])
    taken = relay.parse_list((folders.conf / "relay.json").read_bytes(), time.time())
    assert (taken.state, taken.made) == ("ok", {"g4": frozenset({"o/site"})})
    # A made one the owner no longer lets it merge in is still made: the relay never takes over one of that name.
    await files_of({"g4": GoalSandbox(True, False, ("o/site",), (), made=("o/site",))}).sync()
    told = written(folders, "relay.json")
    assert (told["v"], told["merge"], told["made"]) == (4, {}, {"g4": ["o/site"]})


async def test_a_made_name_listed_again_in_another_spelling_is_still_made(folders):  # noqa: F811
    # Its team may no longer make repositories: what it made stays made.
    await files_of({"g4": GoalSandbox(True, False, ("O/Site", "o/b"), (), make=False, made=("o/site",))}).sync()
    told = written(folders, "relay.json")
    assert (told["v"], told["made"]) == (4, {"g4": ["O/Site"]})  # spelled as its list spells it


def test_the_relays_login_is_read_from_a_status_that_is_not_old(folders):  # noqa: F811
    ready(folders)
    assert sandbox_files.relay_login(read_parts()) is None
    for login, expected in (("nous-bot", "nous-bot"), ("bad login", None), (5, None), ("-x", None), ("a" * 40, None)):
        changed(folders, "relay/relay.json", login=login)
        assert sandbox_files.relay_login(read_parts()) == expected, login
    old = datetime.fromtimestamp(time.time() - 700, UTC).isoformat()
    changed(folders, "relay/relay.json", login="nous-bot", written=old)
    assert sandbox_files.relay_login(read_parts()) is None
    (folders.status / "relay/relay.json").unlink()
    assert sandbox_files.relay_login(read_parts()) is None


async def test_the_relay_takes_its_list_and_the_same_names(folders):  # noqa: F811
    relay = _program("relay")
    await files_of().sync()
    taken = relay.parse_list((folders.conf / "relay.json").read_bytes(), time.time())
    assert (taken.state, taken.goals) == ("ok", {"g1": frozenset({"owner/Name"}), "g2": frozenset()})
    assert relay.LIST_ROWS == sandbox_files.sandbox.MAX_REPOSITORIES
    await files_of(MERGING).sync()
    taken = relay.parse_list((folders.conf / "relay.json").read_bytes(), time.time())
    assert (taken.state, taken.merge) == ("ok", {"g3": frozenset({"o/Site"})})
    for name in ("a/b", "a/b.git", "a/.", "a/..", "a/...", "-a/b", "a/b/c", "a/b\n", "A_-9/x._-", "a/" + "b" * 101):
        assert relay.is_repository(name) == sandbox_files.sandbox.is_repository(name), name


async def test_the_keeper_takes_the_request(folders):  # noqa: F811
    keeper = _program("keeper")
    (folders.conf / "keeper").mkdir()
    session_started(owner(), goal(), 1)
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
    values = {"mode": "on", "goals": 1, "repositories": False, **over}
    return status(read_parts(), files=files, now=now or time.time(), **values)


def changed(folders, path: str, **over) -> None:  # noqa: F811
    """A status file with other values."""
    folders(path, {**json.loads((folders.status / path).read_text()), **over})


@pytest.mark.parametrize(
    ("goals", "words"),
    [(0, "No active goal may use it yet."), (1, "1 active goal may use it."), (2, "2 active goals may use it.")],
)
def test_the_sentence_while_all_is_well(folders, goals, words):  # noqa: F811
    ready(folders)
    text = f"On. {words} All checks pass. {OPEN} 2 commands running."
    assert _status(goals=goals) == {"tone": "ok", "text": text, "since": None}


def test_the_owners_own_reasons_come_before_the_programs(folders):  # noqa: F811
    (folders.status / "relay/relay.json").unlink()
    assert _status()["text"] == sandbox_files.NOT_INSTALLED
    folders("gate/gate.json", {})
    assert _status(mode="off") == {"tone": "off", "text": "Off. No command can run.", "since": None}
    assert _status()["text"].startswith("Closed: box 1 and box 2 and the web gate and the snapshot keeper do not")


@pytest.mark.parametrize(
    ("path", "key", "words"),
    [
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


def test_one_box_that_does_not_report_leaves_the_other_and_two_close_it(folders):  # noqa: F811
    ready(folders)
    old = int(time.time()) - 200
    changed(folders, "box2/box.json", written=old)
    line = _status()
    assert line["tone"] == "warn"
    assert line["text"] == "On. 1 active goal may use it. Box 2 is closed: it does not report. The other one goes on."
    (folders.status / "box2/box.json").unlink()
    assert "Box 2 is closed" in _status()["text"]
    changed(folders, "box1/box.json", written=old)
    assert _status()["text"] == "Closed: box 1 and box 2 do not report."


def test_a_server_with_one_box(folders):  # noqa: F811
    ready(folders)
    (folders.status / "box2/box.json").unlink()
    (folders.status / "box2").rmdir()
    (folders.status / "box10").mkdir()
    (folders.status / "boxes").mkdir()
    assert list(read_parts().boxes) == [1] and _status()["tone"] == "ok"


def test_commands_that_still_run_are_said_while_it_is_off(folders):  # noqa: F811
    ready(folders)
    assert _status(mode="off") == {"tone": "warn", "text": "Off. 2 commands still running.", "since": None}
    changed(folders, "box1/box.json", written=int(time.time()) - 200)
    assert _status(mode="off")["text"] == "Off. No command can run."


@pytest.mark.parametrize("ready_", [False, None, "true", 1])
def test_a_keeper_that_is_not_ready_closes_it(folders, ready_):  # noqa: F811
    ready(folders)
    changed(folders, "keeper/status.json", ready=ready_, problem={"code": "work_replaced", "since": 5})
    line = _status()
    assert line["tone"] == "error"
    assert line["text"] == "Closed: the snapshot keeper is not ready, another disk is in the folder's place."


def test_boxes_that_are_not_open_name_their_checks(folders):  # noqa: F811
    ready(folders)
    for n in (1, 2):
        changed(folders, f"box{n}/box.json", open=False, why=["public", "work"])
    text = _status()["text"]
    assert text.startswith("Closed: ") and "direct way out" in text and "work folder" in text
    for why in (["<b>x</b>"], "public", None, [["public"]], [{}], 5):
        for n in (1, 2):
            changed(folders, f"box{n}/box.json", why=why)
        assert _status()["text"] == "Closed: this version does not know the reason."
    changed(folders, "box1/box.json", open=True, why=[])
    changed(folders, "box2/box.json", why=["shm"])
    line = _status()
    assert line["tone"] == "warn" and "Box 2 is closed: its shared memory is not limited." in line["text"]
    changed(folders, "box1/box.json", open=1)
    assert _status()["tone"] == "error"


def test_a_box_that_starts_again_is_nothing_to_say_unless_none_is_open(folders):  # noqa: F811
    ready(folders)
    changed(folders, "box2/box.json", open=False, why=["not_checked"])
    assert _status()["tone"] == "ok"
    changed(folders, "box1/box.json", open=False, why=["not_checked"])
    assert _status()["text"] == "Closed: its checks have not been made yet."
    changed(folders, "box1/box.json", why=["not_checked", "work"])
    assert "work folder" in _status()["text"]


@pytest.mark.parametrize("count", [0, 1, "3", True, -1, None])
def test_the_commands_are_a_count_over_the_boxes(folders, count):  # noqa: F811
    ready(folders)
    changed(folders, "box1/box.json", commands=0)
    changed(folders, "box2/box.json", commands=count)
    text = _status()["text"]
    assert text.endswith("1 command running." if count == 1 and type(count) is int else "No command is running.")
    changed(folders, "box1/box.json", commands=2)
    assert _status()["text"].endswith(
        "3 commands running." if count == 1 and type(count) is int else "2 commands running."
    )


def test_what_is_said_of_one_goal(folders):  # noqa: F811
    ready(folders)
    at = 1_790_000_000
    rows = {"g1": {"last": at, "problem": None}, "g2": {"last": None, "problem": {"code": "other_goal", "since": at}}}
    changed(folders, "keeper/status.json", goals=rows)
    now, parts = time.time(), read_parts()
    stamp = datetime.fromtimestamp(at, UTC).isoformat()
    assert goal_status(parts, "g1", now) == {"running": True, "last_snapshot": stamp, "no_snapshot": None}
    told = goal_status(parts, "g2", now)
    assert told["running"] is False and told["last_snapshot"] is None and "another goal" in told["no_snapshot"]
    assert goal_status(parts, "g3", now) == {"running": False, "last_snapshot": None, "no_snapshot": None}
    changed(folders, "box1/box.json", commands=0)
    assert goal_status(read_parts(), "g1", now)["running"] is False
    ready(folders)
    changed(folders, "box1/box.json", written=int(now) - 200)
    assert goal_status(read_parts(), "g1", now)["running"] is False
    for odd in (None, [], {"g1": 5}, {"g1": {"last": "<b>", "problem": "x"}}, {"g1": {"problem": {"code": "<b>"}}}):
        changed(folders, "keeper/status.json", goals=odd)
        assert "<b>" not in json.dumps(goal_status(read_parts(), "g1", now))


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
        assert (
            line["tone"] == tone
            and line["text"].startswith("On. 1 active goal may use it.")
            and "<b>" not in line["text"]
        )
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
        assert _status(repositories=True)["text"].endswith(f"The repositories cannot be reached: {_sentence(words)}.")
        assert _status()["tone"] == "ok"
    (folders.status / "relay/relay.json").unlink()
    assert "the relay has not been started" in _status(repositories=True)["text"]


def _sentence(words: str) -> str:
    return "this version does not know the reason" if words.startswith("does not") else words


async def test_offline_goal_is_written_to_gate_only(folders):  # noqa: F811
    offline = GoalSandbox(True, False, ("a/b",), ("a/b",), made=("a/b",), net="off")
    await files_of({**GOALS, "g3": offline}).sync()
    gate, relay = written(folders, "gate.json"), written(folders, "relay.json")
    assert gate["v"] == 3 and gate["goals"]["g1"]["net"] == "open"
    assert gate["goals"]["g3"] == {"home_open": False, "net": "off", "allow": []}
    assert all("g3" not in relay.get(key, {}) for key in ("goals", "merge", "made"))


def test_site_counts_filter_by_goal_and_date(folders):  # noqa: F811
    folders("gate/gate.json", {})
    now = time.time()
    gate = sandbox_files.STATUS / "gate"
    row = {"goal": "g1", "name": "Site.Example.", "verdict": "ok", "t": datetime.now(UTC).isoformat()}
    (gate / "gate.log.1").write_text(json.dumps(row) + "\n")
    (gate / "gate.log").write_text("\n".join(json.dumps({**row, **extra}) for extra in (
        {}, {"goal": "g2"}, {"t": "2020-01-01T00:00:00Z"}, {"verdict": "not_allowed"},
    )))
    counts = {"reached": {"site.example": 2}, "refused": {"site.example": 1}}
    minute = now - now % 60
    assert sandbox_files.sites_used("g1", minute) == counts
    assert sandbox_files.sites_used("g2", minute)["reached"] == {"site.example": 1}
    (gate / "gate.log").unlink()
    assert sandbox_files.sites_used("g1", minute + 59) == counts
    assert sandbox_files.sites_used("g1", minute + 60) == {"reached": {"site.example": 1}, "refused": {}}
