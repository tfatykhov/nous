"""The keeper of the work sandbox (box/keeper.py): snapshots of the work folder, and restore.

Plain Linux processes on real folders; no database. They skip on other systems. Some need more than a folder:

* ``BOX_KEEPER_BIG=1`` runs the 200,000 file test;
* ``BOX_KEEPER_SMALL_FS=<folder>`` names an empty ext4 file system of 32 to 128 MB, for the full disk tests.
"""

import importlib.util
import json
import mmap
import os
import random
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

LINUX = sys.platform.startswith("linux")
if LINUX:
    import resource

pytestmark = pytest.mark.skipif(not LINUX, reason="the keeper runs on Linux only")
not_root = pytest.mark.skipif(LINUX and os.geteuid() == 0, reason="rights of the owner do not apply to root")

SOURCE = Path(__file__).resolve().parent.parent / "box" / "keeper.py"
MB = 1024 * 1024
DAY = 86400


@pytest.fixture(scope="module")
def keeper_module():
    spec = importlib.util.spec_from_file_location("box_keeper_under_test", SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def real_calls():
    """Asks for the real calls that make files durable and the real check of the store."""


@pytest.fixture(autouse=True)
def quick(request, monkeypatch, keeper_module):
    if "real_calls" not in request.fixturenames:
        for name in ("sync_disk", "sync_folder"):
            monkeypatch.setattr(keeper_module, name, lambda where: None)
        monkeypatch.setattr(os, "fsync", lambda fd: None)
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: True)
    monkeypatch.setattr(keeper_module, "RESERVE", MB)


@pytest.fixture(autouse=True)
def left_as_it_was(tmp_path):
    """The process keeps its mask and limit, and pytest can remove read-only folders."""
    mask, limit = os.umask(0o022), resource.getrlimit(resource.RLIMIT_NOFILE)
    yield
    os.umask(mask)
    resource.setrlimit(resource.RLIMIT_NOFILE, limit)
    open_up(tmp_path)


class Rig:
    """A keeper on folders of its own, with a clock that can be moved."""

    def __init__(self, module, root: Path, **folders) -> None:
        self.module, self.root = module, root
        names = {name: root / name for name in ("work", "store", "status", "requests", "box_status")} | folders
        for path in names.values():
            path.mkdir(parents=True, exist_ok=True)
        self.config = module.Config(**{name: str(path) for name, path in names.items()})
        self.work, self.store = names["work"], names["store"]
        # Files made by a test are older than the start of the snapshots that follow.
        self.offset = 10.0
        self.number = 0
        self.new()

    def new(self):
        """A keeper that has just been started (again)."""
        self.keeper = self.module.Keeper(self.config)
        self.keeper.now_ns = lambda: time.time_ns() + int(self.offset * 10**9)
        self.keeper.start()

    def request(self, op, *, name=None, **more):
        self.number += 1
        name = name or f"r{self.number}-{op.replace('_', '-')}"
        self.put(name, json.dumps({"v": 1, "id": name, "time": self.keeper.now(), "op": op, "goal": "g1", **more}))
        return name

    def put(self, name, data):
        path = self.root / "requests" / f".{name}.part"
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        path.rename(self.root / "requests" / f"{name}.json")

    def ask(self, op, **more):
        return self.until_answered(self.request(op, **more))

    def until_answered(self, name):
        for _ in range(20):
            self.keeper.step()
            found = self.answer(name)
            if found and found["state"] != "running":
                return found
        raise AssertionError(f"no answer: {found}")

    def answer(self, name):
        return next((a for a in self.status()["answers"] if a["id"] == name), None)

    def status(self):
        return json.loads((self.root / "status" / "status.json").read_text())

    def marker(self):
        return json.loads((self.root / "status" / "goal.json").read_text())

    def activity(self, **more):
        value = {"v": 1, "time": self.keeper.now(), "running": 0, "last": None, "goal": None, **more}
        (self.root / "box_status" / "activity.json").write_text(json.dumps(value))

    def pick(self, goal="g1"):
        assert self.ask("change", goal=goal)["state"] == "done"

    def snapshot(self):
        """A snapshot as a session start makes it; returns its folder."""
        found = self.ask("session_start")
        assert found["state"] == "done", found
        return self.folder(found["snapshot"])

    def timer(self, after=1900):
        """A snapshot as the timer makes it, or None."""
        self.offset += after
        self.activity(last=self.keeper.now())
        before = self.ids()
        self.keeper.step()
        fresh = [name for name in self.ids() if name not in before]
        return self.folder(fresh[0]) if fresh else None

    def folder(self, snapshot):
        return self.store / "goals" / "g1" / snapshot

    def ids(self):
        return [m["id"] for m in self.keeper.snapshots]

    def manifest(self, folder):
        return json.loads((folder / "manifest.json").read_text())


@pytest.fixture
def rig(keeper_module, tmp_path):
    made = Rig(keeper_module, tmp_path)
    made.pick()
    return made


def fill(folder: Path) -> None:
    """A small tree with one of each kind that a snapshot keeps."""
    (folder / "src" / "deep").mkdir(parents=True)
    (folder / "src" / "a.txt").write_text("alpha")
    (folder / "src" / "deep" / "run.sh").write_text("#!/bin/sh\n")
    (folder / "src" / "deep" / "run.sh").chmod(0o755)
    (folder / "src" / "read-only").mkdir()
    (folder / "src" / "read-only" / "b.txt").write_text("beta")
    (folder / "src" / "read-only" / "b.txt").chmod(0o444)
    (folder / "src" / "read-only").chmod(0o555)
    (folder / "empty").mkdir()
    (folder / "empty.txt").write_bytes(b"")
    os.symlink("src/a.txt", folder / "to-a")
    os.symlink("/nowhere/at/all", folder / "dangling")
    os.link(folder / "src" / "a.txt", folder / "a-again.txt")


def picture(folder: Path) -> dict:
    """Every path of a tree with its kind, mode and content."""
    found = {}
    for path in sorted(folder.rglob("*")):
        st = path.lstat()
        what = None
        if stat.S_ISLNK(st.st_mode):
            what = os.readlink(path)
        elif stat.S_ISREG(st.st_mode):
            what = path.read_bytes()
        found[str(path.relative_to(folder))] = (st.st_mode, what)
    return found


def used(folder: Path) -> int:
    """The bytes on disk of a folder, each inode once."""
    return sum({p.lstat().st_ino: p.lstat().st_blocks * 512 for p in folder.rglob("*")}.values())


def open_up(folder: Path) -> None:
    for path, _, _ in os.walk(folder):
        os.chmod(path, 0o755)


def clean(rig) -> bool:
    """Nothing half done is in the store, once the keeper had the time to delete it."""
    rig.activity()  # No command ran: no snapshot is due.
    for _ in range(5):
        rig.keeper.step()
    return not list((rig.store / "trash").iterdir()) and not list(rig.store.glob("goals/*/new"))


# ---- snapshots --------------------------------------------------------------------------------------------------


def test_a_snapshot_holds_the_tree_with_its_modes_links_and_times(rig):
    fill(rig.work)
    folder = rig.snapshot()
    assert picture(folder / "tree") == picture(rig.work)
    for name in ("src/a.txt", "src/read-only", "src/deep/run.sh"):
        assert (folder / "tree" / name).lstat().st_mtime_ns == (rig.work / name).lstat().st_mtime_ns
    assert (folder / "tree" / "a-again.txt").samefile(folder / "tree" / "src" / "a.txt")
    manifest = rig.manifest(folder)
    assert (manifest["files"], manifest["skipped"]) == (5, {})


def test_a_timer_snapshot_is_taken_every_30_minutes_and_only_when_commands_ran(rig):
    (rig.work / "a").write_text("a")
    rig.snapshot()

    def after(seconds, **activity):
        rig.offset += seconds
        rig.activity(**{k: rig.keeper.now() + v if k == "last" else v for k, v in activity.items()})
        rig.keeper.step()
        return len(rig.ids())

    assert after(3600) == 1, "no command ran"
    assert after(0, last=-3000) == 2, "a command ran after the last one"
    assert after(0, last=0) == 2, "not yet 30 minutes"
    assert after(1700, last=0) == 2
    assert after(150, last=0) == 3
    assert after(1900, last=-10_000) == 3, "the last command is older than the last snapshot"
    assert after(0, last=-10_000, running=1) == 4, "a command runs now"
    assert [m["reason"] for m in rig.keeper.snapshots] == ["session", "timer", "timer", "timer"]


@pytest.mark.parametrize("word", ["missing", "old", "bad"])
def test_without_word_from_the_server_a_snapshot_is_due_each_time(rig, word):
    (rig.work / "a").write_text("a")
    rig.activity()
    path = rig.root / "box_status" / "activity.json"
    if word == "missing":
        path.unlink()
    elif word == "bad":
        path.write_text('{"v":1,"time":NaN}')
    for number in range(1, 4):
        rig.offset += 1900
        rig.keeper.step()
        assert len(rig.ids()) == number and rig.status()["activity"] == word


def test_a_clock_that_was_ahead_does_not_hold_snapshots_up_or_change_their_order(rig):
    path = rig.work / "a"
    path.write_text("one")
    rig.offset = 30 * DAY
    first = rig.snapshot()
    rig.offset = 60.0
    path.write_text("two")
    rig.activity(last=rig.keeper.now())
    rig.keeper.step()
    assert len(rig.ids()) == 2, "due at once, though the last one lies ahead"
    second = rig.folder(rig.ids()[-1])
    assert (second / "tree" / "a").read_text() == "two" and second.name > first.name
    assert [s["id"] for s in rig.status()["snapshots"]] == [second.name, first.name]
    rig.new()
    assert rig.ids() == [first.name, second.name]
    for _ in range(3):
        rig.timer(40 * DAY)
    assert second.name not in rig.ids() and rig.ids()[0] == first.name, "kept as a session's, dropped by age"


def test_a_clock_that_jumps_ahead_drops_at_most_two_by_age(rig):
    (rig.work / "a").write_text("a")
    for _ in range(8):
        rig.timer()
    rig.timer(20 * DAY)
    assert len(rig.ids()) == 9 - 2


def test_an_unchanged_file_is_a_hard_link_to_the_previous_snapshot(rig):
    (rig.work / "a").write_text("same")
    (rig.work / "b").write_text("before")
    one = rig.snapshot()
    rig.offset += 60
    (rig.work / "b").write_text("after!")
    two = rig.snapshot()
    assert (two / "tree" / "a").samefile(one / "tree" / "a")
    assert (one / "tree" / "b").read_text() == "before" and (two / "tree" / "b").read_text() == "after!"
    assert rig.manifest(two)["copied"] == 1


def test_a_file_younger_than_two_seconds_before_the_start_is_copied_again_once(rig):
    (rig.work / "a").write_text("x")
    taken = []
    for rig.offset in (1.0, 60.0, 120.0):  # the first starts 1 second after the file's ctime
        taken.append(rig.snapshot() / "tree" / "a")
    assert not taken[1].samefile(taken[0]) and taken[2].samefile(taken[1])


def test_a_write_right_after_the_copy_with_the_same_ctime_is_in_the_next_snapshot(rig, keeper_module, monkeypatch):
    path = rig.work / "a"
    path.write_bytes(b"first")
    real = keeper_module.Copy._copy

    def copy_then_write(self, *args):
        real(self, *args)
        path.write_bytes(b"later")
        # As if the clock of the file system had not moved between the copy and the write.
        self.index.db.execute("UPDATE f SET ctime = ?", (path.stat().st_ctime_ns,))

    rig.offset = 1.0  # the snapshot starts one second after the file's ctime
    monkeypatch.setattr(keeper_module.Copy, "_copy", copy_then_write)
    one = rig.snapshot()
    monkeypatch.setattr(keeper_module.Copy, "_copy", real)
    rig.offset = 60.0
    two = rig.snapshot()
    assert (one / "tree" / "a").read_bytes() == b"first" and (two / "tree" / "a").read_bytes() == b"later"


def test_a_changed_file_with_the_old_size_and_times_is_copied(rig):
    path = rig.work / "a"
    path.write_text("one")
    rig.snapshot()
    st = path.stat()
    time.sleep(0.05)
    path.write_text("two")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    rig.offset += 60
    assert (rig.snapshot() / "tree" / "a").read_text() == "two"


def test_a_file_changed_through_a_mapping_is_copied(rig, keeper_module, monkeypatch):
    path = rig.work / "a"
    path.write_bytes(b"0" * 8192)
    with open(path, "r+b") as handle, mmap.mmap(handle.fileno(), 0) as view:

        def work_only(fd):
            if os.readlink(f"/proc/self/fd/{fd}") == str(rig.work):
                view.flush()  # what writing out the file system does to this file

        monkeypatch.setattr(keeper_module, "sync_disk", work_only)
        view[0:5] = b"first"
        rig.snapshot()
        time.sleep(0.05)
        view[0:5] = b"later"
        rig.offset += 60
        assert (rig.snapshot() / "tree" / "a").read_bytes()[:5] == b"later"


def test_each_inode_is_copied_once(rig):
    (rig.work / "big").write_bytes(os.urandom(4 * MB))
    (rig.work / "many").mkdir()
    for number in range(500):
        os.link(rig.work / "big", rig.work / "many" / str(number))
    folder = rig.snapshot()
    assert used(folder / "tree") < 5 * MB and (folder / "tree" / "big").stat().st_nlink == 501
    manifest = rig.manifest(folder)
    assert (manifest["files"], manifest["copied"]) == (501, 1)
    rig.offset += 60
    second = rig.snapshot()
    assert (second / "tree" / "many" / "7").samefile(folder / "tree" / "big")
    assert rig.manifest(second)["copied"] == 0


def test_more_links_than_the_file_system_allows_become_a_second_copy(rig, monkeypatch):
    real = os.link

    def few(source, target, **more):
        if os.stat(source, dir_fd=more.get("src_dir_fd")).st_nlink >= 3:
            raise OSError(31, "too many links")
        return real(source, target, **more)

    (rig.work / "a").write_text("a")
    for number in range(5):
        os.link(rig.work / "a", rig.work / f"a{number}")
    monkeypatch.setattr(os, "link", few)
    folder = rig.snapshot()
    assert picture(folder / "tree") == picture(rig.work) and rig.manifest(folder)["copied"] == 2


def test_holes_are_kept_in_a_snapshot_and_a_restore(rig):
    with open(rig.work / "sparse", "wb") as handle:
        handle.truncate(1900 * MB)
        handle.seek(700 * MB)
        handle.write(b"middle")
    folder = rig.snapshot()
    answer = rig.ask("restore", snapshot=folder.name, folder=".")
    for copy in (folder / "tree" / "sparse", rig.work / answer["folder"] / "sparse"):
        assert copy.stat().st_size == 1900 * MB and copy.stat().st_blocks * 512 < MB
        with open(copy, "rb") as handle:
            handle.seek(700 * MB)
            assert handle.read(7) == b"middle\0"


@not_root
def test_folders_and_files_without_rights_are_opened_up_and_counted(rig):
    (rig.work / "closed" / "in").mkdir(parents=True)
    (rig.work / "closed" / "in" / "a").write_text("inside")
    (rig.work / "unread").write_text("content")
    (rig.work / "unread").chmod(0)
    (rig.work / "closed" / "in").chmod(0o111)
    (rig.work / "closed").chmod(0)
    rig.work.chmod(0)
    folder = rig.snapshot()
    assert (folder / "tree" / "closed" / "in" / "a").read_text() == "inside"
    assert (folder / "tree" / "unread").read_text() == "content"
    shown = rig.status()["snapshots"][0]
    assert (shown["opened"], shown["skipped"]) == (3, {})


@not_root
def test_what_is_in_the_store_stays_readable_though_modes_change_meanwhile(rig, keeper_module, monkeypatch):
    (rig.work / "d").mkdir()
    (rig.work / "d" / "f").write_text("f")
    real_folder, real_copy = keeper_module.open_folder, keeper_module.Copy._open_file

    def closed_folder(name, parent):
        fd = real_folder(name, parent)
        if name == "d" and (rig.work / "d").stat().st_ino == os.fstat(fd).st_ino:
            os.fchmod(fd, 0o500)
        return fd

    def closed_file(self, frame, name):
        fd = real_copy(self, frame, name)
        os.fchmod(fd, 0)
        os.fchmod(frame.source, 0)
        return fd

    monkeypatch.setattr(keeper_module, "open_folder", closed_folder)
    monkeypatch.setattr(keeper_module.Copy, "_open_file", closed_file)
    monkeypatch.setattr(keeper_module.Copy, "_leave", leave_closed(keeper_module.Copy._leave))
    folder = rig.snapshot()
    assert (folder / "tree" / "d" / "f").read_text() == "f"
    assert (folder / "tree" / "d").stat().st_mode & 0o500 == 0o500


def leave_closed(real):
    def leave(self, frame):
        frame.st = os.fstat(frame.source)
        real(self, frame)

    return leave


@not_root
def test_opening_up_does_not_follow_a_link(keeper_module, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o000)
    os.symlink(outside, tmp_path / "link")
    assert keeper_module.give_owner(str(tmp_path / "link"), None, 0o700) is False
    assert stat.S_IMODE(outside.stat().st_mode) == 0


def test_pipes_sockets_and_devices_are_skipped_and_counted(rig, keeper_module, monkeypatch):
    os.mkfifo(rig.work / "pipe")
    os.mkfifo(rig.work / "pipe2")
    (rig.work / "a").write_text("a")
    monkeypatch.chdir(rig.work)
    with socket.socket(socket.AF_UNIX) as made:
        made.bind("sock")
        folder = rig.snapshot()
    assert [p.name for p in (folder / "tree").iterdir()] == ["a"]
    assert rig.status()["snapshots"][0]["skipped"] == {"pipe": 2, "socket": 1}
    assert keeper_module.kind_of(stat.S_IFCHR) == keeper_module.kind_of(stat.S_IFBLK) == "device"


def test_the_cache_of_the_home_folder_is_left_out(rig):
    for name in (".home/.cache/pip", ".home/.config", "t1/.cache"):
        (rig.work / name).mkdir(parents=True)
    folder = rig.snapshot()
    assert sorted(str(p.relative_to(folder / "tree")) for p in (folder / "tree").rglob("*")) == [
        ".home",
        ".home/.config",
        "t1",
        "t1/.cache",
    ]


CHURN = """
import os, random, sys
work, outside = sys.argv[1], sys.argv[2]
os.chdir(work)
r = random.Random(7)
n = 0
while True:
    n += 1
    for step in (
        lambda: os.rename("d", "d2"), lambda: os.symlink(outside, "d"), lambda: os.unlink("d"),
        lambda: os.rename("d2", "d"),
        lambda: os.rename("d/f", "d/g"), lambda: os.symlink(outside + "/other.txt", "d/f"),
        lambda: os.unlink("d/f"), lambda: os.rename("d/g", "d/f"),
        lambda: os.rename("x/y", "z/y"), lambda: os.rename("z/y", "x/y"),
        lambda: os.mkfifo("d/p"), lambda: os.unlink("d/p"),
        lambda: open("new%d" % (n % 50), "w").write("n" * r.randrange(9000)),
        lambda: os.unlink("new%d" % r.randrange(50)),
        lambda: os.truncate("long", r.randrange(3000000)),
        lambda: os.chmod("m%d" % (n % 9), 0), lambda: os.chmod("m%d" % (n % 9), 0o755),
    ):
        try:
            step()
        except OSError:
            pass
"""


def test_a_tree_that_changes_under_the_walk_never_leads_out_of_it(rig, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    (outside / "other.txt").write_text("from outside")
    for name in ("d", "x/y/deep", "z", *(f"m{n}/in" for n in range(9))):
        (rig.work / name).mkdir(parents=True)
    (rig.work / "d" / "f").write_text("inside")
    (rig.work / "long").write_bytes(b"l" * 3_000_000)
    for number in range(300):
        (rig.work / "x" / "y" / f"n{number}").write_text(str(number))
    other = subprocess.Popen([sys.executable, "-c", CHURN, str(rig.work), str(outside)])
    try:
        for _ in range(25):
            rig.offset += 10
            rig.snapshot()
        assert rig.ask("restore", snapshot=rig.ids()[-1], folder=".")["state"] == "done"
    finally:
        other.kill()
        other.wait()
    for path in rig.store.rglob("*"):
        st = path.lstat()
        assert st.st_mode & 0o400, "readable by its owner"
        if stat.S_ISREG(st.st_mode) and path.name != "index.db":
            assert b"from outside" not in path.read_bytes()
    assert sorted(p.name for p in outside.iterdir()) == ["other.txt"] and clean(rig)


@pytest.mark.parametrize("name", ["f", "d"])
def test_an_entry_that_became_a_link_is_not_followed(rig, tmp_path, monkeypatch, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.txt").write_text("from outside")
    (rig.work / "d").mkdir()
    (rig.work / "f").write_text("inside")
    real_open = os.open

    def swap_first(path, flags, *args, **more):
        parent = more.get("dir_fd")
        if path == name and parent is not None and os.readlink(f"/proc/self/fd/{parent}") == str(rig.work):
            entry = rig.work / name
            if not flags & os.O_PATH and not entry.is_symlink():
                entry.rename(rig.work / "moved")
                os.symlink(outside / "other.txt" if name == "f" else outside, entry)
        return real_open(path, flags, *args, **more)

    monkeypatch.setattr(os, "open", swap_first)
    folder = rig.snapshot()
    monkeypatch.setattr(os, "open", real_open)
    assert (rig.work / name).is_symlink() and not (folder / "tree" / name).exists()
    assert rig.manifest(folder)["skipped"] == {"gone": 1}


def test_a_name_that_is_listed_twice_is_copied_once(rig, monkeypatch):
    fill(rig.work)
    real = os.scandir

    class Twice:
        def __init__(self, where):
            with real(where) as listing:
                self.entries = list(listing)

        def __enter__(self):
            return iter(self.entries * 2)

        def __exit__(self, *error):
            pass

    monkeypatch.setattr(os, "scandir", Twice)
    monkeypatch.setattr(rig.keeper, "_next_request", lambda: None)
    rig.offset += 1900
    rig.keeper.step()
    monkeypatch.setattr(os, "scandir", real)
    assert picture(rig.folder(rig.ids()[-1]) / "tree") == picture(rig.work)


def test_what_lies_deeper_or_is_more_than_the_walk_may_hold_is_counted(rig, keeper_module, monkeypatch):
    (rig.work / "/".join("d" * 40)).mkdir(parents=True)
    for number in range(30):
        (rig.work / "many" / str(number)).mkdir(parents=True)
    monkeypatch.setattr(keeper_module, "depth_limit", lambda: 20)
    monkeypatch.setattr(keeper_module, "MAX_PENDING", 25)
    rig.snapshot()
    skipped = rig.status()["snapshots"][0]["skipped"]
    assert skipped["too_deep"] == 1 and 5 <= skipped["too_many"] <= 6


def test_a_very_deep_tree_is_copied_and_removed_with_few_open_files(rig):
    fd = os.open(rig.work, os.O_RDONLY)
    for _ in range(900):
        os.mkdir("d", dir_fd=fd)
        deeper = os.open("d", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = deeper
    os.close(fd)
    folder = rig.snapshot()
    assert rig.manifest(folder)["inodes"] == 901
    (folder / "manifest.json").unlink()
    folder.rename(folder.parent / "new")
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    resource.setrlimit(resource.RLIMIT_NOFILE, (100, hard))
    rig.module.raise_open_files = lambda: None
    rig.new()
    assert clean(rig) and rig.status()["problem"] is None


def test_the_names_of_a_large_folder_are_not_held_at_once(keeper_module, tmp_path, monkeypatch):
    monkeypatch.setattr(keeper_module, "BATCH", 50)
    (tmp_path / "t" / "big").mkdir(parents=True)
    for number in range(400):
        (tmp_path / "t" / "big" / f"d{number}").mkdir()
        (tmp_path / "t" / "big" / f"f{number}").write_text("f")
    sizes = []
    real = keeper_module.islice
    monkeypatch.setattr(keeper_module, "islice", lambda entries, n: sizes.append(n) or real(entries, n))
    fd = os.open(tmp_path / "t", os.O_RDONLY)
    ticks = []
    assert keeper_module.empty_folder(fd, lambda: ticks.append(1) or len(ticks) > 100) is True
    assert 600 < sum(1 for _ in (tmp_path / "t").rglob("*")) < 800, "stopped inside the folder"
    assert keeper_module.empty_folder(fd, lambda: False) is True
    os.close(fd)
    assert list((tmp_path / "t").iterdir()) == [] and set(sizes) == {50} and len(sizes) > 16


def test_a_damaged_index_means_a_full_copy(rig):
    (rig.work / "a").write_text("a")
    one = rig.snapshot()
    (one / "index.db").write_bytes(b"not a database" * 1000)
    rig.offset += 60
    two = rig.snapshot()
    assert (two / "tree" / "a").read_text() == "a" and not (two / "tree" / "a").samefile(one / "tree" / "a")


def test_entries_of_another_owner_at_the_top_are_left_out(rig, keeper_module, monkeypatch):
    (rig.work / "lost+found").mkdir()
    (rig.work / "a").write_text("a")
    inode = (rig.work / "lost+found").stat().st_ino
    monkeypatch.setattr(keeper_module, "own_entry", lambda st: st.st_ino != inode)
    folder = rig.snapshot()
    assert [p.name for p in (folder / "tree").iterdir()] == ["a"]
    assert rig.manifest(folder)["skipped"] == {"not_ours": 1}


def test_a_snapshot_is_durable_before_it_has_its_name_and_its_name_before_the_state(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    calls = []
    monkeypatch.setattr(
        keeper_module, "sync_disk", lambda fd: calls.append(("disk", Path(os.readlink(f"/proc/self/fd/{fd}")).name))
    )
    monkeypatch.setattr(keeper_module, "sync_folder", lambda path: calls.append(("folder", Path(path).name)))
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(("file", Path(os.readlink(f"/proc/self/fd/{fd}")).name)))
    real = os.rename

    def rename(source, target, **more):
        calls.append(("rename", Path(target).name))
        real(source, target, **more)

    monkeypatch.setattr(os, "rename", rename)
    name = rig.snapshot().name
    calls = [c for c in calls if "status" not in c[1]]
    start, named = calls.index(("disk", "work")), calls.index(("rename", name))
    assert calls[start + 1 : named] == [
        ("file", ".manifest.json.tmp"),
        ("rename", "manifest.json"),
        ("folder", "new"),
        ("disk", "new"),
    ]
    assert calls[named + 1 : named + 5] == [
        ("folder", "g1"),
        ("file", ".state.json.tmp"),
        ("rename", "state.json"),
        ("folder", "store"),
    ]


def test_the_calls_that_make_files_durable_work(keeper_module, tmp_path, real_calls):
    fd = os.open(tmp_path, os.O_RDONLY)
    keeper_module.sync_disk(fd)
    os.close(fd)
    keeper_module.sync_folder(str(tmp_path))
    with pytest.raises(OSError):
        keeper_module.sync_disk(fd)


# ---- room and retention -----------------------------------------------------------------------------------------


class Small:
    """A disk of a few MB for the store, as the keeper sees it."""

    def __init__(self, rig, monkeypatch, size):
        self.rig, self.size, real = rig, size, os.statvfs

        def seen(path):
            if str(path) != str(rig.store):
                return real(path)
            free = max(0, self.size - used(rig.store)) // 4096
            found = list(real(path))
            found[0:5] = 4096, 4096, self.size // 4096, free, free
            return os.statvfs_result(found)

        monkeypatch.setattr(os, "statvfs", seen)


def test_the_oldest_go_first_when_the_store_is_full(rig, monkeypatch):
    Small(rig, monkeypatch, 22 * MB)
    made = []
    for _ in range(6):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.timer().name)
        assert used(rig.store) <= 22 * MB
    assert rig.ids() == made[-4:] and rig.status()["problem"] is None


def test_the_newest_two_of_a_session_are_never_dropped(rig, monkeypatch):
    Small(rig, monkeypatch, 22 * MB)
    made = []
    for number in range(8):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.snapshot().name if number in (0, 1, 2) else rig.timer().name)
    assert rig.ids() == [made[1], made[2], *made[-2:]]
    assert [s["kept"] for s in rig.status()["snapshots"]] == [True, False, True, True]


def test_nothing_is_dropped_when_that_cannot_help(rig, monkeypatch):
    Small(rig, monkeypatch, 24 * MB)
    (rig.work / "big").write_bytes(os.urandom(12 * MB))
    for _ in range(5):
        rig.timer()
    before = rig.ids()
    (rig.work / "big").write_bytes(os.urandom(12 * MB))
    assert rig.timer() is None and rig.ids() == before and clean(rig)
    problem = rig.status()["problem"]
    assert problem["code"] == "store_full"
    answer = rig.ask("session_start")
    assert (answer["state"], answer["code"]) == ("refused", "store_full")
    assert rig.status()["problem"] == problem, "since when, while it is the same problem"
    (rig.work / "big").unlink()
    assert rig.timer() and rig.status()["problem"] is None


def test_nothing_is_dropped_for_room_that_the_new_snapshot_itself_takes(rig, monkeypatch):
    Small(rig, monkeypatch, 24 * MB)
    (rig.work / "a").write_text("a")
    for _ in range(4):
        rig.timer()
    before = rig.ids()
    for number in range(30):
        (rig.work / f"new{number}").write_bytes(os.urandom(MB))
    assert rig.timer() is None and rig.ids() == before


def test_dropping_stops_when_it_frees_nothing(rig, monkeypatch):
    (rig.work / "a").write_text("a")
    for _ in range(5):
        rig.timer()
    before, real = len(rig.ids()), os.statvfs

    def full(path):
        found = list(real(path))
        found[0:5] = 4096, 4096, 10**6, 0, 0
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "statvfs", full)
    (rig.work / "a").write_text("b")
    assert rig.timer() is None and len(rig.ids()) == before - 1


def test_few_free_inodes_count_as_full(rig, monkeypatch):
    (rig.work / "a").write_text("a")
    real = os.statvfs

    def few(path):
        found = list(real(path))
        found[5], found[6], found[7] = 1100, 40, 40
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "statvfs", few)
    assert rig.ask("session_start")["code"] == "store_full"


def test_a_file_that_grows_during_the_copy_is_held_to_the_room(rig, monkeypatch, keeper_module):
    Small(rig, monkeypatch, 8 * MB)
    with open(rig.work / "a", "wb") as handle:
        handle.truncate(64 * MB)
    real = keeper_module.Copy._content

    def grow(self, source, target, size):
        (rig.work / "a").write_bytes(os.urandom(64 * MB))
        real(self, source, target, size)

    monkeypatch.setattr(keeper_module.Copy, "_content", grow)
    assert rig.ask("session_start")["code"] == "store_full"
    assert rig.ids() == [] and clean(rig) and used(rig.store) < MB


def test_kept_are_48_hours_then_one_a_day_for_14_days(rig):
    (rig.work / "a").write_text("a")
    start = (rig.keeper.now() // DAY + 1) * DAY
    moments = []
    for number in range(20 * 6):  # about every four hours for twenty days
        rig.offset = start + number * (4 * 3600 + 420) - time.time()
        rig.timer(0)
        moments.append(rig.keeper.snapshots[-1]["time"])
    now = rig.keeper.now()
    last_of_day = {m // DAY: m for m in moments if now - m > 48 * 3600}
    wanted = [m for m in moments if now - m <= 48 * 3600]
    wanted += [m for m in last_of_day.values() if now - m <= 14 * DAY]
    assert [m["time"] for m in rig.keeper.snapshots] == sorted(wanted)
    assert 11 + 10 <= len(wanted) <= 12 + 13


def test_the_newest_stays_however_old_it_is(rig):
    (rig.work / "a").write_text("a")
    first = rig.timer()
    rig.offset += 100 * DAY
    rig.keeper._prune()
    assert rig.ids() == [first.name]


def test_a_store_that_is_not_a_file_system_of_its_own_stops_everything_and_is_said(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    rig.snapshot()
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: False)
    rig.request("session_start")
    rig.offset += 1900
    rig.keeper.step()
    assert (rig.marker()["state"], rig.marker()["goal"]) == ("error", None)
    assert rig.status()["problem"]["code"] == "store_shared" and rig.status()["doing"] == "error"
    assert len(list((rig.store / "goals" / "g1").iterdir())) == 1
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: True)
    rig.new()
    assert rig.marker()["goal"] == "g1" and len(rig.ids()) == 1


# ---- restore ----------------------------------------------------------------------------------------------------


def test_restore_puts_one_folder_beside_the_live_one(rig):
    fill(rig.work)
    folder = rig.snapshot()
    want = picture(folder / "tree" / "src")
    (rig.work / "src" / "a.txt").write_text("changed")
    live = picture(rig.work)
    answer = rig.ask("restore", snapshot=folder.name, folder="src")
    assert answer["state"] == "done" and answer["folder"].startswith("restored-") and answer["folder"].endswith("/src")
    assert picture(rig.work / answer["folder"]) == want == picture(folder / "tree" / "src")
    assert {k: v for k, v in picture(rig.work).items() if not k.startswith("restored-")} == live


def test_restore_of_a_deeper_folder_and_of_everything(rig):
    fill(rig.work)
    folder = rig.snapshot()
    deep = rig.ask("restore", snapshot=folder.name, folder="src/deep")
    assert (rig.work / deep["folder"] / "run.sh").read_text() == "#!/bin/sh\n"
    rig.offset += 5
    copy = rig.work / rig.ask("restore", snapshot=folder.name, folder=".")["folder"]
    assert picture(copy) == picture(folder / "tree")
    assert (copy / "a-again.txt").samefile(copy / "src" / "a.txt")
    assert not (copy / "a-again.txt").samefile(folder / "tree" / "a-again.txt")


def test_a_restored_folder_has_its_mode_and_times_as_what_is_in_it(rig):
    (rig.work / "src" / "in").mkdir(parents=True)
    for name, mode in (("src/in", 0o711), ("src", 0o750)):
        os.utime(rig.work / name, ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_789))
        (rig.work / name).chmod(mode)
    answer = rig.ask("restore", snapshot=rig.snapshot().name, folder="src")
    for name, mode in (("", 0o750), ("in", 0o711)):
        st = (rig.work / answer["folder"] / name).stat()
        assert (stat.S_IMODE(st.st_mode), st.st_mtime_ns) == (mode, 1_600_000_000_123_456_789)


def test_a_restore_that_is_killed_names_its_folder(rig, keeper_module):
    fill(rig.work)
    folder = rig.snapshot()
    name = rig.request("restore", snapshot=folder.name, folder="src")
    child = os.fork()
    if child == 0:
        keeper_module.Copy.run = lambda self: os._exit(9)
        try:
            rig.keeper.step()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    rig.new()
    answer = rig.answer(name)
    assert (answer["state"], answer["code"], answer["snapshot"]) == ("failed", "interrupted", folder.name)
    assert (rig.work / answer["folder"]).is_dir() and answer["folder"].endswith("/src")


def test_restore_makes_its_folder_new_each_time(rig):
    (rig.work / "src").mkdir()
    folder = rig.snapshot()
    moment = rig.keeper.now_ns()
    rig.keeper.now_ns = lambda: moment
    name = "restored-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(moment // 10**9))
    (rig.work / name).mkdir()
    (rig.work / "elsewhere").mkdir()
    os.symlink("elsewhere", rig.work / (name + "-2"))
    answer = rig.ask("restore", snapshot=folder.name, folder="src")
    assert answer["folder"] == name + "-3/src"
    assert list((rig.work / name).iterdir()) == [] == list((rig.work / "elsewhere").iterdir())


@pytest.mark.parametrize(
    "folder",
    ["..", "../x", "/etc", "src/../..", "src//deep", "", "src/", "./src"]
    + ["a\0b", "x" * 300, "/".join("a" * 70), "\ud800"],
    ids=lambda folder: ascii(folder)[:20],
)
def test_restore_refuses_a_folder_outside(rig, folder):
    fill(rig.work)
    answer = rig.ask("restore", snapshot=rig.snapshot().name, folder=folder)
    assert (answer["state"], answer["code"]) == ("refused", "bad_folder")
    assert not list(rig.work.glob("restored-*"))


def test_restore_refuses_what_is_not_a_folder_of_that_snapshot(rig, tmp_path):
    fill(rig.work)
    os.symlink(tmp_path, rig.work / "way")
    taken = rig.snapshot().name
    cases = [({"folder": f}, "not_found") for f in ("way", "way/store", "to-a", "src/a.txt", "missing")]
    cases.append(({"snapshot": "00000009-20200101T000000Z"}, "no_snapshot"))
    cases.append(({"goal": "g9"}, "wrong_goal"))
    for more, code in cases:
        answer = rig.ask("restore", **{"snapshot": taken, "folder": "src", **more})
        assert (answer["state"], answer["code"]) == ("refused", code), more
    assert not list(rig.work.glob("restored-*"))


def test_a_restore_that_could_not_copy_all_is_failed_and_names_its_folder(rig, keeper_module, monkeypatch):
    fill(rig.work)
    folder = rig.snapshot()
    real = keeper_module.Copy._open_file

    def unreadable(self, frame, name):
        if name == "run.sh":
            raise OSError(5, "input/output error")
        return real(self, frame, name)

    monkeypatch.setattr(keeper_module.Copy, "_open_file", unreadable)
    answer = rig.ask("restore", snapshot=folder.name, folder="src")
    assert (answer["state"], answer["code"]) == ("failed", "unreadable")
    assert (rig.work / answer["folder"] / "a.txt").read_text() == "alpha"


def test_a_restore_leaves_room_in_the_work_folder(rig, monkeypatch):
    (rig.work / "src").mkdir()
    (rig.work / "src" / "big").write_bytes(os.urandom(4 * MB))
    folder = rig.snapshot()
    real = os.fstatvfs

    def little(fd):
        found = list(real(fd))
        found[0:5] = 4096, 4096, 10**6, 3 * MB // 4096, 3 * MB // 4096
        return os.statvfs_result([*found, real(fd).f_fsid])

    monkeypatch.setattr(os, "fstatvfs", little)
    answer = rig.ask("restore", snapshot=folder.name, folder="src")
    assert (answer["state"], answer["code"]) == ("failed", "no_space")
    assert (rig.work / answer["folder"]).is_dir() and clean(rig)


# ---- the goal ---------------------------------------------------------------------------------------------------


def test_the_first_goal_is_picked_and_another_one_is_refused(keeper_module, tmp_path):
    rig = Rig(keeper_module, tmp_path)
    assert (rig.marker()["state"], rig.marker()["goal"]) == ("none", None)
    assert rig.ask("session_start")["code"] == "wrong_goal"
    rig.pick("g1")
    assert (rig.marker()["state"], rig.marker()["goal"]) == ("ready", "g1")
    (rig.work / "a").write_text("a")
    marker = rig.marker()
    answer = rig.ask("change", goal="g2")
    assert (answer["state"], answer["code"]) == ("refused", "goal_fixed")
    rig.pick("g1")
    assert rig.marker() == marker and (rig.work / "a").exists() and rig.status()["goal"] == "g1"


def test_files_that_belong_to_no_goal_stay(keeper_module, tmp_path):
    rig = Rig(keeper_module, tmp_path)
    (rig.work / "found").write_text("found")
    answer = rig.ask("change")
    assert (answer["state"], answer["code"]) == ("refused", "work_not_empty")
    assert (rig.work / "found").exists() and rig.marker()["state"] == "none"


def test_another_file_system_in_place_of_the_work_folder_stops_everything(rig, monkeypatch):
    (rig.work / "a").write_text("a")
    folder = rig.snapshot()
    real = os.fstatvfs
    monkeypatch.setattr(os, "fstatvfs", lambda fd: os.statvfs_result([*real(fd), real(fd).f_fsid + 1]))
    assert rig.ask("session_start")["code"] == "work_replaced"
    assert rig.ask("restore", snapshot=folder.name, folder=".")["code"] == "work_replaced"
    assert rig.status()["problem"]["code"] == "work_replaced"
    assert rig.ids() == [folder.name] and not list(rig.work.glob("restored-*"))
    monkeypatch.setattr(os, "fstatvfs", real)
    rig.snapshot()


def test_the_marker_is_only_in_the_status_folder_is_kept_and_written_again(rig):
    marker = rig.marker()
    assert set(marker) == {"v", "goal", "state", "time"}
    rig.offset += 500
    rig.keeper.step()
    rig.new()
    assert rig.marker() == marker and list(rig.work.rglob("goal.json")) == []
    (rig.root / "status" / "goal.json").write_text('{"v":1,"goal":"g7","state":"ready","time":1}')
    rig.keeper.step()
    assert rig.marker()["goal"] == "g1"


# ---- requests, status and state ---------------------------------------------------------------------------------


def base_request(rig, **more):
    return {"v": 1, "id": "x", "time": rig.keeper.now(), "op": "session_start", "goal": "g1", **more}


RESTORE = {"op": "restore", "snapshot": "00000001-20260101T000000Z", "folder": "src"}


@pytest.mark.parametrize(
    "data",
    [b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 4000, b'{"v":NaN}', b"9" * 4000]
    + [{"v": 2}, {"v": True}, {"v": 1.0}, {"id": "y"}, {"id": 5}, {"time": "now"}, {"time": True}, {"time": -1}]
    + [{"time": 2**70}, {"op": "delete"}, {"op": ["change"]}, {"op": None}, {"goal": "../g2"}, {"goal": "G2"}]
    + [{"goal": "g2\n"}, {"goal": ""}, {"goal": "g" * 65}, {"goal": None}, {"extra": 1}, {"op": "restore"}]
    + [{**RESTORE, "snapshot": "../x"}, {**RESTORE, "snapshot": 5}, {**RESTORE, "folder": 3}],
    ids=lambda d: repr(d)[:40],
)
def test_a_malformed_request_is_refused_and_said(rig, data):
    rig.put("x", data if isinstance(data, bytes) else json.dumps(base_request(rig, **data)))
    answer = rig.until_answered("x")
    assert (answer["state"], answer["code"]) == ("refused", "malformed") and rig.ids() == []


def test_a_request_with_a_repeated_key_or_too_many_bytes_is_refused(rig):
    good = json.dumps(base_request(rig)).encode()
    for number, raw in enumerate((b'{"v":1,' + good[1:], good + b" " * 4096)):
        name = f"x{number}"
        rig.put(name, raw.replace(b'"x"', b'"%s"' % name.encode()))
        assert rig.until_answered(name)["code"] == "malformed"
    rig.put("x", good)
    assert rig.until_answered("x")["state"] == "done", "the same request without it"


def test_an_old_request_and_one_ahead_are_refused(rig):
    for name, off, code in (("old", -3700, "stale"), ("early", 120, "ahead"), ("fine", -3500, None)):
        rig.put(name, json.dumps(base_request(rig, id=name, time=rig.keeper.now() + off)))
        assert rig.until_answered(name)["code"] == code


def test_a_request_that_is_a_link_a_pipe_or_a_folder_is_refused(rig, tmp_path):
    (tmp_path / "real").write_text(json.dumps(base_request(rig, id="link")))
    os.symlink(tmp_path / "real", rig.root / "requests" / "link.json")
    os.mkfifo(rig.root / "requests" / "pipe.json")
    (rig.root / "requests" / "folder.json").mkdir()
    for name in ("link", "pipe", "folder"):
        assert rig.until_answered(name)["code"] == "malformed"


def test_requests_are_served_once_and_the_oldest_file_first(rig):
    for name, age in (("b", 30), ("a", 10), ("c", 20)):
        rig.request("session_start", name=name)
        os.utime(rig.root / "requests" / f"{name}.json", (time.time() - age,) * 2)
    for _ in range(3):
        rig.offset += 5
        rig.keeper.step()
    by_time = sorted((rig.answer(n)["snapshot"], n) for n in "abc")
    assert [name for _, name in by_time] == ["b", "c", "a"]
    rig.new()
    rig.keeper.step()
    assert len(rig.ids()) == 3


def test_one_that_was_begun_before_a_start_is_said_to_have_ended(rig):
    rig.keeper._answer({"id": "cut", "op": "restore"}, "running")
    rig.new()
    assert (rig.answer("cut")["state"], rig.answer("cut")["code"]) == ("failed", "interrupted")


def test_other_names_in_the_requests_folder_are_not_requests(rig):
    for name in ("UPPER.json", "a b.json", ".hidden.json", "x.json.tmp", "-a.json", "a" * 70 + ".json"):
        (rig.root / "requests" / name).write_text("{}")
    rig.keeper.step()
    assert [a["op"] for a in rig.status()["answers"]] == ["change"]


def test_answers_are_bounded_and_stay_while_their_file_is_there(rig, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 5)
    first = rig.ask("change", name="kept")
    for number in range(12):
        rig.offset += 1
        name = rig.request("change", name=f"n{number}")
        rig.until_answered(name)
        (rig.root / "requests" / f"{name}.json").unlink()
    rig.keeper.step()
    assert len(rig.status()["answers"]) <= 8 and rig.answer("kept") == first


def test_the_oldest_of_many_requests_is_served_first_wherever_it_is_listed(rig, monkeypatch):
    for number in range(257):
        name = rig.request("change", name=f"n{number}")
        os.utime(rig.root / "requests" / f"{name}.json", (time.time() - number,) * 2)
    real = os.scandir

    class OldestLast:
        def __init__(self, where):
            with real(where) as listing:
                self.entries = sorted(listing, key=lambda entry: -entry.stat(follow_symlinks=False).st_mtime_ns)

        def __enter__(self):
            return iter(self.entries)

        def __exit__(self, *error):
            pass

    monkeypatch.setattr(os, "scandir", OldestLast)
    rig.keeper.step()
    assert rig.answer("n256")["state"] == "done" and rig.answer("n0") is None


def test_of_many_requests_in_any_order_each_is_served_once(rig, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 5)
    chance, real, served = random.Random(1), os.scandir, []

    class AnyOrder:
        def __init__(self, where):
            with real(where) as listing:
                self.entries = list(listing)
            chance.shuffle(self.entries)

        def __enter__(self):
            return iter(self.entries)

        def __exit__(self, *error):
            pass

    real_serve = rig.keeper._serve
    rig.keeper._serve = lambda request: served.append(request["id"]) or real_serve(request)
    names = [rig.request("change", name=f"n{number}") for number in range(400)]
    monkeypatch.setattr(os, "scandir", AnyOrder)
    for _ in range(420):
        rig.keeper.step()
    monkeypatch.setattr(os, "scandir", real)
    assert sorted(served) == sorted(names)
    assert all(rig.answer(name)["state"] == "done" for name in names)
    for name in names:
        (rig.root / "requests" / f"{name}.json").unlink()
    rig.keeper.step()
    assert len(rig.keeper.state["answers"]) <= 6


def test_no_request_is_served_while_too_many_answers_are_kept(rig, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 2)
    monkeypatch.setattr(keeper_module, "MAX_ALL_ANSWERS", 6)
    names = [rig.request("change", name=f"n{number}") for number in range(8)]
    for _ in range(12):
        rig.keeper.step()
    assert len(rig.keeper.state["answers"]) == 6
    for name in names:
        if name in rig.keeper.state["answers"]:
            (rig.root / "requests" / f"{name}.json").unlink()
    for _ in range(6):
        rig.keeper.step()
    assert not [n for n in names if (rig.root / "requests" / f"{n}.json").exists() and not rig.answer(n)]


def test_an_answer_stays_when_it_cannot_be_told_whether_its_file_is_gone(tmp_path, keeper_module, monkeypatch):
    fd = os.open(tmp_path, os.O_RDONLY)
    (tmp_path / "there").touch()
    assert keeper_module.is_gone("missing", fd) is True and keeper_module.is_gone("there", fd) is False
    monkeypatch.setattr(os, "stat", lambda *args, **more: (_ for _ in ()).throw(OSError(5, "input/output error")))
    assert keeper_module.is_gone("there", fd) is False
    os.close(fd)


def test_the_status_is_written_during_long_work(rig, keeper_module, monkeypatch):
    for number in range(20):
        (rig.work / str(number)).write_text("a")
    monkeypatch.setattr(keeper_module, "BEAT", 0)
    seen = []
    real = keeper_module.Copy._copy

    def look(self, *args):
        real(self, *args)
        rig.offset += 2
        self.tick()
        seen.append((rig.status()["doing"], rig.status()["time"]))

    monkeypatch.setattr(keeper_module.Copy, "_copy", look)
    rig.snapshot()
    assert {doing for doing, _ in seen} == {"snapshot"} and len({moment for _, moment in seen}) == 20
    rig.offset += 100
    rig.keeper.step()
    assert rig.status()["doing"] == "idle" and rig.status()["time"] >= rig.keeper.now() - 1


def test_the_status_has_exactly_the_documented_fields(rig):
    fill(rig.work)
    rig.snapshot()
    status = rig.status()
    assert set(status) == set("v time goal doing problem activity store unreadable snapshots answers".split())
    assert set(status["store"]) == {"size", "free"}
    assert set(status["snapshots"][0]) == set("id time reason files bytes opened skipped folders kept".split())
    assert set(status["answers"][0]) == set("id op state code time snapshot folder".split())
    assert status["snapshots"][0]["folders"] == ["empty", "src"]


def test_folder_names_in_the_status_are_plain_and_few(rig):
    for name in ("ok-1", "two words", "été", "<b>", "x" * 65, *(f"z{n:02d}" for n in range(40))):
        (rig.work / name).mkdir()
    os.mkdir(os.fsencode(rig.work) + b"/\xff\xfe")
    rig.snapshot()
    assert rig.status()["snapshots"][0]["folders"] == ["ok-1", *(f"z{n:02d}" for n in range(29))]


def test_files_are_replaced_by_a_rename(rig, keeper_module, monkeypatch):
    path = rig.root / "status" / "goal.json"
    before = path.read_bytes()
    monkeypatch.setattr(os, "rename", lambda *args, **more: (_ for _ in ()).throw(OSError(28, "no space")))
    with pytest.raises(OSError):
        keeper_module.write_small(str(path.parent), "goal.json", {"v": 1})
    assert path.read_bytes() == before


@pytest.mark.parametrize("text", ['{"v":1}', "", None, "5", '{"v":1,"goal":"../x","disk":null,"next":1,"answers":{}}'])
def test_a_damaged_or_lost_state_stops_everything_and_says_so(rig, text):
    (rig.work / "a").write_text("a")
    rig.snapshot()
    path = rig.store / "state.json"
    path.unlink() if text is None else path.write_text(text)
    rig.new()
    rig.request("session_start")
    rig.offset += 3600
    rig.keeper.step()
    assert (rig.marker()["state"], rig.marker()["goal"]) == ("error", None)
    assert rig.status()["problem"]["code"] == "state_damaged" and rig.status()["doing"] == "error"
    assert (path.read_text() if path.exists() else None) == text and (rig.work / "a").exists()


def test_a_state_that_cannot_be_saved_begins_nothing_and_the_status_goes_on(rig, keeper_module, monkeypatch):
    real = keeper_module.write_small

    def fails(folder, name, value):
        if name == "state.json":
            raise OSError(28, "no space")
        return real(folder, name, value)

    (rig.work / "a").write_text("a")
    name = rig.request("session_start")
    monkeypatch.setattr(keeper_module, "write_small", fails)
    for _ in range(4):
        rig.offset += 20
        rig.keeper.beaten = float("-inf")
        rig.keeper.step()
        assert rig.status()["time"] >= rig.keeper.now() - 1 and rig.status()["problem"]["code"] == "store_full"
    assert rig.ids() == [] and clean(rig)
    monkeypatch.setattr(keeper_module, "write_small", real)
    assert rig.until_answered(name)["state"] == "done"


def test_a_goal_that_cannot_be_saved_is_not_marked(keeper_module, tmp_path, monkeypatch):
    rig = Rig(keeper_module, tmp_path)
    real, calls = keeper_module.write_small, []

    def fails(folder, name, value):
        if name == "state.json" and value["goal"]:
            calls.append(name)
            raise OSError(28, "no space")
        return real(folder, name, value)

    monkeypatch.setattr(keeper_module, "write_small", fails)
    assert rig.ask("change")["state"] == "refused" and calls
    monkeypatch.setattr(keeper_module, "write_small", real)
    rig.keeper.step()
    assert rig.marker()["state"] == "none" and rig.status()["goal"] is None


def failing_once(keeper_module, monkeypatch, wanted):
    """The next write of a file that ``wanted`` (name, value) is true for fails."""
    real, failed = keeper_module.write_small, []

    def fails(folder, name, value):
        if not failed and wanted(name, value):
            failed.append(name)
            raise OSError(28, "no space")
        return real(folder, name, value)

    monkeypatch.setattr(keeper_module, "write_small", fails)
    return failed


def test_a_goal_that_was_picked_is_done_though_the_marker_waits(keeper_module, tmp_path, monkeypatch):
    rig = Rig(keeper_module, tmp_path)
    failed = failing_once(keeper_module, monkeypatch, lambda name, value: name == "goal.json" and value["goal"])
    assert rig.ask("change")["state"] == "done" and failed
    rig.keeper.step()
    assert rig.marker()["goal"] == "g1"
    rig.snapshot()
    assert stat.S_IMODE((rig.store / "goals" / "g1").stat().st_mode) == 0o700


def test_a_snapshot_that_was_taken_is_done_though_the_state_waits(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    failed = failing_once(keeper_module, monkeypatch, lambda name, value: name == "state.json" and value["next"] == 2)
    answer = rig.ask("session_start")
    assert answer["state"] == "done" and rig.ids() == [answer["snapshot"]] and failed
    rig.keeper.step()
    assert json.loads((rig.store / "state.json").read_text())["next"] == 2


def test_a_snapshot_whose_name_is_not_durable_is_refused_and_gone(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    real = keeper_module.sync_folder

    def fails(path):
        if path.endswith("g1"):
            raise OSError(5, "input/output error")
        real(path)

    monkeypatch.setattr(keeper_module, "sync_folder", fails)
    answer = rig.ask("session_start")
    assert (answer["state"], answer["code"]) == ("refused", "disk_error")
    monkeypatch.setattr(keeper_module, "sync_folder", real)
    rig.activity()
    rig.new()
    assert rig.ids() == [] and clean(rig) and not list((rig.store / "goals" / "g1").iterdir())


def test_the_trash_is_emptied_in_pieces_and_requests_go_first(rig, keeper_module, monkeypatch):
    for number in range(50):
        (rig.store / "trash" / f"t{number}" / "in").mkdir(parents=True)
    monkeypatch.setattr(keeper_module, "CLEAN_SECONDS", 0)
    rig.activity()
    rig.new()
    left = len(list((rig.store / "trash").iterdir()))
    assert left == 50, "a start does not wait for it"
    seen = []
    real = rig.keeper._write_status

    def look():
        real()
        seen.append(rig.status()["doing"])

    rig.keeper._write_status = look
    assert rig.keeper.step() is True and "cleaning" in seen
    name = rig.request("change")
    rig.keeper.step()
    assert rig.answer(name)["state"] == "done", "served while there is more to delete"
    (rig.work / "a").write_text("a")
    rig.snapshot()
    assert len(list((rig.store / "trash").iterdir())) >= left
    monkeypatch.setattr(keeper_module, "CLEAN_SECONDS", 5)
    assert clean(rig) and rig.status()["doing"] == "idle" and rig.keeper.step() is False


def test_room_is_first_sought_in_the_trash(rig, monkeypatch):
    Small(rig, monkeypatch, 22 * MB)
    (rig.work / "big").write_bytes(os.urandom(5 * MB))
    made = [rig.timer().name]
    (rig.store / "trash" / "left").mkdir()
    (rig.store / "trash" / "left" / "big").write_bytes(os.urandom(14 * MB))
    (rig.work / "big").write_bytes(os.urandom(5 * MB))
    made.append(rig.timer().name)
    assert rig.ids() == made


def test_a_newest_snapshot_that_cannot_be_opened_is_said_and_the_next_is_a_full_copy(rig):
    (rig.work / "a").write_text("a")
    one = rig.snapshot()
    (one / "tree").rename(one / "elsewhere")
    rig.offset += 60
    two = rig.snapshot()
    assert (two / "tree" / "a").read_text() == "a" and rig.manifest(two)["copied"] == 1
    assert rig.status()["unreadable"] == 1 and rig.ids() == [two.name] and one.exists()


def test_what_a_snapshot_could_hold_a_restore_can(rig, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_PENDING", 20)
    folder = rig.work
    for _ in range(5):
        for number in range(9):
            (folder / f"empty{number}").mkdir(parents=True)
        (folder / "branch").mkdir()
        (folder / "a \udcff").mkdir()
        folder = folder / "branch"

    def branch(last):
        return lambda listing: sorted(listing, key=lambda entry: (entry.name == "branch") == last)

    # The last one listed is entered first: the branch after its siblings in the snapshot, before them in the restore.
    monkeypatch.setattr(keeper_module, "by_inode", branch(False))
    taken = rig.snapshot()
    assert rig.manifest(taken)["skipped"] == {}
    monkeypatch.setattr(keeper_module, "by_inode", branch(True))
    real, most = keeper_module.Copy._entry, []

    def look(self, *args):
        real(self, *args)
        most.append(self.pending)

    monkeypatch.setattr(keeper_module.Copy, "_entry", look)
    answer = rig.ask("restore", snapshot=taken.name, folder=".")
    assert answer["state"] == "done" and picture(rig.work / answer["folder"]) == picture(taken / "tree")
    assert max(most) > 2 * 20, "the case this test is about"


def test_the_names_that_wait_in_a_restore_are_not_in_memory(rig, keeper_module, monkeypatch):
    (rig.work / "d").mkdir()
    taken = rig.snapshot()
    kinds = []
    real = keeper_module.Copy.run
    monkeypatch.setattr(
        keeper_module.Copy, "run", lambda self: (kinds.append((self.live, type(self.waiting).__name__)), real(self))[1]
    )
    rig.ask("restore", snapshot=taken.name, folder=".")
    rig.snapshot()
    assert kinds == [(False, "Index"), (True, "list")]


def test_a_snapshot_that_cannot_be_read_is_said_and_left_alone(rig):
    (rig.work / "a").write_text("a")
    one, two = rig.snapshot(), rig.snapshot()
    (two / "manifest.json").write_text("{}")
    state = json.loads((rig.store / "state.json").read_text())
    (rig.store / "state.json").write_text(json.dumps({**state, "next": 1}))
    rig.new()
    assert rig.status()["unreadable"] == 1 and rig.ids() == [one.name]
    rig.offset += 60
    three = rig.snapshot()
    assert three.name > two.name and two.exists() and rig.status()["unreadable"] == 1
    assert rig.ask("restore", snapshot=two.name, folder=".")["code"] == "no_snapshot"


def test_a_half_made_snapshot_is_removed_at_the_start(rig):
    (rig.work / "a").write_text("a")
    rig.snapshot()
    (rig.store / "goals" / "g1" / "new" / "tree").mkdir(parents=True)
    (rig.store / "goals" / "g1" / "new" / "tree" / "part").write_bytes(b"part")
    rig.new()
    assert clean(rig) and len(rig.ids()) == 1


def test_what_cannot_be_deleted_does_not_hold_up_the_start_or_a_snapshot(rig, monkeypatch):
    (rig.work / "a").write_text("a")
    (rig.store / "trash" / "stays").mkdir()
    for number in range(20):
        (rig.store / "trash" / f"goes{number}").mkdir()
    real = os.rmdir

    def stays(name, **more):
        if name == "stays":
            raise OSError(5, "input/output error")
        return real(name, **more)

    monkeypatch.setattr(os, "rmdir", stays)
    rig.activity()
    rig.new()
    assert rig.keeper.step() is False
    assert rig.status()["goal"] == "g1" and [p.name for p in (rig.store / "trash").iterdir()] == ["stays"]
    assert rig.status()["problem"]["code"] == "disk_error"
    rig.snapshot()


@pytest.mark.parametrize(
    "more",
    [{"running": -1}, {"running": True}, {"last": "x"}, {"goal": "../x"}, {"goal": 5}, {"more": 1}, {"v": True}]
    + [{"time": None}, {"v": 2}],
    ids=repr,
)
def test_a_wrong_activity_file_is_bad(rig, more):
    rig.activity()
    assert rig.keeper._activity()[0] == "ok"
    rig.activity(**more)
    assert rig.keeper._activity()[0] == "bad"


def test_the_goal_pattern_is_the_command_servers(keeper_module):
    assert keeper_module.ID.pattern == "[a-z0-9][a-z0-9-]{0,63}"
    server = SOURCE.parent / "server.py"
    if server.exists():
        assert f'_GOAL = re.compile(r"{keeper_module.ID.pattern}")' in server.read_text()


def test_folders_come_from_the_environment(keeper_module):
    assert keeper_module.Config.from_env({}) == keeper_module.Config()
    made = keeper_module.Config.from_env({"KEEPER_BOX_STATUS": "/x", "KEEPER_WORK": ""})
    assert (made.box_status, made.work) == ("/x", "/work")


def program(tmp_path, own=True):
    """The program as a process; with ``own`` its store counts as a file system of its own."""
    folders = {name: tmp_path / name for name in ("work", "store", "status", "requests", "box_status")}
    for path in folders.values():
        path.mkdir(exist_ok=True)
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('keeper', {str(SOURCE)!r})\n"
        "k = sys.modules['keeper'] = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(k)\n"
        "k.own_file_system = lambda config: True\n"
        "sys.exit(k.main())\n"
    )
    command = ["-c", code] if own else [str(SOURCE)]
    env = {f"KEEPER_{name.upper()}": str(path) for name, path in folders.items()}
    return subprocess.Popen([sys.executable, "-I", *command], env=env, stderr=subprocess.PIPE, text=True)


def ended(process):
    """The exit code and what it said."""
    said = process.communicate(timeout=30)[1]
    return process.returncode, said


def test_the_program_serves_requests_is_alone_on_its_store_and_goes_on_after_a_kill(tmp_path):
    def ask(name, op):
        value = {"v": 1, "id": name, "time": int(time.time()), "goal": "g1", "op": op}
        (tmp_path / "requests" / "part").write_text(json.dumps(value))
        (tmp_path / "requests" / "part").rename(tmp_path / "requests" / f"{name}.json")
        for _ in range(300):
            time.sleep(0.1)
            if (tmp_path / "status" / "status.json").exists():
                for answer in json.loads((tmp_path / "status" / "status.json").read_text())["answers"]:
                    if answer["id"] == name and answer["state"] != "running":
                        return answer
        raise AssertionError(name)

    process = program(tmp_path)
    try:
        assert ask("one", "change")["state"] == "done"
        assert ended(program(tmp_path)) == (2, "keeper: another keeper has this store\n")
        (tmp_path / "work" / "a").write_text("a")
        process.send_signal(signal.SIGKILL)
        ended(process)
        process = program(tmp_path)
        assert ask("two", "session_start")["state"] == "done"
    finally:
        process.kill()
        ended(process)


def told(tmp_path):
    marker, status = (json.loads((tmp_path / "status" / n).read_text()) for n in ("goal.json", "status.json"))
    return marker["state"], marker["goal"], status["problem"]["code"], status["doing"]


def test_the_program_says_that_its_store_is_shared_and_ends(tmp_path):
    (tmp_path / "status").mkdir()
    (tmp_path / "status" / "goal.json").write_text('{"v":1,"goal":"g1","state":"ready","time":1}')
    assert ended(program(tmp_path, own=False)) == (1, "keeper: store_shared\n")
    assert told(tmp_path) == ("error", None, "store_shared", "error")
    assert list((tmp_path / "store").iterdir()) == [], "nothing is made in such a folder"


@not_root
def test_the_program_says_that_its_store_cannot_be_written_and_ends(tmp_path):
    (tmp_path / "store").mkdir(mode=0o555)
    code, said = ended(program(tmp_path))
    assert code == 1 and len(said.splitlines()) == 2 and said.endswith("keeper: disk_error\n")
    assert told(tmp_path) == ("error", None, "disk_error", "error")


@not_root
def test_the_program_ends_in_words_when_its_status_folder_cannot_be_written(tmp_path):
    (tmp_path / "status").mkdir(mode=0o555)
    code, said = ended(program(tmp_path))
    assert code == 1 and "Traceback" not in said and said.endswith("keeper: disk_error\n")


def test_what_is_a_file_system_of_its_own_is_told_by_device_numbers(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("box_keeper_plain", SOURCE)
    plain = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plain)
    spec.loader.exec_module(plain)
    here = str(tmp_path)
    assert plain.own_file_system(plain.Config(work=here, store=here, status=here)) is False
    assert plain.own_file_system(plain.Config(work=here, store="/proc", status=here)) is True
    assert plain.own_file_system(plain.Config(work="/proc", store="/proc", status=here)) is False
    assert plain.own_file_system(plain.Config(work=here, store="/proc", status=here + "/missing")) is False


# ---- a crash, a full disk, a large tree -------------------------------------------------------------------------


class CrashingOs:
    """The os module, ending the process at once before its n-th call that writes."""

    NAMES = "rename unlink mkdir rmdir link symlink pwrite open fsync chmod fchmod utime ftruncate makedirs".split()

    def __init__(self, at: int) -> None:
        self.at, self.calls = at, 0
        for name in self.NAMES:
            setattr(self, name, self._wrap(name))

    def _wrap(self, name):
        real = getattr(os, name)

        def call(*args, **more):
            if name != "open" or args[1] & os.O_CREAT:
                self.calls += 1
                if self.calls == self.at:
                    os._exit(9)
            return real(*args, **more)

        return call

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.mark.parametrize("op", ["change", "session_start", "restore"])
def test_a_crash_at_any_writing_call_loses_nothing(keeper_module, tmp_path, monkeypatch, op):
    monkeypatch.setattr(keeper_module, "KEEP_ALL", 100)
    base = Rig(keeper_module, tmp_path / "base")
    if op != "change":
        base.pick()
        fill(base.work)
        for _ in range(4):  # with old ones that the next snapshot drops
            base.timer()
    live, kept = picture(base.work), base.ids()
    trees = {name: picture(base.folder(name) / "tree") for name in kept}
    more = {"snapshot": kept[0], "folder": "src"} if op == "restore" else {}

    def one(at: int) -> bool:
        root = tmp_path / "run"
        subprocess.run(["cp", "-a", str(tmp_path / "base"), str(root)], check=True)
        rig = Rig(keeper_module, root)
        rig.offset = base.offset + 100
        name = rig.request(op, name="crash", **more)
        child = os.fork()
        if child == 0:
            code = 1
            try:
                keeper_module.os = CrashingOs(at)
                rig.until_answered(name)
                code = 0
            finally:
                os._exit(code)
        code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
        assert code in (0, 9), code
        rig.new()
        answer = rig.until_answered(name)
        assert answer["state"] == "done" or (code == 9 and answer["code"] == "interrupted"), (at, answer)
        goal = rig.marker()["goal"]
        assert goal == ("g1" if op != "change" or rig.keeper.state["goal"] else None), at
        assert clean(rig) and rig.status()["problem"] is None, at
        mine = {k: v for k, v in picture(rig.work).items() if not k.startswith("restored-")}
        assert mine == live, at
        for snapshot in rig.ids():
            assert picture(rig.folder(snapshot) / "tree") == trees.get(snapshot, live), at
        assert set(kept) - set(rig.ids()) <= set(kept[:2] if op == "session_start" else []), at
        if op == "change" and answer["state"] != "done" and goal is None:
            rig.pick()
        open_up(root)
        shutil.rmtree(root)
        return code == 9

    at = 1
    while one(at):
        at += 1
    assert at > {"change": 12, "session_start": 60, "restore": 30}[op]


def test_a_write_that_fails_leaves_nothing_of_the_snapshot(rig, monkeypatch):
    for number in range(20):
        (rig.work / f"f{number}").write_bytes(os.urandom(10_000))
    real, calls = os.pwrite, []

    def full(fd, data, offset):
        if "/new/tree" in os.readlink(f"/proc/self/fd/{fd}"):
            calls.append(fd)
            if len(calls) == 5:
                raise OSError(28, "no space")
        return real(fd, data, offset)

    monkeypatch.setattr(os, "pwrite", full)
    assert rig.ask("session_start")["code"] == "store_full"
    assert rig.ids() == [] and clean(rig)
    rig.snapshot()


@pytest.fixture
def small():
    folder = os.environ.get("BOX_KEEPER_SMALL_FS")
    if not folder:
        pytest.skip("BOX_KEEPER_SMALL_FS does not name a small file system")
    path = Path(folder) / f"t{random.randrange(10**9)}"
    path.mkdir()
    yield path
    open_up(path)
    shutil.rmtree(path)


def test_a_store_on_a_full_disk(keeper_module, tmp_path, small, real_calls):
    rig = Rig(keeper_module, tmp_path, store=small)
    rig.pick()
    size = shutil.disk_usage(small).free // 5
    made = []
    for _ in range(8):
        (rig.work / "a").write_bytes(os.urandom(size))
        made.append(rig.timer().name)
    assert 2 <= len(rig.ids()) <= 4 and rig.ids() == made[-len(rig.ids()) :]
    with open(small / "filler", "wb") as handle:
        try:
            while True:
                handle.write(os.urandom(65536))
                handle.flush()
        except OSError:
            pass
    (rig.work / "a").write_bytes(os.urandom(size))
    before = rig.ids()
    for _ in range(3):
        rig.timer()
    assert rig.status()["problem"]["code"] == "store_full" and rig.ids()[-1] == before[-1] and clean(rig)
    (small / "filler").unlink()
    assert rig.timer() and (rig.folder(rig.ids()[-1]) / "tree" / "a").stat().st_size == size


def test_a_work_folder_that_is_full(keeper_module, tmp_path, small, real_calls):
    rig = Rig(keeper_module, tmp_path, work=small)
    rig.pick()
    (rig.work / "a").mkdir()
    (rig.work / "a" / "big").write_bytes(os.urandom(shutil.disk_usage(small).free * 2 // 3))
    folder = rig.snapshot()
    answer = rig.ask("restore", snapshot=folder.name, folder="a")
    assert (answer["state"], answer["code"]) == ("failed", "no_space")
    assert (rig.work / answer["folder"]).is_dir() and shutil.disk_usage(small).free >= MB // 2
    shutil.rmtree(rig.work / answer["folder"].split("/")[0])
    (rig.work / "a" / "big").unlink()
    assert rig.ask("restore", snapshot=folder.name, folder="a")["state"] == "done"


def test_a_tree_of_200000_files(keeper_module, tmp_path, real_calls):
    if os.environ.get("BOX_KEEPER_BIG") != "1":
        pytest.skip("BOX_KEEPER_BIG is not 1")
    rig = Rig(keeper_module, tmp_path)
    rig.pick()
    for folder in range(400):
        (rig.work / f"d{folder}").mkdir()
        for number in range(500):
            (rig.work / f"d{folder}" / f"f{number}").write_bytes(b"%d-%d" % (folder, number))
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    times = {}

    def timed(name, call):
        start = time.monotonic()
        found = call()
        times[name] = round(time.monotonic() - start, 1)
        return found

    taken = timed("first", rig.snapshot)
    rig.offset += 60
    second = timed("second", rig.snapshot)
    manifest = rig.manifest(second)
    assert (manifest["files"], manifest["copied"]) == (200_000, 0)
    assert timed("restore", lambda: rig.ask("restore", snapshot=taken.name, folder="."))["state"] == "done"
    timed("drop", lambda: rig.keeper._drop(rig.keeper.snapshots[0]))
    assert clean(rig)
    grown = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) // 1024
    print(times, "seconds;", grown, "MB grown")
    assert grown < 100 and all(value < 240 for value in times.values())
