"""The keeper of the work sandbox (box/keeper.py): snapshots of each goal's files, and restore.

Plain Linux processes on real folders; no database. They skip on other systems. The tests of the copying code run one
goal in this process; the tests of the keeper run its children, which stay the user they are. Some need more:

* root with CHOWN, SETUID, SETGID and KILL: the tests of the users (``as_root``);
* ``BOX_KEEPER_BIG=1`` runs the 200,000 file test;
* ``BOX_KEEPER_SMALL_FS=<folder>`` names an empty ext4 file system of 32 to 128 MB, for the full disk tests.
"""

import contextlib
import importlib.util
import json
import mmap
import os
import random
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

LINUX = sys.platform.startswith("linux")
if LINUX:
    import resource

pytestmark = pytest.mark.skipif(not LINUX, reason="the keeper runs on Linux only")
not_root = pytest.mark.skipif(LINUX and os.geteuid() == 0, reason="rights of the owner do not apply to root")
as_root = pytest.mark.skipif(not LINUX or os.geteuid() != 0, reason="needs to be root, to become a goal's user")

SOURCE = Path(__file__).resolve().parent.parent / "box" / "keeper.py"
MB = 1024 * 1024
DAY = 86400
GOAL_ID = "3f0c2f4e-0000-4000-8000-00000000000{}"


def load(name="box_keeper_under_test"):
    spec = importlib.util.spec_from_file_location(name, SOURCE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def keeper_module():
    return load()


@pytest.fixture
def real_calls():
    """Asks for the real calls that make files durable."""


@pytest.fixture(autouse=True)
def quick(request, monkeypatch, keeper_module):
    if "real_calls" not in request.fixturenames:
        for name in ("sync_disk", "sync_folder"):
            monkeypatch.setattr(keeper_module, name, lambda where: None)
        monkeypatch.setattr(os, "fsync", lambda fd: None)
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: True)
    monkeypatch.setattr(keeper_module, "RESERVE", MB)
    if "users" not in request.fixturenames:  # one user for root and for every goal, and no change of it
        monkeypatch.setattr(keeper_module, "ROOT", os.geteuid())
        monkeypatch.setattr(keeper_module, "ids_of", lambda goal: (os.geteuid(), os.getegid()))
        monkeypatch.setattr(keeper_module, "become", lambda user, group: None)


@pytest.fixture(autouse=True)
def left_as_it_was(tmp_path):
    """The process keeps its mask and limit, and pytest can remove read-only folders."""
    mask, limit = os.umask(0o022), resource.getrlimit(resource.RLIMIT_NOFILE)
    yield
    os.umask(mask)
    resource.setrlimit(resource.RLIMIT_NOFILE, limit)
    open_up(tmp_path)


class Rig:
    """One goal's files and its store, in this process, with a clock that can be moved."""

    def __init__(self, module, root: Path, work: Path | None = None, store: Path | None = None) -> None:
        self.module, self.root = module, root
        self.place = (work or root / "place") if work is None else work
        self.work, self.store = self.place / "files", store or root / "store"
        for path in (self.work, self.store):
            path.mkdir(parents=True, exist_ok=True)
        # Files made by a test are older than the start of the snapshots that follow.
        self.offset = 10.0
        self.number = 0

    def now_ns(self):
        return time.time_ns() + int(self.offset * 10**9)

    def goal(self):
        """The goal's snapshots as a child finds them."""
        if hasattr(self, "fd"):
            os.close(self.fd)
        self.fd = os.open(self.place, os.O_PATH)
        goal = self.module.Goal(str(self.store), self.fd, self.now_ns)
        goal.load()
        return goal

    def snapshot(self, reason="session"):
        return self.folder(self.goal().take(reason)["id"])

    def timer(self, after=1900):
        """A snapshot as the timer makes it, or None; what it was stopped by is in ``code``."""
        self.offset += after
        try:
            return self.snapshot("timer")
        except self.module.Stop as stop:
            self.code = stop.code
            return None

    def restore(self, folder: Path, path: str):
        """The new folder."""
        self.number += 1
        name = f"restored-{self.number}"
        self.goal().restore(folder.name, path, name)
        return "/".join([name, *([] if path == "." else path.split("/")[-1:])])

    def folder(self, snapshot):
        return self.store / snapshot

    def ids(self):
        return [m["id"] for m in self.goal().snapshots]

    def row(self):
        """What the app is told of the newest snapshot."""
        return self.goal().rows()[0]

    def manifest(self, folder):
        return json.loads((folder / "manifest.json").read_text())


@pytest.fixture
def rig(keeper_module, tmp_path):
    os.umask(0)
    keeper_module.raise_open_files()
    return Rig(keeper_module, tmp_path)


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
    """Nothing half done is in the goal's store, once the keeper had the time to delete it."""
    rig.goal().clean()
    return not list((rig.store / "trash").iterdir()) and not (rig.store / "new").exists()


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


def test_a_clock_that_was_ahead_does_not_change_the_order_of_snapshots(rig):
    path = rig.work / "a"
    path.write_text("one")
    rig.offset = 30 * DAY
    first = rig.snapshot()
    rig.offset = 60.0
    path.write_text("a text of another size")
    second = rig.timer(0)
    assert (second / "tree" / "a").read_text() == "a text of another size" and second.name > first.name
    assert [row["id"] for row in rig.goal().rows()] == [second.name, first.name]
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
    (rig.work / "b").write_text("after it")
    two = rig.snapshot()
    assert (two / "tree" / "a").samefile(one / "tree" / "a")
    assert (one / "tree" / "b").read_text() == "before" and (two / "tree" / "b").read_text() == "after it"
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
    restored = rig.restore(folder, ".")
    for copy in (folder / "tree" / "sparse", rig.work / restored / "sparse"):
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
    shown = rig.row()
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
    assert rig.row()["skipped"] == {"pipe": 2, "socket": 1}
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
        rig.restore(rig.folder(rig.ids()[-1]), ".")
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

    goal = rig.goal()
    monkeypatch.setattr(os, "scandir", Twice)
    goal.take("timer")
    monkeypatch.setattr(os, "scandir", real)
    assert picture(rig.folder(rig.ids()[-1]) / "tree") == picture(rig.work)


def test_what_lies_deeper_or_is_more_than_the_walk_may_hold_is_counted(rig, keeper_module, monkeypatch):
    (rig.work / "/".join("d" * 40)).mkdir(parents=True)
    for number in range(30):
        (rig.work / "many" / str(number)).mkdir(parents=True)
    monkeypatch.setattr(keeper_module, "depth_limit", lambda: 20)
    monkeypatch.setattr(keeper_module, "MAX_PENDING", 25)
    rig.snapshot()
    skipped = rig.row()["skipped"]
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
    assert clean(rig)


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


def recorded(keeper_module, monkeypatch):
    """The calls that make files durable, and the renames, as they come."""
    calls = []

    def name_of(fd):
        return Path(os.readlink(f"/proc/self/fd/{fd}")).name

    monkeypatch.setattr(keeper_module, "sync_disk", lambda fd: calls.append(("disk", name_of(fd))))
    monkeypatch.setattr(keeper_module, "sync_folder", lambda path: calls.append(("folder", Path(path).name)))
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(("file", name_of(fd))))
    real = os.rename

    def rename(source, target, **more):
        calls.append(("rename", Path(target).name))
        real(source, target, **more)

    monkeypatch.setattr(os, "rename", rename)
    return calls


def test_a_snapshot_is_durable_before_it_has_its_name(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    calls = recorded(keeper_module, monkeypatch)
    name = rig.snapshot().name
    assert calls == [
        ("disk", "files"),
        ("file", ".manifest.json.tmp"),
        ("rename", "manifest.json"),
        ("folder", "new"),
        ("disk", "new"),
        ("rename", name),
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
    """A disk of a few MB for the store, as the keeper sees it; ``other`` is what other goals have there. With
    ``inodes`` it has room for so many files."""

    def __init__(self, rig, monkeypatch, size, other=0, inodes=None):
        real = os.statvfs

        def seen(path):
            if str(path) != str(rig.store):
                return real(path)
            free = (size if inodes else max(0, size - other - used(rig.store))) // 4096
            found = list(real(path))
            found[0:5] = 4096, 4096, size // 4096, free, free
            if inodes is not None:
                found[5], found[6], found[7] = inodes, inodes, inodes
            return os.statvfs_result(found)

        monkeypatch.setattr(os, "statvfs", seen)


def test_the_oldest_go_first_when_the_store_is_full(rig, monkeypatch):
    Small(rig, monkeypatch, 44 * MB, other=22 * MB)
    made = []
    for _ in range(6):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.timer().name)
        assert used(rig.store) <= 22 * MB
    assert rig.ids() == made[-4:]


def test_those_that_may_be_dropped_take_at_most_half_of_the_store(rig, monkeypatch):
    Small(rig, monkeypatch, 41 * MB)
    made = []
    for number in range(8):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.timer().name)
    assert rig.ids() == made[-5:], "four of 5 MB, and the newest"
    (rig.work / "big").write_bytes(os.urandom(21 * MB))
    made.append(rig.timer().name)
    assert rig.ids()[-1] == made[-1], "the newest may be larger than that"


def test_what_a_session_keeps_does_not_count_as_droppable(rig, monkeypatch):
    Small(rig, monkeypatch, 62 * MB)
    made = []
    for number in range(11):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.snapshot().name if number < 2 else rig.timer().name)
    assert rig.ids() == [*made[:2], *made[-7:]], "two of a session, six that may be dropped, and the newest"


def test_those_that_may_be_dropped_take_at_most_half_of_the_inodes(rig, monkeypatch):
    Small(rig, monkeypatch, 400 * MB, inodes=5000)
    made = []
    for number in range(8):
        for name in range(600):
            (rig.work / str(name)).write_text("x" * (number + 1))
        made.append(rig.timer().name)
    assert rig.ids() == made[-5:], "four of 600 and the newest"


def test_days_of_snapshots_are_kept_though_a_session_began_before_them(rig, monkeypatch):
    Small(rig, monkeypatch, 10 * MB)
    start = (rig.now_ns() // 10**9 // DAY + 1) * DAY
    for number in range(3):
        (rig.work / str(number)).write_bytes(os.urandom(100_000))
    rig.offset = start - time.time()
    first = rig.snapshot()
    moments = []
    for number in range(1, 9 * 8):  # a third is written anew about every three hours, for nine days
        rig.offset = start + number * (3 * 3600 + 60) - time.time()
        (rig.work / str(number % 3)).write_bytes(os.urandom(100_000 + number))
        rig.timer(0)
        moments.append(rig.goal().snapshots[-1]["time"])
    now = rig.now_ns() // 10**9
    last_of_day = {m // DAY: m for m in moments if now - m > 48 * 3600}
    wanted = {m for m in moments if now - m <= 48 * 3600} | set(last_of_day.values())
    assert {m["time"] for m in rig.goal().snapshots} == wanted | {rig.manifest(first)["time"]}
    assert len(wanted) > 20


def test_what_the_newest_still_holds_does_not_count_as_droppable(rig, monkeypatch):
    Small(rig, monkeypatch, 40 * MB)
    (rig.work / "big").write_bytes(os.urandom(25 * MB))
    for _ in range(6):
        rig.timer()
    assert len(rig.ids()) == 6


def test_the_newest_two_of_a_session_are_never_dropped(rig, monkeypatch):
    Small(rig, monkeypatch, 44 * MB, other=22 * MB)
    made = []
    for number in range(8):
        (rig.work / "big").write_bytes(os.urandom(5 * MB))
        made.append(rig.snapshot().name if number in (0, 1, 2) else rig.timer().name)
    assert rig.ids() == [made[1], made[2], *made[-2:]]
    assert [row["kept"] for row in rig.goal().rows()] == [True, False, True, True]


def test_nothing_is_dropped_when_that_cannot_help(rig, monkeypatch):
    Small(rig, monkeypatch, 48 * MB, other=24 * MB)
    (rig.work / "big").write_bytes(os.urandom(12 * MB))
    for _ in range(5):
        rig.timer()
    before = rig.ids()
    (rig.work / "big").write_bytes(os.urandom(12 * MB))
    assert rig.timer() is None and rig.code == "store_full" and rig.ids() == before and clean(rig)
    (rig.work / "big").unlink()
    assert rig.timer()


def test_what_other_goals_have_is_not_taken_for_what_dropping_frees(rig, monkeypatch):
    Small(rig, monkeypatch, 60 * MB, other=50 * MB)
    for number in range(4):
        (rig.work / "a").write_bytes(os.urandom(MB + number))
        rig.timer()
    before = rig.ids()
    (rig.work / "big").write_bytes(os.urandom(20 * MB))
    assert rig.timer() is None and rig.code == "store_full" and rig.ids() == before


def test_what_one_that_was_dropped_had_taken_counts_while_another_holds_it(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_bytes(os.urandom(MB))
    rig.timer()
    (rig.work / "b").write_bytes(os.urandom(3 * MB))
    rig.timer()
    for _ in range(3):
        rig.timer()
    goal = rig.goal()
    goal._drop(goal.snapshots[1])
    (rig.work / "a").unlink()
    (rig.work / "b").unlink()
    rig.timer()
    assert 4 * MB <= rig.goal()._frees("bytes") < 5 * MB


def test_nothing_is_dropped_for_room_that_the_new_snapshot_itself_takes(rig, monkeypatch):
    Small(rig, monkeypatch, 24 * MB)
    (rig.work / "a").write_text("a")
    for _ in range(4):
        rig.timer()
    before = rig.ids()
    for number in range(30):
        (rig.work / f"new{number}").write_bytes(os.urandom(MB))
    assert rig.timer() is None and rig.ids() == before


def test_dropping_stops_when_it_frees_nothing(rig, keeper_module, monkeypatch):
    (rig.work / "a").write_text("a")
    for _ in range(5):
        rig.timer()
    before, real = len(rig.ids()), os.statvfs

    def full(path):
        found = list(real(path))
        found[0:5] = 4096, 4096, 10**6, 0, 0
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "statvfs", full)
    monkeypatch.setattr(keeper_module.Goal, "_frees", lambda self, what: 10**9)
    (rig.work / "a").write_text("bb")
    assert rig.timer() is None and len(rig.ids()) == before - 1


def test_few_free_inodes_count_as_full(rig, monkeypatch):
    (rig.work / "a").write_text("a")
    real = os.statvfs

    def few(path):
        found = list(real(path))
        found[5], found[6], found[7] = 1100, 40, 40
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "statvfs", few)
    assert rig.timer() is None and rig.code == "store_full"


def test_inodes_are_made_free_by_dropping_the_oldest(rig, keeper_module, monkeypatch):
    for number in range(5):
        for name in range(100):
            (rig.work / str(name)).write_text("x" * (number + 1))
        rig.timer()
    real, start = os.statvfs, len(list(rig.store.rglob("*")))

    def few(path):
        found = list(real(path))
        left = max(0, keeper_module.RESERVE_INODES + 60 + start - len(list(rig.store.rglob("*"))))
        found[5], found[6], found[7] = 10**6, left, left
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "statvfs", few)
    before = rig.ids()
    for name in range(100):
        (rig.work / str(name)).write_text("written again")
    assert rig.timer() and before[0] not in rig.ids() and before[-1] in rig.ids()


def test_a_file_that_grows_during_the_copy_is_held_to_the_room(rig, monkeypatch, keeper_module):
    Small(rig, monkeypatch, 8 * MB)
    with open(rig.work / "a", "wb") as handle:
        handle.truncate(64 * MB)
    real = keeper_module.Copy._content

    def grow(self, source, target, size):
        (rig.work / "a").write_bytes(os.urandom(64 * MB))
        real(self, source, target, size)

    monkeypatch.setattr(keeper_module.Copy, "_content", grow)
    assert rig.timer() is None and rig.code == "store_full"
    assert rig.ids() == [] and clean(rig) and used(rig.store) < MB


def test_kept_are_48_hours_then_one_a_day_for_14_days(rig):
    (rig.work / "a").write_text("a")
    start = (rig.now_ns() // 10**9 // DAY + 1) * DAY
    moments = []
    for number in range(20 * 6):  # about every four hours for twenty days
        rig.offset = start + number * (4 * 3600 + 420) - time.time()
        rig.timer(0)
        moments.append(rig.goal().snapshots[-1]["time"])
    now = rig.now_ns() // 10**9
    last_of_day = {m // DAY: m for m in moments if now - m > 48 * 3600}
    wanted = [m for m in moments if now - m <= 48 * 3600]
    wanted += [m for m in last_of_day.values() if now - m <= 14 * DAY]
    assert [m["time"] for m in rig.goal().snapshots] == sorted(wanted)
    assert 11 + 10 <= len(wanted) <= 12 + 13


def test_what_grew_old_goes_without_a_new_snapshot_two_at_a_time(rig):
    (rig.work / "a").write_text("a")
    for _ in range(7):
        rig.timer()
    rig.offset += 20 * DAY
    for left in (5, 3, 1, 1):
        rig.goal().prune()
        assert len(rig.ids()) == left


def test_the_newest_stays_however_old_it_is(rig):
    (rig.work / "a").write_text("a")
    first = rig.timer()
    rig.offset += 100 * DAY
    goal = rig.goal()
    goal.prune()
    assert rig.ids() == [first.name]


def test_room_is_first_sought_in_the_trash(rig, monkeypatch):
    Small(rig, monkeypatch, 44 * MB, other=22 * MB)
    (rig.work / "big").write_bytes(os.urandom(5 * MB))
    made = [rig.timer().name]
    (rig.store / "trash" / "left").mkdir()
    (rig.store / "trash" / "left" / "big").write_bytes(os.urandom(14 * MB))
    (rig.work / "big").write_bytes(os.urandom(5 * MB))
    made.append(rig.timer().name)
    assert rig.ids() == made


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
    assert rig.timer() is None and rig.code == "store_full" and rig.ids() == [] and clean(rig)
    assert rig.timer()


def test_a_snapshot_whose_name_is_not_durable_is_gone(rig, keeper_module, monkeypatch):
    def fails(path):
        if path.endswith("store"):
            raise OSError(5, "input/output error")

    monkeypatch.setattr(keeper_module, "sync_folder", fails)
    assert rig.timer() is None and rig.code == "disk_error" and rig.ids() == [] and clean(rig)
    assert [path.name for path in rig.store.iterdir()] == ["trash"]


def test_a_newest_snapshot_that_cannot_be_opened_is_said_and_the_next_is_a_full_copy(rig):
    (rig.work / "a").write_text("a")
    one = rig.snapshot()
    (one / "tree").rename(one / "elsewhere")
    rig.offset += 60
    goal = rig.goal()
    two = rig.folder(goal.take("timer")["id"])
    assert (two / "tree" / "a").read_text() == "a" and rig.manifest(two)["copied"] == 1
    assert goal.unreadable == 1 and [row["id"] for row in goal.rows()] == [two.name] and one.exists()


def test_a_snapshot_that_cannot_be_read_is_said_and_left_alone(rig):
    (rig.work / "a").write_text("a")
    one, two = rig.snapshot(), rig.snapshot()
    (two / "manifest.json").write_text("{}")
    goal = rig.goal()
    assert goal.unreadable == 1 and [m["id"] for m in goal.snapshots] == [one.name]
    rig.offset += 60
    three = rig.snapshot()
    assert three.name > two.name and two.exists() and rig.goal().unreadable == 1
    with pytest.raises(rig.module.Stop, match="no_snapshot"):
        rig.restore(two, ".")


def test_what_is_half_made_is_removed(rig):
    (rig.work / "a").write_text("a")
    rig.snapshot()
    (rig.store / "new" / "tree").mkdir(parents=True)
    (rig.store / "new" / "tree" / "part").write_bytes(b"part")
    assert clean(rig) and len(rig.ids()) == 1
    rig.snapshot()


def test_folder_names_that_are_told_are_plain_and_few(rig):
    for name in ("ok-1", "two words", "été", "<b>", "x" * 65, *(f"z{n:02d}" for n in range(40))):
        (rig.work / name).mkdir()
    os.mkdir(os.fsencode(rig.work) + b"/\xff\xfe")
    rig.snapshot()
    assert rig.row()["folders"] == ["ok-1", *(f"z{n:02d}" for n in range(29))]


@not_root
def test_files_that_are_not_the_goals_own_or_are_not_there_are_not_opened(rig, keeper_module, tmp_path, monkeypatch):
    (rig.work / "a").write_text("a")
    rig.work.chmod(0)
    assert rig.timer(), "a goal may close its own folder"
    rig.work.rename(rig.place / "elsewhere")
    assert rig.timer() is None and rig.code == "work_no_access"
    os.symlink("elsewhere", rig.work)
    assert rig.timer() is None and rig.code == "work_no_access"
    rig.work.unlink()
    (rig.place / "elsewhere").rename(rig.work)
    monkeypatch.setattr(keeper_module, "own_entry", lambda st: st.st_ino != rig.work.stat().st_ino)
    assert rig.timer() is None and rig.code == "work_no_access"


# ---- restore ----------------------------------------------------------------------------------------------------


def test_restore_puts_one_folder_beside_the_live_one(rig):
    fill(rig.work)
    folder = rig.snapshot()
    want = picture(folder / "tree" / "src")
    (rig.work / "src" / "a.txt").write_text("changed")
    live = picture(rig.work)
    made = rig.restore(folder, "src")
    assert made.startswith("restored-") and made.endswith("/src")
    assert picture(rig.work / made) == want == picture(folder / "tree" / "src")
    assert {k: v for k, v in picture(rig.work).items() if not k.startswith("restored-")} == live


def test_restore_of_a_deeper_folder_and_of_everything(rig):
    fill(rig.work)
    folder = rig.snapshot()
    assert (rig.work / rig.restore(folder, "src/deep") / "run.sh").read_text() == "#!/bin/sh\n"
    rig.offset += 5
    copy = rig.work / rig.restore(folder, ".")
    assert picture(copy) == picture(folder / "tree")
    assert (copy / "a-again.txt").samefile(copy / "src" / "a.txt")
    assert not (copy / "a-again.txt").samefile(folder / "tree" / "a-again.txt")


def test_a_restored_folder_has_its_mode_and_times_as_what_is_in_it(rig):
    (rig.work / "src" / "in").mkdir(parents=True)
    for name, mode in (("src/in", 0o711), ("src", 0o750)):
        os.utime(rig.work / name, ns=(1_600_000_000_000_000_000, 1_600_000_000_123_456_789))
        (rig.work / name).chmod(mode)
    made = rig.restore(rig.snapshot(), "src")
    for name, mode in (("", 0o750), ("in", 0o711)):
        st = (rig.work / made / name).stat()
        assert (stat.S_IMODE(st.st_mode), st.st_mtime_ns) == (mode, 1_600_000_000_123_456_789)


def test_restore_makes_its_folder_new_or_not_at_all(rig):
    (rig.work / "src").mkdir()
    folder = rig.snapshot()
    (rig.work / "elsewhere").mkdir()
    (rig.work / "a").mkdir()
    os.symlink("elsewhere", rig.work / "b")
    (rig.work / "c").write_text("")
    for name in "abc":
        goal = rig.goal()
        with pytest.raises(rig.module.Stop, match="disk_error"):
            goal.restore(folder.name, "src", name)
        assert goal.made is False
    assert list((rig.work / "a").iterdir()) == [] == list((rig.work / "elsewhere").iterdir())


def test_a_folder_that_was_made_is_said_though_it_was_exchanged_at_once(rig, keeper_module, monkeypatch):
    (rig.work / "src").mkdir()
    folder = rig.snapshot()
    real = keeper_module.open_folder

    def exchanged(name, parent):
        if name == "new":
            (rig.work / "new").rename(rig.work / "away")
            os.symlink("away", rig.work / "new")
        return real(name, parent)

    monkeypatch.setattr(keeper_module, "open_folder", exchanged)
    goal = rig.goal()
    with pytest.raises(rig.module.Stop, match="disk_error"):
        goal.restore(folder.name, "src", "new")
    assert goal.made is True and list((rig.work / "away").iterdir()) == []


@pytest.mark.parametrize(
    "folder",
    ["..", "../x", "/etc", "src/../..", "src//deep", "", "src/", "./src"]
    + ["a\0b", "x" * 300, "/".join("a" * 70), "\ud800"],
    ids=lambda folder: ascii(folder)[:20],
)
def test_restore_refuses_a_folder_outside(rig, folder):
    fill(rig.work)
    taken = rig.snapshot()
    with pytest.raises(rig.module.Stop, match="bad_folder"):
        rig.restore(taken, folder)
    assert not list(rig.work.glob("restored-*"))


def test_restore_refuses_what_is_not_a_folder_of_that_snapshot(rig, tmp_path):
    fill(rig.work)
    os.symlink(tmp_path, rig.work / "way")
    taken = rig.snapshot()
    for path in ("way", "way/store", "to-a", "src/a.txt", "missing"):
        with pytest.raises(rig.module.Stop, match="not_found"):
            rig.restore(taken, path)
    with pytest.raises(rig.module.Stop, match="no_snapshot"):
        rig.restore(Path("00000009-20200101T000000Z"), "src")
    assert not list(rig.work.glob("restored-*"))


def test_a_restore_that_could_not_copy_all_says_so(rig, keeper_module, monkeypatch):
    fill(rig.work)
    folder = rig.snapshot()
    real = keeper_module.Copy._open_file

    def unreadable(self, frame, name):
        if name == "run.sh":
            raise OSError(5, "input/output error")
        return real(self, frame, name)

    monkeypatch.setattr(keeper_module.Copy, "_open_file", unreadable)
    goal = rig.goal()
    with pytest.raises(rig.module.Stop, match="unreadable"):
        goal.restore(folder.name, "src", "new")
    assert goal.made is True and (rig.work / "new" / "src" / "a.txt").read_text() == "alpha"


def test_a_restore_leaves_room_in_the_work_file_system(rig, monkeypatch):
    (rig.work / "src").mkdir()
    (rig.work / "src" / "big").write_bytes(os.urandom(4 * MB))
    folder = rig.snapshot()
    real = os.fstatvfs

    def little(fd):
        found = list(real(fd))
        found[0:5] = 4096, 4096, 10**6, 3 * MB // 4096, 3 * MB // 4096
        return os.statvfs_result(found)

    monkeypatch.setattr(os, "fstatvfs", little)
    goal = rig.goal()
    with pytest.raises(rig.module.Stop, match="no_space"):
        goal.restore(folder.name, "src", "new")
    assert goal.made is True and clean(rig)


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
    assert picture(rig.work / rig.restore(taken, ".")) == picture(taken / "tree")
    assert max(most) > 2 * 20, "the case this test is about"


def test_the_names_that_wait_in_a_restore_are_not_in_memory(rig, keeper_module, monkeypatch):
    (rig.work / "d").mkdir()
    taken = rig.snapshot()
    kinds = []
    real = keeper_module.Copy.run
    monkeypatch.setattr(
        keeper_module.Copy, "run", lambda self: (kinds.append((self.live, type(self.waiting).__name__)), real(self))[1]
    )
    rig.restore(taken, ".")
    rig.snapshot()
    assert kinds == [(False, "Index"), (True, "list")]


# ---- the keeper: which goal, when -------------------------------------------------------------------------------


class House:
    """A keeper on folders of its own, with a clock that can be moved."""

    def __init__(self, module, root: Path) -> None:
        self.module, self.root = module, root
        names = ("work", "store", "status", "requests", "boxes")
        for name in names:
            (root / name).mkdir(parents=True, exist_ok=True)
        self.config = module.Config(**{name: str(root / name) for name in names})
        self.work, self.store, self.status_folder = root / "work", root / "store", root / "status"
        self.offset = 10.0
        self.number = 0
        self.new()

    def new(self):
        """A keeper that has just been started (again)."""
        self.keeper = self.module.Keeper(self.config)
        self.keeper.now_ns = lambda: time.time_ns() + int(self.offset * 10**9)
        self.keeper.start()

    def make(self, goal="g1", goal_id=GOAL_ID.format(1)):
        """A goal's folder as the command server finishes it; returns its files."""
        place = self.work / goal
        place.mkdir(mode=0o700)
        (place / "id").write_text(goal_id + "\n")
        (place / "id").chmod(0o600)
        (place / "files").mkdir(mode=0o700)
        user, group = self.module.ids_of(goal)
        os.chown(place / "files", user, group)
        os.chown(place, self.module.ROOT, group)
        place.chmod(0o710)
        self.stamp(goal)
        return place / "files"

    def stamp(self, goal="g1", back=0):
        """As the server does before and after a command."""
        self.number += 1
        os.utime(self.work / goal, ns=(0, time.time_ns() + self.number - back * 10**9))

    def place(self, box=1, goal="g1", running=1, **more):
        (self.root / "boxes" / str(box)).mkdir(exist_ok=True)
        value = {"v": 1, "box": box, "time": self.keeper.now(), "address": None, "goal": goal, "running": running}
        (self.root / "boxes" / str(box) / "place.json").write_text(json.dumps({**value, **more}))

    def step(self, after=0.0):
        self.offset += after
        return self.keeper.step()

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
        return json.loads((self.status_folder / "status.json").read_text())

    def rows(self, goal="g1"):
        path = self.status_folder / f"snapshots-{goal}.json"
        return json.loads(path.read_text())["snapshots"] if path.exists() else []

    def snapshot(self, goal="g1"):
        found = self.ask("session_start", goal=goal)
        assert found["state"] == "done", found
        return self.folder(found["snapshot"], goal)

    def folder(self, snapshot, goal="g1"):
        return self.store / "goals" / goal / snapshot

    def state(self):
        return json.loads((self.store / "state.json").read_text())


@pytest.fixture
def house(keeper_module, tmp_path):
    return House(keeper_module, tmp_path)


@pytest.fixture
def home(house):
    """A house with one goal that has a file and nothing to be done."""
    (house.make() / "a").write_text("a")
    house.step()
    assert len(house.rows()) == 1
    return house


def test_nothing_is_ready_before_the_keeper_has_looked(house):
    house.make()
    assert house.status()["ready"] is False
    house.step()
    assert house.status()["ready"] is True and house.status()["problem"] is None


def test_a_snapshot_is_due_when_the_stamp_differs_and_at_most_every_30_minutes(home):
    home.step(1900)
    assert len(home.rows()) == 1, "no command ran"
    home.stamp()
    home.step()
    assert len(home.rows()) == 2
    home.stamp()
    home.step(1700)
    assert len(home.rows()) == 2, "not yet 30 minutes"
    home.step(150)
    assert len(home.rows()) == 3
    home.stamp(back=5000)
    home.step(1900)
    assert len(home.rows()) == 4, "another time is enough, also an earlier one"
    home.new()
    home.step(1900)
    home.step()
    assert len(home.rows()) == 4, "what was recorded outlives a start"
    assert {row["reason"] for row in home.rows()} == {"timer"}


def test_a_stamp_that_came_while_the_snapshot_was_taken_makes_the_next_one_due(home, keeper_module, monkeypatch):
    real = keeper_module.Goal.take
    home.stamp()

    def take(self, reason):
        found = real(self, reason)
        os.utime(home.work / "g1", ns=(0, time.time_ns() + 10**9))
        return found

    monkeypatch.setattr(keeper_module.Goal, "take", take)
    home.step(1900)
    monkeypatch.setattr(keeper_module.Goal, "take", real)
    assert len(home.rows()) == 2
    home.step(1900)
    assert len(home.rows()) == 3


def test_a_goal_whose_command_runs_is_due_each_time(home):
    home.place(running=1)
    home.step(1900)
    assert len(home.rows()) == 1, "the file is too old by now"
    for number in (2, 3):
        home.offset += 1900
        home.place(box=number, running=1)
        home.step()
        assert len(home.rows()) == number


@pytest.mark.parametrize(
    "more",
    [{"running": 0}, {"running": True}, {"running": -1}, {"goal": None}, {"goal": "g01"}, {"v": 2}, {"more": 1}]
    + [{"time": None}, {"goal": "g2"}],
    ids=repr,
)
def test_a_place_that_says_something_else_counts_for_nothing(home, more):
    home.offset += 1900
    home.place(**more)
    home.step()
    assert len(home.rows()) == 1


def test_a_place_that_is_a_link_or_in_another_folder_is_not_read(home):
    home.offset += 1900
    home.place()
    place = home.root / "boxes" / "1" / "place.json"
    place.rename(home.root / "elsewhere.json")
    os.symlink(home.root / "elsewhere.json", place)
    (home.root / "boxes" / "12").mkdir()
    shutil.copy(home.root / "elsewhere.json", home.root / "boxes" / "12" / "place.json")
    home.step()
    assert len(home.rows()) == 1


def test_of_two_goals_that_are_due_the_one_with_the_oldest_snapshot_is_first(house):
    for number in (3, 1, 2):
        house.make(f"g{number}", GOAL_ID.format(number))
        house.step()
        house.offset += 5
    house.offset += 1900
    for number in (1, 2, 3):
        house.stamp(f"g{number}")
    taken = []
    for _ in range(3):
        before = {goal: len(house.rows(goal)) for goal in ("g1", "g2", "g3")}
        house.step(2)
        taken += [goal for goal in before if len(house.rows(goal)) > before[goal]]
    assert taken == ["g3", "g1", "g2"]
    assert list(house.status()["goals"])[0] == "g2", "the newest is shown first"


def test_a_clock_that_was_ahead_does_not_hold_snapshots_up(house):
    (house.make() / "a").write_text("a")
    house.offset = 30 * DAY
    house.step()
    house.offset = 60.0
    house.new()
    house.stamp()
    house.step()
    house.step()
    assert len(house.rows()) == 2
    for _ in range(3):
        house.stamp()
        house.step(1900)
    assert len(house.rows()) == 5


# ---- whose folder -----------------------------------------------------------------------------------------------


def change_id(text, mode=0o600):
    def change(place):
        (place / "id").write_text(text)
        (place / "id").chmod(mode)

    return change


def id_is_a_link(place):
    (place / "id").rename(place.parent / "id")
    os.symlink(place.parent / "id", place / "id")


def is_a_link(place):
    place.rename(place.parent / "other")
    os.symlink("other", place)


def is_a_file(place):
    shutil.rmtree(place)
    place.write_text("")


@pytest.mark.parametrize(
    "change",
    [lambda place: place.chmod(0o700), lambda place: place.chmod(0o711), lambda place: (place / "id").unlink()]
    + [change_id("x\n"), change_id(GOAL_ID.format(1)), change_id(GOAL_ID.format(1) + "\n\n")]
    + [change_id(GOAL_ID.format(1).upper() + "\n"), change_id(GOAL_ID.format(1) + "\n", 0o644)]
    + [id_is_a_link, is_a_link, is_a_file],
    ids=["700", "711", "no id", "no uuid", "no end", "two ends", "upper case", "id 644", "id a link", "link", "file"],
)
def test_a_folder_that_is_not_finished_is_counted_and_not_touched(house, change):
    house.make()
    change(house.work / "g1")
    house.step()
    assert house.status()["odd"] == 1 and house.status()["goals"] == {} and house.status()["ready"] is True
    answer = house.ask("session_start")
    assert (answer["state"], answer["code"]) == ("refused", "wrong_goal")
    assert not (house.store / "goals" / "g1").exists()


def test_other_names_are_not_goals(house):
    for name in ("lost+found", "g0", "g01", "g10000", "G1", "g", "g1a", "x"):
        (house.work / name).mkdir()
    house.step()
    assert house.status()["odd"] == 0 and house.status()["goals"] == {}


def test_another_goal_of_the_same_number_gets_nothing_and_says_so(home):
    before = home.rows()
    change_id(GOAL_ID.format(2) + "\n")(home.work / "g1")
    answer = home.ask("session_start")
    assert (answer["state"], answer["code"]) == ("refused", "other_goal")
    answer = home.ask("restore", snapshot=before[0]["id"], folder=".")
    assert (answer["state"], answer["code"]) == ("refused", "other_goal")
    home.stamp()
    home.step(1900)
    row = home.status()["goals"]["g1"]
    assert row.pop("problem")["code"] == "other_goal"
    assert row == {"last": None, "snapshots": 0, "bytes": 0, "unreadable": 0} and home.rows() == []
    assert not list((home.work / "g1" / "files").glob("restored-*"))
    assert len([p for p in (home.store / "goals" / "g1").iterdir() if p.name != "trash"]) == 1
    shutil.rmtree(home.store / "goals" / "g1")
    home.snapshot()
    assert home.state()["goals"]["g1"]["id"] == GOAL_ID.format(2) and len(home.rows()) == 1


def test_the_snapshots_of_a_goal_are_not_looked_at_for_another_one(home, keeper_module, monkeypatch):
    store = home.store / "goals" / "g1"
    (store / "new").mkdir()
    (store / "trash" / "left").mkdir()
    change_id(GOAL_ID.format(2) + "\n")(home.work / "g1")
    started = home.root / "started"
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: started.touch())
    home.new()
    home.stamp()
    for _ in range(5):
        home.step(90_000)
    assert not started.exists() and (store / "new").exists() and (store / "trash" / "left").exists()
    assert home.rows() == [] and home.status()["goals"]["g1"]["problem"]["code"] == "other_goal"
    monkeypatch.undo()
    change_id(GOAL_ID.format(1) + "\n")(home.work / "g1")


def test_a_goal_that_is_itself_again_is_looked_at_again(home):
    before = home.rows()
    change_id(GOAL_ID.format(2) + "\n")(home.work / "g1")
    home.step()
    assert home.rows() == []
    change_id(GOAL_ID.format(1) + "\n")(home.work / "g1")
    home.step()
    home.step()
    assert home.rows() == before and home.status()["goals"]["g1"]["problem"] is None


def test_what_a_child_has_left_of_another_goal_is_not_deleted(home):
    trash = home.store / "goals" / "g1" / "trash"
    (trash / "left").mkdir()
    home.new()
    home.step()
    change_id(GOAL_ID.format(2) + "\n")(home.work / "g1")
    home.step()
    assert (trash / "left").exists()


def test_a_folder_of_the_store_that_no_goal_is_known_for_is_not_taken(house):
    (house.store / "goals" / "g1").mkdir(mode=0o700)
    house.make()
    assert house.ask("session_start")["code"] == "other_goal"


def test_a_folder_of_the_store_with_another_mode_is_not_used(home):
    (home.store / "goals" / "g1").chmod(0o755)
    assert home.ask("session_start")["code"] == "disk_error"
    assert home.status()["goals"]["g1"]["problem"]["code"] == "disk_error"


def test_a_goal_whose_folder_was_removed_keeps_its_snapshots(home):
    shutil.rmtree(home.work / "g1")
    home.new()
    home.step()
    home.step()
    assert home.status()["goals"]["g1"]["snapshots"] == 1 and len(home.rows()) == 1
    assert home.ask("session_start")["code"] == "wrong_goal"


# ---- parent and child -------------------------------------------------------------------------------------------


def test_the_entry_is_saved_before_the_folder_and_the_stamp_after_the_snapshot(house, keeper_module, monkeypatch):
    house.make()
    seen = []
    real = keeper_module.Keeper._child

    def child(self, goal, op, place=-1, **more):
        seen.append(house.state()["goals"])
        return real(self, goal, op, place, **more)

    monkeypatch.setattr(keeper_module.Keeper, "_child", child)
    house.snapshot()
    assert [{k: v["g1"][k] for k in ("id", "stamp")} for v in seen] == [{"id": GOAL_ID.format(1), "stamp": None}]
    assert house.state()["goals"]["g1"]["stamp"] == (house.work / "g1").stat().st_mtime_ns


def test_a_child_that_ends_costs_its_goal_only_and_is_tried_again_after_30_minutes(house, keeper_module, monkeypatch):
    (house.make("g1") / "a").write_text("a")
    (house.make("g2", GOAL_ID.format(2)) / "a").write_text("a")
    real = keeper_module.Copy.run
    monkeypatch.setattr(keeper_module.Copy, "run", lambda self: os._exit(9) if b"g1" in where(self) else real(self))
    for _ in range(4):
        house.step(1)
    goals = house.status()["goals"]
    assert goals["g1"]["problem"]["code"] == "interrupted" and goals["g1"]["snapshots"] == 0
    assert goals["g2"]["problem"] is None and goals["g2"]["snapshots"] == 1 and house.status()["ready"] is True
    monkeypatch.setattr(keeper_module.Copy, "run", real)
    house.step(1000)
    assert house.status()["goals"]["g1"]["snapshots"] == 0
    house.step(900)
    goals = house.status()["goals"]
    assert goals["g1"]["problem"] is None and goals["g1"]["snapshots"] == 1
    house.step()
    assert not list((house.store / "goals" / "g1" / "trash").iterdir())


def test_a_child_that_ends_while_it_looks_is_said_and_not_started_again_and_again(home, keeper_module, monkeypatch):
    home.new()
    started = home.root / "started"
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: (started.open("a").write("x"), os._exit(9)))
    for _ in range(4):
        home.step()
    assert started.stat().st_size == 1 and home.status()["ready"] is True
    assert home.status()["goals"]["g1"]["problem"]["code"] == "interrupted"


def where(copy):
    return os.fsencode(os.readlink(f"/proc/self/fd/{copy.source}"))


def good_result():
    row = {"id": "00000001-20260101T000000Z", "time": 1, "reason": "timer", "files": 1, "bytes": 1, "opened": 0}
    row |= {"skipped": {"pipe": 1}, "folders": ["src"], "kept": True}
    result = {"code": None, "snapshot": row["id"], "made": False, "last": 1, "count": 1, "bytes": 1}
    return result | {"unreadable": 0, "more": False, "rows": [row]}


def spoiled(**more):
    return {**good_result(), **more}


def spoiled_row(**more):
    return spoiled(rows=[{**good_result()["rows"][0], **more}])


def test_a_result_that_is_right_is_taken(keeper_module):
    assert keeper_module.read_result(good_result()) == good_result()


BAD_RESULTS = {
    "a key too many": spoiled(more_keys=1),
    "a key too few": {k: v for k, v in good_result().items() if k != "rows"},
    "a code nobody knows": spoiled(code="anything"),
    "a name that is none": spoiled(snapshot="../x"),
    "a number that is true": spoiled(count=True),
    "a number below nothing": spoiled(bytes=-1),
    "a time that is none": spoiled(last=-1),
    "more is a number": spoiled(more=1),
    "made is a number": spoiled(made=0),
    "many rows": spoiled(rows=good_result()["rows"] * 151),
    "a row that is none": spoiled(rows=[[]]),
    "a row with more": spoiled_row(x=1),
    "a row's name": spoiled_row(id="x"),
    "a row's reason": spoiled_row(reason="because"),
    "a row's number": spoiled_row(files=-1),
    "a row's true number": spoiled_row(time=True),
    "a row's kept": spoiled_row(kept=1),
    "skipped is none": spoiled_row(skipped=[]),
    "folders are none": spoiled_row(folders={"a": 1}),
    "a number for a name": spoiled_row(id=5),
    "a skipped kind": spoiled_row(skipped={"x" * 100: 1}),
    "a skipped number": spoiled_row(skipped={"pipe": "1"}),
    "many folders": spoiled_row(folders=["x"] * 31),
    "a folder's name": spoiled_row(folders=["two words"]),
    "a folder that is none": spoiled_row(folders=[1]),
}


@pytest.mark.parametrize("result", BAD_RESULTS.values(), ids=BAD_RESULTS.keys())
def test_a_result_that_is_not_one_is_none(home, keeper_module, monkeypatch, result):
    before = home.rows()
    monkeypatch.setattr(keeper_module.Keeper, "_in_child", lambda self, *args: result)
    assert home.ask("session_start")["code"] == "interrupted"
    assert home.rows() == before and home.status()["goals"]["g1"]["problem"]["code"] == "interrupted"


@pytest.mark.parametrize(
    "data",
    [b"", b"\0\0", struct.pack(">I", 2**20 + 1), struct.pack(">I", 100) + b"{}", struct.pack(">I", 2) + b"[]"]
    + [struct.pack(">I", 1) + b"{", struct.pack(">I", 12) + b'{"made":123}'],
    ids=repr,
)
def test_what_is_no_frame_ends_the_child(home, keeper_module, monkeypatch, data):
    def send(fd, value):
        os.write(fd, data)
        os.write(home.alive, b"x")
        if data:
            time.sleep(60)

    home.ended, narrow = os.pipe()
    home.alive = os.dup2(narrow, 300, inheritable=True)  # the child closes what is below 256
    os.close(narrow)
    monkeypatch.setattr(keeper_module, "send_frame", send)
    if len(data) in (2, 6):  # a frame that is cut off is seen at the end only
        monkeypatch.setattr(keeper_module, "send_frame", lambda fd, value: os.write(fd, data))
    started = time.monotonic()
    assert home.ask("session_start")["code"] == "interrupted" and time.monotonic() - started < 30
    os.close(home.alive)
    while os.read(home.ended, 1):
        pass  # The end: no child holds the other side any more.
    os.close(home.ended)


def sends(*parts, pause=0.0, then=60.0):
    """A child's answer in so many parts, and then it stays."""

    def send(fd, value):
        for part in parts:
            os.write(fd, part)
            time.sleep(pause)
        time.sleep(then)

    return send


def framed(value):
    data = json.dumps(value).encode()
    return struct.pack(">I", len(data)) + data


@pytest.mark.parametrize(
    "send",
    [sends(), sends(struct.pack(">I", 500), b"{"), sends(*[b"\0\0\1\0", *[b" "] * 200], pause=0.1)]
    + [sends(framed({"made": "x"}), framed({"made": "x"}))],
    ids=["nothing", "a part", "a little at a time", "something else"],
)
def test_a_child_has_an_end_in_time(home, keeper_module, monkeypatch, send):
    monkeypatch.setattr(keeper_module, "CHILD_SECONDS", 3)
    monkeypatch.setattr(keeper_module, "send_frame", send)
    started = time.monotonic()
    assert home.ask("session_start")["code"] == "interrupted" and time.monotonic() - started < 12
    home.make("g2", GOAL_ID.format(2))
    monkeypatch.undo()


@pytest.mark.parametrize("parts", [1, 2, 50], ids=["once", "twice", "again and again"])
def test_after_its_result_a_child_is_not_waited_for_nor_listened_to(home, keeper_module, monkeypatch, parts):
    row = {**good_result()["rows"][0], "id": home.rows()[0]["id"]}
    monkeypatch.setattr(keeper_module, "send_frame", sends(*[framed(spoiled(rows=[row]))] * parts))
    started = time.monotonic()
    assert home.ask("session_start")["state"] == "done" and time.monotonic() - started < 12


def test_a_child_that_takes_long_is_not_cut_short(home, keeper_module):
    assert keeper_module.CHILD_SECONDS == 2 * 3600


def test_a_child_holds_nothing_of_the_parent_but_its_pipes_and_the_goals_folder(home, keeper_module, monkeypatch):
    secret = os.open(home.store / "state.json", os.O_RDONLY)
    real = keeper_module.Goal.load

    def load(self):
        real(self)
        held = set()
        for fd in os.listdir("/proc/self/fd"):
            if int(fd) > 2 and os.path.lexists(f"/proc/self/fd/{fd}"):  # not the handle of this listing itself
                held.add(os.readlink(f"/proc/self/fd/{fd}").split(":")[0])
        (home.root / "held.json").write_text(json.dumps(sorted(held)))

    monkeypatch.setattr(keeper_module.Goal, "load", load)
    home.snapshot()
    os.close(secret)
    held = json.loads((home.root / "held.json").read_text())
    assert str(home.work / "g1") in held and str(home.store / "state.json") not in held
    assert all(name == "pipe" or name == str(home.work / "g1") or name.startswith("/proc/") for name in held)


def test_the_status_is_written_while_a_child_works(home, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "BEAT", 0)
    real, seen, path = home.keeper._write_status, [], home.status_folder / "status.json"

    def look():
        real()
        seen.append(home.status()["doing"])

    home.keeper._write_status = look
    take = keeper_module.Goal.take

    def slow(self, reason):
        end, times = time.monotonic() + 30, set()
        while len(times) < 3 and time.monotonic() < end:  # until it was written that often
            times.add(path.stat().st_mtime_ns)
            time.sleep(0.05)
        return take(self, reason)

    monkeypatch.setattr(keeper_module.Goal, "take", slow)
    home.snapshot()
    assert seen.count("snapshot") >= 3 and seen[-1] == "idle"


def test_a_child_becomes_the_goals_user_before_it_looks_at_anything(home, keeper_module, monkeypatch):
    done = home.root / "done"

    def note(text):
        with open(done, "a") as f:
            f.write(text + "\n")

    load, files = keeper_module.Goal.load, keeper_module.Goal._open_files
    monkeypatch.setattr(keeper_module, "become", lambda user, group: note(f"become {user} {group}"))
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: (note("load"), load(self)))
    monkeypatch.setattr(keeper_module.Goal, "_open_files", lambda self: (note("files"), files(self))[1])
    user, group = keeper_module.ids_of("g1")
    taken = home.snapshot()
    home.ask("restore", snapshot=taken.name, folder=".")
    home.new()
    home.step()
    start = [f"become {user} {group}", "load"]
    assert done.read_text().splitlines() == [*start, "files", *start, "files", *start]


class Calls:
    """The calls that change a user, as they come; ``wrong`` is what one of them answers, or raises."""

    def __init__(self, keeper_module, monkeypatch, **wrong):
        self.made = []
        answers = {"setgroups": None, "setresgid": None, "setresuid": None}
        answers |= {"getresuid": (20012,) * 3, "getresgid": (20012,) * 3, "getgroups": [], "prctl": 0, **wrong}

        def call(name):
            def made(*args):
                self.made.append((name, *args))
                answer = answers[name].pop(0) if name == "prctl" and type(answers[name]) is list else answers[name]
                if isinstance(answer, Exception):
                    raise answer
                return answer

            return made

        for name in answers:
            if name != "prctl":
                monkeypatch.setattr(os, name, call(name))
        library = type("Library", (), {"prctl": staticmethod(call("prctl"))})
        monkeypatch.setattr(keeper_module.ctypes, "CDLL", lambda *args, **more: library)
        self.become = load("box_keeper_plain").become
        del sys.modules["box_keeper_plain"]


def test_the_calls_that_change_the_user(keeper_module, monkeypatch):
    calls = Calls(keeper_module, monkeypatch)
    calls.become(20012, 20012)
    asked = [call for call in calls.made if call[0].startswith("get")]
    assert [call for call in calls.made if call not in asked] == [
        ("setgroups", []),
        ("setresgid", 20012, 20012, 20012),
        ("setresuid", 20012, 20012, 20012),
        ("prctl", 38, 1, 0, 0, 0),
        ("prctl", 1, int(signal.SIGKILL), 0, 0, 0),
    ]
    assert {call[0] for call in asked} == {"getresuid", "getresgid", "getgroups"}
    assert calls.made.index(("setresuid", 20012, 20012, 20012)) < calls.made.index(asked[0])


@pytest.mark.parametrize(
    "wrong",
    [{name: PermissionError(1, "not permitted")} for name in ("setgroups", "setresgid", "setresuid")]
    + [{"getresuid": (20012, 20012, 0)}, {"getresuid": (0, 20012, 20012)}, {"getresgid": (20012, 0, 20012)}]
    + [{"getgroups": [0]}, {"prctl": [-1, 0]}, {"prctl": [0, -1]}],
    ids=repr,
)
def test_a_user_that_is_not_changed_whole_is_an_error(keeper_module, monkeypatch, wrong):
    calls = Calls(keeper_module, monkeypatch, **wrong)
    with pytest.raises(OSError):
        calls.become(20012, 20012)


def test_a_child_that_cannot_become_the_goals_user_does_nothing(home, keeper_module, monkeypatch):
    def fails(user, group):
        raise OSError(1, "not permitted")

    done = home.root / "done"
    monkeypatch.setattr(keeper_module, "become", fails)
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: done.touch())
    assert home.ask("session_start")["code"] == "interrupted" and not done.exists()


def pipes():
    """The pipes this process holds."""
    held = set()
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            held.add(os.readlink(f"/proc/self/fd/{fd}"))
    return {name for name in held if name.startswith("pipe:")}


def test_a_child_that_cannot_be_started_leaves_nothing_open(home, monkeypatch):
    before = pipes()
    monkeypatch.setattr(os, "fork", lambda: (_ for _ in ()).throw(BlockingIOError(11, "no more processes")))
    assert home.ask("session_start")["code"] == "disk_error"
    home.new()
    assert home.step() is False, "not again at once"
    assert pipes() <= before


def test_a_child_does_not_outlive_its_parent(house, keeper_module, monkeypatch):
    r, w = os.pipe()
    monkeypatch.setattr(keeper_module, "become", lambda user, group: keeper_module.end_with_parent())
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: (os.write(wide, b"x"), time.sleep(60)))
    house.make()
    wide = os.dup2(w, 300, inheritable=True)  # the child closes what is below 256
    os.close(w)
    house.request("session_start")
    pid = os.fork()
    if pid == 0:
        try:
            house.keeper.step()
        finally:
            os._exit(1)
    assert os.read(r, 1) == b"x"
    os.close(wide)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    started = time.monotonic()
    assert os.read(r, 1) == b"" and time.monotonic() - started < 20, "nobody holds the other side any more"
    os.close(r)


# ---- requests, status and state ---------------------------------------------------------------------------------


def test_the_snapshots_of_a_goal_are_looked_through_each_day(home, keeper_module, monkeypatch):
    for _ in range(6):
        home.stamp()
        home.step(1900)
    assert len(home.rows()) == 7
    home.step(15 * DAY)
    assert len(home.rows()) == 5
    home.step(3600)
    assert len(home.rows()) == 5
    home.new()
    home.step()
    home.step()
    assert len(home.rows()) == 5, "not more often for a start"
    home.step(DAY)
    home.step()
    assert len(home.rows()) == 3
    shutil.rmtree(home.work / "g1")
    home.step(DAY)
    home.step()
    assert len(home.rows()) == 1, "also without a work folder"
    home.offset -= 10 * DAY
    home.step()
    assert len(home.rows()) == 1


def test_a_session_start_takes_one_and_names_it(home):
    answer = home.ask("session_start")
    assert (answer["state"], answer["goal"], answer["op"]) == ("done", "g1", "session_start")
    assert home.rows()[0]["id"] == answer["snapshot"] and home.rows()[0]["reason"] == "session"
    home.stamp()
    home.step(100)
    assert len(home.rows()) == 2, "the timer counts from it"


def test_restore_is_answered_with_the_new_folder_and_is_the_goals_only(home):
    files = home.work / "g1" / "files"
    (files / "src").mkdir()
    (files / "src" / "a").write_text("a")
    taken = home.snapshot()
    answer = home.ask("restore", snapshot=taken.name, folder="src", name="rest-1")
    assert answer["state"] == "done" and (files / answer["folder"] / "a").read_text() == "a"
    when = time.strftime("%Y%m%dT", time.gmtime(home.keeper.now()))
    assert answer["folder"].startswith(f"restored-{when}") and answer["folder"].endswith("Z-rest-1/src")
    assert home.ask("restore", snapshot=taken.name, folder=".", name="rest-2")["folder"].endswith("Z-rest-2")
    home.make("g2", GOAL_ID.format(2))
    assert home.ask("restore", goal="g2", snapshot=taken.name, folder="src")["code"] == "no_snapshot"
    home.snapshot("g2")
    other = "00000009-20200101T000000Z"
    for goal, snapshot in (("g2", other), ("g1", other), ("g3", taken.name)):
        answer = home.ask("restore", goal=goal, snapshot=snapshot, folder="src")
        assert (answer["state"], answer["code"]) == ("refused", "wrong_goal" if goal == "g3" else "no_snapshot")
        assert answer["folder"] is None and answer["snapshot"] is None, "nothing was made"
    assert home.ask("restore", snapshot=taken.name, folder="../x")["code"] == "bad_folder"
    assert home.status()["goals"]["g1"]["problem"] is None


def test_a_restore_that_could_not_copy_all_is_failed_and_names_its_folder(home, keeper_module, monkeypatch):
    files = home.work / "g1" / "files"
    (files / "src").mkdir()
    (files / "src" / "a").write_text("a")
    taken = home.snapshot()
    monkeypatch.setattr(keeper_module.Copy, "_open_file", lambda *args: (_ for _ in ()).throw(OSError(5, "error")))
    answer = home.ask("restore", snapshot=taken.name, folder="src")
    assert (answer["state"], answer["code"]) == ("failed", "unreadable")
    assert (files / answer["folder"]).is_dir() and home.status()["goals"]["g1"]["problem"] is None


def test_an_entry_whose_folder_of_the_store_is_gone_is_forgotten_at_a_start(home):
    home.make("g2", GOAL_ID.format(2))
    home.snapshot("g2")
    shutil.rmtree(home.store / "goals" / "g1")
    shutil.rmtree(home.work / "g1")
    home.new()
    home.step()
    assert list(home.status()["goals"]) == ["g2"] and list(home.state()["goals"]) == ["g2"]


def test_a_restored_folder_whose_name_is_not_plain_is_not_told(home):
    (home.work / "g1" / "files" / "two words").mkdir()
    taken = home.snapshot()
    answer = home.ask("restore", snapshot=taken.name, folder="two words")
    assert (answer["state"], answer["folder"]) == ("done", None)


@pytest.mark.parametrize("parent_too", [False, True], ids=["child", "parent"])
def test_a_restore_that_is_killed_names_its_folder(home, keeper_module, monkeypatch, parent_too):
    (home.work / "g1" / "files" / "src").mkdir()
    taken = home.snapshot()
    name = home.request("restore", snapshot=taken.name, folder="src")

    def run(self):
        if parent_too:
            os.kill(os.getppid(), signal.SIGKILL)
        os._exit(9)

    monkeypatch.setattr(keeper_module.Copy, "run", run)
    pid = os.fork()
    if pid == 0:
        try:
            home.keeper.step()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == (-9 if parent_too else 1)
    home.new()
    home.step()
    answer = home.answer(name)
    assert (answer["state"], answer["code"], answer["goal"]) == ("failed", "interrupted", "g1")
    assert answer["snapshot"] == taken.name
    assert (home.work / "g1" / "files" / answer["folder"]).is_dir() and answer["folder"].endswith("/src")


def base_request(house, **more):
    return {"v": 1, "id": "x", "time": house.keeper.now(), "op": "session_start", "goal": "g1", **more}


RESTORE = {"op": "restore", "snapshot": "00000001-20260101T000000Z", "folder": "src"}


@pytest.mark.parametrize(
    "data",
    [b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 4000, b'{"v":NaN}', b"9" * 4000]
    + [{"v": 2}, {"v": True}, {"v": 1.0}, {"id": "y"}, {"id": 5}, {"time": "now"}, {"time": True}, {"time": -1}]
    + [{"time": 2**70}, {"op": "delete"}, {"op": "change"}, {"op": ["change"]}, {"op": None}, {"goal": "../g2"}]
    + [{"goal": "G2"}, {"goal": "g2\n"}, {"goal": ""}, {"goal": "g0"}, {"goal": "g012"}, {"goal": "g10000"}]
    + [{"goal": None}, {"extra": 1}, {"op": "restore"}]
    + [{**RESTORE, "snapshot": "../x"}, {**RESTORE, "snapshot": 5}, {**RESTORE, "folder": 3}],
    ids=lambda d: repr(d)[:40],
)
def test_a_malformed_request_is_refused_and_said(home, data):
    home.put("x", data if isinstance(data, bytes) else json.dumps(base_request(home, **data)))
    answer = home.until_answered("x")
    assert (answer["state"], answer["code"], answer["goal"]) == ("refused", "malformed", None)
    assert len(home.rows()) == 1


def test_a_request_with_a_repeated_key_or_too_many_bytes_is_refused(home):
    good = json.dumps(base_request(home)).encode()
    for number, raw in enumerate((b'{"v":1,' + good[1:], good + b" " * 4096)):
        name = f"x{number}"
        home.put(name, raw.replace(b'"x"', b'"%s"' % name.encode()))
        assert home.until_answered(name)["code"] == "malformed"
    home.put("x", good)
    assert home.until_answered("x")["state"] == "done", "the same request without it"


def test_an_old_request_and_one_ahead_are_refused(home):
    for name, off, code in (("old", -3700, "stale"), ("early", 120, "ahead"), ("fine", -3500, None)):
        home.put(name, json.dumps(base_request(home, id=name, time=home.keeper.now() + off)))
        answer = home.until_answered(name)
        assert (answer["code"], answer["goal"]) == (code, "g1")


def test_a_request_that_is_a_link_a_pipe_or_a_folder_is_refused(home, tmp_path):
    (tmp_path / "real").write_text(json.dumps(base_request(home, id="link")))
    os.symlink(tmp_path / "real", home.root / "requests" / "link.json")
    os.mkfifo(home.root / "requests" / "pipe.json")
    (home.root / "requests" / "folder.json").mkdir()
    for name in ("link", "pipe", "folder"):
        assert home.until_answered(name)["code"] == "malformed"


def test_requests_are_served_once_and_the_oldest_file_first(home):
    for name, age in (("b", 30), ("a", 10), ("c", 20)):
        home.request("session_start", name=name)
        os.utime(home.root / "requests" / f"{name}.json", (time.time() - age,) * 2)
    for _ in range(3):
        home.step(5)
    by_time = sorted((home.answer(n)["snapshot"], n) for n in "abc")
    assert [name for _, name in by_time] == ["b", "c", "a"]
    home.new()
    home.step()
    home.step()
    assert len(home.rows()) == 4


def test_requests_go_before_a_snapshot_that_is_due(home):
    home.make("g2", GOAL_ID.format(2))
    home.ask("session_start")
    assert home.rows("g2") == []
    home.step()
    assert len(home.rows("g2")) == 1


def test_one_that_was_begun_before_a_start_is_said_to_have_ended(home):
    home.keeper._answer({"id": "cut", "op": "restore", "goal": "g1"}, "running")
    home.new()
    home.step()
    assert (home.answer("cut")["state"], home.answer("cut")["code"]) == ("failed", "interrupted")


def test_other_names_in_the_requests_folder_are_not_requests(home):
    for name in ("UPPER.json", "a b.json", ".hidden.json", "x.json.tmp", "-a.json", "a" * 70 + ".json"):
        (home.root / "requests" / name).write_text("{}")
    home.step()
    assert home.status()["answers"] == []


def test_answers_are_bounded_and_stay_while_their_file_is_there(home, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 5)
    first = home.ask("session_start", goal="g9", name="kept")
    for number in range(12):
        home.offset += 1
        name = home.request("session_start", goal="g9", name=f"n{number}")
        home.until_answered(name)
        (home.root / "requests" / f"{name}.json").unlink()
    home.step()
    assert len(home.status()["answers"]) <= 8 and home.answer("kept") == first


def listed(monkeypatch, arrange):
    """Folders are listed as ``arrange`` says."""
    real = os.scandir

    class Listing:
        def __init__(self, where):
            with real(where) as listing:
                self.entries = arrange(list(listing))

        def __enter__(self):
            return iter(self.entries)

        def __exit__(self, *error):
            pass

    monkeypatch.setattr(os, "scandir", Listing)
    return real


def test_the_oldest_of_many_requests_is_served_first_wherever_it_is_listed(house, monkeypatch):
    for number in range(257):
        name = house.request("session_start", goal="g9", name=f"n{number}")
        os.utime(house.root / "requests" / f"{name}.json", (time.time() - number,) * 2)
    real = listed(monkeypatch, lambda e: sorted(e, key=lambda entry: -entry.stat(follow_symlinks=False).st_mtime_ns))
    house.step()
    monkeypatch.setattr(os, "scandir", real)
    assert house.answer("n256")["state"] == "refused" and house.answer("n0") is None


def test_of_many_requests_in_any_order_each_is_served_once(house, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 5)
    monkeypatch.setattr(keeper_module, "MAX_ALL_ANSWERS", 500)
    chance, served = random.Random(1), []

    def shuffled(entries):
        chance.shuffle(entries)
        return entries

    real_serve = house.keeper._serve
    house.keeper._serve = lambda request: served.append(request["id"]) or real_serve(request)
    names = [house.request("session_start", goal="g9", name=f"n{number}") for number in range(400)]
    real = listed(monkeypatch, shuffled)
    for _ in range(420):
        house.step()
    monkeypatch.setattr(os, "scandir", real)
    assert sorted(served) == sorted(names)
    assert all(house.answer(name)["state"] == "refused" for name in names)
    for name in names:
        (house.root / "requests" / f"{name}.json").unlink()
    house.step()
    assert len(house.keeper.state["answers"]) <= 5


def test_no_request_is_served_while_too_many_answers_are_kept(house, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "MAX_ANSWERS", 2)
    monkeypatch.setattr(keeper_module, "MAX_ALL_ANSWERS", 6)
    names = [house.request("session_start", goal="g9", name=f"n{number}") for number in range(9)]
    for _ in range(12):
        house.step()
    assert len(house.keeper.state["answers"]) == 6
    for name in names:
        if name in house.keeper.state["answers"]:
            (house.root / "requests" / f"{name}.json").unlink()
    for _ in range(6):
        house.step()
    assert not [n for n in names if (house.root / "requests" / f"{n}.json").exists() and not house.answer(n)]


def test_an_answer_stays_when_it_cannot_be_told_whether_its_file_is_gone(tmp_path, keeper_module, monkeypatch):
    fd = os.open(tmp_path, os.O_RDONLY)
    (tmp_path / "there").touch()
    assert keeper_module.is_gone("missing", fd) is True and keeper_module.is_gone("there", fd) is False
    monkeypatch.setattr(os, "stat", lambda *args, **more: (_ for _ in ()).throw(OSError(5, "input/output error")))
    assert keeper_module.is_gone("there", fd) is False
    os.close(fd)


def test_the_files_have_exactly_the_documented_fields(home):
    fill(home.work / "g1" / "files")
    home.snapshot()
    status = home.status()
    assert set(status) == set("v time ready doing problem store odd more goals answers".split()) and status["v"] == 2
    assert set(status["store"]) == {"size", "free"}
    assert set(status["goals"]["g1"]) == set("last snapshots bytes unreadable problem".split())
    assert set(status["answers"][0]) == set("id op goal state code time snapshot folder".split())
    told = json.loads((home.status_folder / "snapshots-g1.json").read_text())
    assert set(told) == {"v", "goal", "time", "snapshots"} and (told["v"], told["goal"]) == (1, "g1")
    assert set(told["snapshots"][0]) == set("id time reason files bytes opened skipped folders kept".split())
    assert told["snapshots"][0]["folders"] == ["empty", "src"]


def test_the_status_stays_small_however_many_goals_and_answers_there_are(house, keeper_module):
    problem = {"code": "x" * 14, "since": 1790000000}
    for number in range(1, 1201):
        row = keeper_module.Known(last=1790000000 + number, count=150, bytes=10**11, unreadable=9, problem=problem)
        house.keeper.known[f"g{9000 - number}"] = row
    for number in range(200):
        name = f"{number:064d}"
        answer = {"id": name, "op": "session_start", "goal": "g9999", "code": "x" * 14}
        house.keeper._answer(answer, "refused", "x" * 14, snapshot="x" * 25, folder="x" * 200)
    house.keeper._write_status()
    status = house.status()
    assert len(status["goals"]) == 1000 and status["more"] == 200 and "g8999" not in status["goals"]
    assert (house.status_folder / "status.json").stat().st_size < 256 * 1024


def test_the_list_of_a_goal_stays_small_however_long_its_names_are(home, keeper_module, monkeypatch):
    row = {**good_result()["rows"][0], "folders": ["x" * 64] * 30, "skipped": {k: 10**9 for k in keeper_module.SKIPPED}}
    monkeypatch.setattr(keeper_module.Keeper, "_in_child", lambda self, *args: spoiled(rows=[row] * 150))
    home.ask("session_start")
    assert len(home.rows()) == 150 and (home.status_folder / "snapshots-g1.json").stat().st_size < MB


def test_the_list_of_a_goal_is_written_when_it_changes(home):
    path = home.status_folder / "snapshots-g1.json"
    path.write_text("{}")
    home.step(100)
    assert path.read_text() == "{}"
    home.snapshot()
    assert len(home.rows()) == 2
    path.unlink()
    home.new()
    home.step()
    assert len(home.rows()) == 2, "and after a start"


def test_a_list_that_could_not_be_written_is_written_later(home, keeper_module, monkeypatch):
    real, failed = failing(keeper_module, monkeypatch, lambda name, value: name == "snapshots-g1.json")
    assert home.ask("session_start")["state"] == "done" and failed and len(home.rows()) == 1
    monkeypatch.setattr(keeper_module, "write_small", real)
    home.stamp()
    home.step(1900)
    assert len(home.rows()) == 3


def test_files_are_replaced_by_a_rename(home, keeper_module, monkeypatch):
    path = home.status_folder / "status.json"
    before = path.read_bytes()
    monkeypatch.setattr(os, "rename", lambda *args, **more: (_ for _ in ()).throw(OSError(28, "no space")))
    with pytest.raises(OSError):
        keeper_module.write_small(str(path.parent), "status.json", {"v": 1})
    assert path.read_bytes() == before


def test_the_state_is_durable_and_for_root_only(home, keeper_module, monkeypatch):
    calls = recorded(keeper_module, monkeypatch)
    home.keeper._save_state()
    assert calls == [("file", ".state.json.tmp"), ("rename", "state.json"), ("folder", "store")]
    assert stat.S_IMODE((home.store / "state.json").stat().st_mode) == 0o600
    for path in (home.status_folder / "status.json", home.status_folder / "snapshots-g1.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((home.store / "goals").stat().st_mode) == 0o711
    assert stat.S_IMODE((home.store / "goals" / "g1").stat().st_mode) == 0o700


GOOD_STATE = {"v": 2, "disk": None, "goals": {"g1": {"id": GOAL_ID.format(1), "stamp": 5, "pruned": 5}}, "answers": {}}


def entry_with(**more):
    return {**GOOD_STATE["goals"]["g1"], **more}


def state_with(**more):
    return json.dumps({**GOOD_STATE, **more})


@pytest.mark.parametrize(
    "text",
    ['{"v":2}', "", None, "5", state_with(v=1), state_with(disk=5), state_with(goals=[]), state_with(answers=[])]
    + [state_with(goals={"g01": entry_with()}), state_with(goals={"g1": {"id": "x"}}), state_with(goals={"g1": 5})]
    + [state_with(goals={"g1": entry_with(id="x")}), state_with(goals={"g1": entry_with(more=1)})]
    + [state_with(goals={"g1": entry_with(stamp=-5)}), state_with(goals={"g1": entry_with(pruned=None)})]
    + [state_with(answers={"a": {"id": "b"}})]
    + [state_with(answers={"a": {"id": "a", "state": 5}})],
    ids=lambda text: repr(text)[:60],
)
def test_a_damaged_or_lost_state_stops_everything_and_says_so(home, text):
    path = home.store / "state.json"
    path.unlink() if text is None else path.write_text(text)
    home.new()
    home.request("session_start")
    home.stamp()
    home.step(3600)
    status = home.status()
    assert (status["ready"], status["problem"]["code"], status["doing"]) == (False, "state_damaged", "error")
    assert (path.read_text() if path.exists() else None) == text and len(home.rows()) == 1


def test_a_store_without_a_state_beside_goals_is_said(house, keeper_module, tmp_path):
    house.make()
    shutil.rmtree(house.store)
    house.store.mkdir()
    house.new()
    house.step()
    assert (house.status()["ready"], house.status()["problem"]["code"]) == (False, "state_damaged")
    assert not (house.store / "state.json").exists()
    house.new()
    house.step()
    assert house.status()["ready"] is False, "and not forgotten by a start"


def test_snapshots_without_a_state_are_said_also_without_a_work_folder(home):
    shutil.rmtree(home.work / "g1")
    (home.store / "state.json").unlink()
    home.new()
    home.step()
    assert (home.status()["ready"], home.status()["problem"]["code"]) == (False, "state_damaged")


def test_a_state_like_the_good_one_is_taken(home):
    (home.store / "state.json").write_text(json.dumps(GOOD_STATE))
    home.new()
    home.step()
    assert home.status()["ready"] is True


def failing(keeper_module, monkeypatch, wanted):
    """Writes of a file that ``wanted`` (name, value) is true for fail."""
    real, failed = keeper_module.write_small, []

    def fails(folder, name, value, *mode):
        if wanted(name, value):
            failed.append(name)
            raise OSError(28, "no space")
        return real(folder, name, value, *mode)

    monkeypatch.setattr(keeper_module, "write_small", fails)
    return real, failed


def test_a_state_that_cannot_be_saved_begins_nothing_and_the_status_goes_on(home, keeper_module, monkeypatch):
    name = home.request("session_start")
    real, failed = failing(keeper_module, monkeypatch, lambda name, value: name == "state.json")
    for _ in range(4):
        home.keeper.beaten = float("-inf")
        home.step(20)
        assert home.status()["time"] >= home.keeper.now() - 1 and home.status()["problem"]["code"] == "store_full"
    assert len(home.rows()) == 1 and failed
    monkeypatch.setattr(keeper_module, "write_small", real)
    assert home.until_answered(name)["state"] == "done" and home.status()["problem"] is None


def test_a_snapshot_that_was_taken_is_done_though_the_stamp_waits(home, keeper_module, monkeypatch):
    home.stamp()
    stamp = (home.work / "g1").stat().st_mtime_ns
    once = []

    def wanted(name, value):
        found = name == "state.json" and value["goals"]["g1"]["stamp"] == stamp and not once
        return found and not once.append(1)

    failing(keeper_module, monkeypatch, wanted)
    assert home.ask("session_start")["state"] == "done" and once
    home.step()
    assert home.state()["goals"]["g1"]["stamp"] == stamp


def test_the_trash_is_emptied_in_pieces_and_requests_go_first(home, keeper_module, monkeypatch):
    trash = home.store / "goals" / "g1" / "trash"
    for number in range(50):
        (trash / f"t{number}" / "in").mkdir(parents=True)
    monkeypatch.setattr(keeper_module, "CLEAN_SECONDS", 0)
    home.new()
    assert home.step() is True and len(list(trash.iterdir())) == 50, "it has looked"
    seen = []
    real = home.keeper._write_status

    def look():
        real()
        seen.append(home.status()["doing"])

    home.keeper._write_status = look
    assert home.step() is True and "cleaning" in seen
    name = home.request("session_start")
    home.step()
    assert home.answer(name)["state"] == "done", "served while there is more to delete"
    assert len(list(trash.iterdir())) >= 50
    monkeypatch.setattr(keeper_module, "CLEAN_SECONDS", 5)
    home.step()
    assert list(trash.iterdir()) == [] and home.status()["doing"] == "idle" and home.step() is False


def test_what_cannot_be_deleted_does_not_hold_up_a_start_or_a_snapshot(home, monkeypatch):
    trash = home.store / "goals" / "g1" / "trash"
    (trash / "stays").mkdir()
    for number in range(20):
        (trash / f"goes{number}").mkdir()
    real = os.rmdir

    def stays(name, **more):
        if name == "stays":
            raise OSError(5, "input/output error")
        return real(name, **more)

    monkeypatch.setattr(os, "rmdir", stays)
    home.new()
    home.step()
    assert home.step() is False and [p.name for p in trash.iterdir()] == ["stays"]
    assert home.status()["goals"]["g1"]["problem"]["code"] == "disk_error" and home.status()["ready"] is True
    home.snapshot()


def test_a_store_that_is_not_a_file_system_of_its_own_stops_everything_and_is_said(home, keeper_module, monkeypatch):
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: False)
    home.request("session_start")
    home.step(1900)
    status = home.status()
    assert (status["ready"], status["problem"]["code"], status["doing"]) == (False, "store_shared", "error")
    monkeypatch.setattr(keeper_module, "own_file_system", lambda config: True)
    home.new()
    home.step()
    assert home.status()["ready"] is True and home.status()["goals"]["g1"]["snapshots"] >= 1


def other_disk(monkeypatch, house):
    real = os.statvfs

    def seen(path):
        found = real(path)
        return os.statvfs_result([*found, found.f_fsid + (path == house.config.work)])

    monkeypatch.setattr(os, "statvfs", seen)
    return real


def test_another_work_file_system_is_noticed_and_nothing_is_done(home, monkeypatch):
    real = other_disk(monkeypatch, home)
    name = home.request("session_start")
    home.stamp()
    home.step(1900)
    assert home.status()["ready"] is False and home.status()["problem"]["code"] == "work_replaced"
    assert home.answer(name) is None and len(home.rows()) == 1
    since = home.status()["problem"]
    home.step(20)
    assert home.status()["problem"] == since
    monkeypatch.setattr(os, "statvfs", real)
    home.step()
    assert home.status()["ready"] is True and home.status()["problem"] is None
    assert home.until_answered(name)["state"] == "done"


def test_the_work_file_system_is_remembered_with_the_first_goal(house, monkeypatch):
    house.step()
    real = other_disk(monkeypatch, house)
    house.step()
    assert house.status()["ready"] is True, "no goal yet"
    house.make()
    house.step()
    monkeypatch.setattr(os, "statvfs", real)
    house.step()
    assert house.status()["problem"]["code"] == "work_replaced"
    house.new()
    house.step()
    assert house.status()["problem"]["code"] == "work_replaced", "also after a start"


def test_a_work_file_system_that_cannot_be_looked_at_is_said(home):
    home.work.rename(home.root / "elsewhere")
    home.step()
    assert home.status()["ready"] is False and home.status()["problem"]["code"] == "work_no_access"
    (home.root / "elsewhere").rename(home.work)
    home.step()
    assert home.status()["ready"] is True


def test_the_patterns(keeper_module):
    assert keeper_module.ID.pattern == "[a-z0-9][a-z0-9-]{0,63}"
    assert keeper_module.GOAL.pattern == "g[1-9][0-9]{0,3}"
    assert keeper_module.GOAL_ID.pattern == "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    module = load("box_keeper_plain")
    assert module.ids_of("g12") == (20012, 20012) and module.ROOT == 0
    del sys.modules["box_keeper_plain"]


def test_folders_come_from_the_environment(keeper_module):
    assert keeper_module.Config.from_env({}) == keeper_module.Config()
    assert keeper_module.Config().boxes == "/boxes"
    made = keeper_module.Config.from_env({"KEEPER_BOXES": "/x", "KEEPER_WORK": ""})
    assert (made.boxes, made.work) == ("/x", "/work")


# ---- the program ------------------------------------------------------------------------------------------------


def program(tmp_path, own=True):
    """The program as a process; with ``own`` its store counts as a file system of its own. One user for all."""
    folders = {name: tmp_path / name for name in ("work", "store", "status", "requests", "boxes")}
    for path in folders.values():
        path.mkdir(exist_ok=True)
    code = (
        "import importlib.util, os, sys\n"
        f"spec = importlib.util.spec_from_file_location('keeper', {str(SOURCE)!r})\n"
        "k = sys.modules['keeper'] = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(k)\n"
        + ("k.own_file_system = lambda config: True\n" if own else "")
        + "k.ROOT, k.become = os.geteuid(), lambda user, group: None\n"
        "k.ids_of = lambda goal: (os.geteuid(), os.getegid())\n"
        "sys.exit(k.main())\n"
    )
    env = {f"KEEPER_{name.upper()}": str(path) for name, path in folders.items()}
    return subprocess.Popen([sys.executable, "-I", "-c", code], env=env, stderr=subprocess.PIPE, text=True)


def ended(process):
    """The exit code and what it said."""
    said = process.communicate(timeout=30)[1]
    return process.returncode, said


def told(tmp_path):
    status = json.loads((tmp_path / "status" / "status.json").read_text())
    return status["ready"], status["problem"]["code"], status["doing"]


def test_the_program_serves_requests_is_alone_on_its_store_and_goes_on_after_a_kill(tmp_path, keeper_module):
    house = House(keeper_module, tmp_path)

    def ask(name, op):
        value = {"v": 1, "id": name, "time": int(time.time()), "goal": "g1", "op": op}
        house.put(name, json.dumps(value))
        for _ in range(1200):
            time.sleep(0.1)
            answer = house.answer(name)
            if answer and answer["state"] != "running":
                return answer
        raise AssertionError(name)

    process = program(tmp_path)
    try:
        (house.make() / "a").write_text("a")
        assert ask("one", "session_start")["state"] == "done"
        assert ended(program(tmp_path)) == (2, "keeper: another keeper has this store\n")
        process.send_signal(signal.SIGKILL)
        ended(process)
        process = program(tmp_path)
        assert ask("two", "session_start")["state"] == "done" and len(house.rows()) == 2
    finally:
        process.kill()
        ended(process)


def test_the_program_says_that_its_store_is_shared_and_ends(tmp_path):
    assert ended(program(tmp_path, own=False)) == (1, "keeper: store_shared\n")
    assert told(tmp_path) == (False, "store_shared", "error")
    assert list((tmp_path / "store").iterdir()) == [], "nothing is made in such a folder"


def test_the_status_folder_is_for_its_owner_only_also_one_that_was_there(house, tmp_path):
    house.status_folder.chmod(0o755)
    (house.status_folder / ".status.json.tmp").write_text("left")
    (house.status_folder / ".status.json.tmp").chmod(0o644)
    house.keeper.take_status_folder()
    house.step()
    assert stat.S_IMODE(house.status_folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((house.status_folder / "status.json").stat().st_mode) == 0o600


@pytest.mark.parametrize("own", [True, False], ids=["serves", "ends"])
def test_the_program_takes_its_status_folder_first(tmp_path, own):
    (tmp_path / "status").mkdir(mode=0o755)
    process = program(tmp_path, own)
    try:
        for _ in range(1200):
            if (tmp_path / "status" / "status.json").exists():
                break
            time.sleep(0.1)
    finally:
        process.kill()
        ended(process)
    assert stat.S_IMODE((tmp_path / "status").stat().st_mode) == 0o700


def test_a_status_folder_that_is_a_link_is_not_followed(house, tmp_path):
    other = tmp_path / "other"
    other.mkdir(mode=0o755)
    house.status_folder.rename(tmp_path / "away")
    os.symlink("other", house.status_folder)
    with pytest.raises(OSError):
        house.keeper.take_status_folder()
    assert stat.S_IMODE(other.stat().st_mode) == 0o755
    house.status_folder.unlink()
    (tmp_path / "away").rename(house.status_folder)


@not_root
def test_the_program_says_that_its_store_cannot_be_written_and_ends(tmp_path):
    (tmp_path / "store").mkdir(mode=0o555)
    code, said = ended(program(tmp_path))
    assert code == 1 and len(said.splitlines()) == 2 and said.endswith("keeper: disk_error\n")
    assert told(tmp_path) == (False, "disk_error", "error")


def test_the_program_ends_in_words_when_its_status_folder_cannot_be_used(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    os.symlink("elsewhere", tmp_path / "status")
    (tmp_path / "elsewhere").chmod(0o555)
    code, said = ended(program(tmp_path))
    assert code == 1 and "Traceback" not in said and said.endswith("keeper: disk_error\n")


def test_what_is_a_file_system_of_its_own_is_told_by_device_numbers(tmp_path):
    plain = load("box_keeper_plain")
    here = str(tmp_path)
    assert plain.own_file_system(plain.Config(work=here, store=here, status=here)) is False
    assert plain.own_file_system(plain.Config(work=here, store="/proc", status=here)) is True
    assert plain.own_file_system(plain.Config(work="/proc", store="/proc", status=here)) is False
    assert plain.own_file_system(plain.Config(work=here, store="/proc", status=here + "/missing")) is False
    del sys.modules["box_keeper_plain"]


# ---- the users ----------------------------------------------------------------------------------------------------


@pytest.fixture
def users(keeper_module):
    """A house of root's where every goal has its own user. The folders above it may be walked through."""
    root = Path(tempfile.mkdtemp(prefix="keeper-", dir="/tmp"))
    root.chmod(0o711)
    old = os.umask(0o022)
    house = House(keeper_module, root)
    house.work.chmod(0o711)
    house.store.chmod(0o711)
    yield house
    os.umask(old)
    shutil.rmtree(root, ignore_errors=True)


def as_user(number, what):
    """``what`` done by a goal's user in a process of its own: what it returns, or the name of what it raised."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setresgid(number, number, number)
            os.setresuid(number, number, number)
            try:
                found = what()
            except OSError as error:
                found = type(error).__name__
            os.write(w, json.dumps(found).encode())
        finally:
            os._exit(0)
    os.close(w)
    with os.fdopen(r, "rb") as f:
        found = json.loads(f.read())
    os.waitpid(pid, 0)
    return found


@as_root
def test_a_child_is_the_goals_user_and_nothing_else(users, keeper_module, monkeypatch):
    users.make("g12")
    real = keeper_module.Goal.load

    def load(self):
        real(self)
        text = Path("/proc/self/status").read_text()
        lines = dict(line.split(":\t", 1) for line in text.splitlines() if ":\t" in line)
        told = {k: lines[k].split() for k in ("Uid", "Gid", "Groups", "CapEff", "CapPrm", "NoNewPrivs")}
        Path(self.store, "trash", "told.json").write_text(json.dumps(told))
        os.chmod(Path(self.store, "trash", "told.json"), 0o644)

    monkeypatch.setattr(keeper_module.Goal, "load", load)
    assert users.ask("session_start", goal="g12")["state"] == "done"
    path = users.store / "goals" / "g12" / "trash" / "told.json"
    told = json.loads(as_user(20012, lambda: path.read_text()))
    assert told["Uid"] == ["20012"] * 4 and told["Gid"] == ["20012"] * 4 and told["Groups"] == []
    assert set("".join(told["CapEff"] + told["CapPrm"])) == {"0"} and told["NoNewPrivs"] == ["1"]


@as_root
def test_each_goal_has_its_own_store_that_no_other_goal_and_not_root_reads(users):
    for number in (12, 13):
        files = users.make(f"g{number}", GOAL_ID.format(number % 10))
        as_user(20000 + number, lambda: (files / "a").write_text(f"of g{number}"))
        as_user(20000 + number, lambda: os.chmod(files, 0o777))
    taken = {number: users.snapshot(f"g{number}") for number in (12, 13)}
    copy = taken[12] / "tree" / "a"
    assert as_user(20012, lambda: copy.read_text()) == "of g12"
    assert as_user(20013, lambda: copy.read_text()) == "PermissionError"
    assert as_user(20013, lambda: os.listdir(users.store / "goals" / "g12")) == "PermissionError"
    assert as_user(20013, lambda: (users.work / "g12" / "files" / "a").read_text()) == "PermissionError"
    assert as_user(20013, lambda: os.listdir(users.store / "goals")) == "PermissionError"
    assert as_user(20012, lambda: (users.store / "state.json").read_text()) == "PermissionError"
    st = (users.store / "goals" / "g12").stat()
    assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (20012, 20012, 0o700)
    if not os.access(copy, os.R_OK):  # without the right to read everything, as in its container
        with pytest.raises(PermissionError):
            copy.read_text()


@as_root
def test_what_the_keeper_tells_is_for_root_only(users):
    users.make("g12")
    users.snapshot("g12")
    users.status_folder.chmod(0o755)
    for name in ("status.json", "snapshots-g12.json"):
        path = users.status_folder / name
        assert as_user(20012, lambda: path.read_text()) == "PermissionError" and json.loads(path.read_text())


@as_root
def test_a_status_folder_of_another_user_becomes_roots(users):
    users.make("g12")
    for name, text in (("status.json", "{}"), (".status.json.tmp", "left"), ("snapshots-g12.json", "{}")):
        (users.status_folder / name).write_text(text)
        (users.status_folder / name).chmod(0o644)
        os.chown(users.status_folder / name, 2000, 2000)
    users.status_folder.chmod(0o755)
    os.chown(users.status_folder, 2000, 2000)
    users.keeper.take_status_folder()
    st = users.status_folder.stat()
    assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 0, 0o700)
    users.snapshot("g12")
    for name in ("status.json", "snapshots-g12.json"):
        st = (users.status_folder / name).stat()
        assert (st.st_uid, stat.S_IMODE(st.st_mode)) == (0, 0o600)
    assert as_user(2000, lambda: os.listdir(users.status_folder)) == "PermissionError"


@as_root
def test_what_is_restored_is_the_goals(users):
    files = users.make("g12")
    as_user(20012, lambda: (os.mkdir(files / "src"), (files / "src" / "a").write_text("a")) and None)
    taken = users.snapshot("g12")
    answer = users.ask("restore", goal="g12", snapshot=taken.name, folder="src")
    assert answer["state"] == "done"
    path = files / answer["folder"] / "a"
    assert as_user(20012, lambda: [path.read_text(), path.stat().st_uid, path.stat().st_gid]) == ["a", 20012, 20012]


@as_root
def test_the_parent_opens_nothing_that_a_command_can_write(users, monkeypatch):
    files = users.make("g12")
    as_user(20012, lambda: (os.chmod(files, 0o777), os.symlink("/etc", files / "way")) and None)
    me, opened = os.getpid(), []
    real_open, real_scandir, real_stat = os.open, os.scandir, os.stat

    def note(path, dir_fd=None):
        if os.getpid() == me:
            parent = os.readlink(f"/proc/self/fd/{dir_fd}") if dir_fd is not None else ""
            name = os.readlink(f"/proc/self/fd/{path}") if type(path) is int else str(path)
            opened.append(os.path.join(parent, name))

    monkeypatch.setattr(os, "open", lambda path, *a, **k: (note(path, k.get("dir_fd")), real_open(path, *a, **k))[1])
    monkeypatch.setattr(os, "scandir", lambda path=".": (note(path), real_scandir(path))[1])
    monkeypatch.setattr(os, "stat", lambda path, *a, **k: (note(path, k.get("dir_fd")), real_stat(path, *a, **k))[1])
    taken = users.snapshot("g12")
    users.ask("restore", goal="g12", snapshot=taken.name, folder=".")
    users.stamp("g12")
    users.step(1900)
    monkeypatch.undo()
    assert str(users.work / "g12" / "id") in opened, "the record works"
    assert not [path for path in opened if "/files" in path or "/goals/g12/" in path]


@as_root
def test_a_store_folder_that_was_made_and_not_yet_given_is_given(users, keeper_module, monkeypatch):
    users.make("g12")
    real = os.chown
    monkeypatch.setattr(os, "chown", lambda *args, **more: (_ for _ in ()).throw(OSError(5, "input/output error")))
    assert users.ask("session_start", goal="g12")["state"] == "refused"
    monkeypatch.setattr(os, "chown", real)
    assert (users.store / "goals" / "g12").stat().st_uid == 0
    users.snapshot("g12")


@as_root
def test_a_folder_of_another_group_or_user_is_not_a_goals(users):
    users.make("g12")
    for owner, group in ((0, 0), (0, 20013), (20012, 20012)):
        os.chown(users.work / "g12", owner, group)
        users.step()
        assert users.status()["odd"] == 1 and users.ask("session_start", goal="g12")["code"] == "wrong_goal"
    os.chown(users.work / "g12", 0, 20012)
    files = users.work / "g12" / "files"
    os.chown(files, 20013, 20013)
    answer = users.ask("session_start", goal="g12")
    assert (answer["state"], answer["code"]) == ("refused", "work_no_access")


@as_root
def test_a_child_that_does_not_end_is_ended(users, keeper_module, monkeypatch):
    users.make("g12")
    monkeypatch.setattr(keeper_module, "send_frame", lambda fd, value: (os.write(fd, b"\xff" * 4), time.sleep(60)))
    started = time.monotonic()
    assert users.ask("session_start", goal="g12")["code"] == "interrupted" and time.monotonic() - started < 10


@as_root
def test_a_goals_child_ends_with_the_keeper(users, keeper_module, monkeypatch):
    users.make("g12")
    r, w = os.pipe()
    wide = os.dup2(w, 300, inheritable=True)
    os.close(w)
    monkeypatch.setattr(keeper_module.Goal, "load", lambda self: (os.write(wide, b"x"), time.sleep(60)))
    users.request("session_start", goal="g12")
    pid = os.fork()
    if pid == 0:
        try:
            users.keeper.step()
        finally:
            os._exit(1)
    assert os.read(r, 1) == b"x"
    os.close(wide)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    started = time.monotonic()
    assert os.read(r, 1) == b"" and time.monotonic() - started < 20
    os.close(r)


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


def crashing(keeper_module, at, what) -> bool:
    """``what`` in a process that ends before its ``at``-th writing call; False when it came to its end."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            keeper_module.os = CrashingOs(at)
            what()
            code = 0
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 9), code
    return code == 9


@pytest.mark.parametrize("op", ["take", "restore"])
def test_a_child_that_ends_at_any_writing_call_loses_nothing(keeper_module, tmp_path, monkeypatch, op):
    monkeypatch.setattr(keeper_module, "KEEP_ALL", 100)
    os.umask(0)
    base = Rig(keeper_module, tmp_path / "base")
    fill(base.work)
    for _ in range(4):  # with old ones that the next snapshot drops
        base.timer()
    live, kept = picture(base.work), base.ids()
    trees = {name: picture(base.folder(name) / "tree") for name in kept}

    def one(at: int) -> bool:
        root = tmp_path / "run"
        subprocess.run(["cp", "-a", str(tmp_path / "base"), str(root)], check=True)
        rig = Rig(keeper_module, root)
        rig.offset = base.offset + 100
        work = (lambda: rig.goal().take("timer")) if op == "take" else (lambda: rig.restore(rig.folder(kept[0]), "src"))
        crashed = crashing(keeper_module, at, work)
        goal = rig.goal()
        assert goal.unreadable == 0 and clean(rig), at
        assert {k: v for k, v in picture(rig.work).items() if not k.startswith("restored-")} == live, at
        for snapshot in rig.ids():
            assert picture(rig.folder(snapshot) / "tree") == trees.get(snapshot, live), at
        assert set(kept) - set(rig.ids()) <= set(kept[:2] if op == "take" else []), at
        rig.snapshot()
        open_up(root)
        shutil.rmtree(root)
        return crashed

    at = 1
    while one(at):
        at += 1
    assert at > {"take": 40, "restore": 25}[op]


@pytest.mark.parametrize("first", [True, False], ids=["first snapshot", "later one"])
def test_a_keeper_that_ends_at_any_writing_call_is_whole_after_a_start(keeper_module, tmp_path, monkeypatch, first):
    """The parent ends; its child, if there is one, comes to its end."""
    real = os
    monkeypatch.setattr(keeper_module, "become", lambda user, group: setattr(keeper_module, "os", real))
    base = House(keeper_module, tmp_path / "base")
    fill(base.make())
    if not first:
        base.snapshot()
        base.stamp()
    live = picture(base.work / "g1" / "files")

    def one(at: int) -> bool:
        root = tmp_path / "run"
        subprocess.run(["cp", "-a", str(tmp_path / "base"), str(root)], check=True)
        house = House(keeper_module, root)
        house.offset = base.offset + 100
        name = house.request("session_start", name="crash")
        crashed = crashing(keeper_module, at, lambda: house.until_answered(name))
        house.new()
        answer = house.until_answered(name)
        assert answer["state"] == "done" or (crashed and answer["code"] == "interrupted"), (at, answer)
        status = house.status()
        assert status["ready"] is True and status["problem"] is None, at
        for row in house.rows():
            assert picture(house.folder(row["id"]) / "tree") == live, at
        assert picture(house.work / "g1" / "files") == live, at
        house.offset += 1900
        house.stamp()
        before = len(house.rows())
        house.step()
        house.step()
        assert len(house.rows()) > before or not first, at
        open_up(root)
        shutil.rmtree(root)
        return crashed

    at = 1
    while one(at):
        at += 1
    assert at > 10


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
    size = shutil.disk_usage(small).free // 5
    made = []
    for _ in range(8):
        (rig.work / "a").write_bytes(os.urandom(size))
        made.append(rig.timer().name)
    assert 2 <= len(rig.ids()) <= 4 and rig.ids() == made[-len(rig.ids()) :]
    with open(small / "trash" / "filler", "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
    filler = small.parent / f"{small.name}-filler"
    with open(filler, "wb") as handle:
        try:
            while True:
                handle.write(os.urandom(65536))
                handle.flush()
        except OSError:
            pass
    (rig.work / "a").write_bytes(os.urandom(size))
    before = rig.ids()
    for _ in range(3):
        assert rig.timer() is None and rig.code == "store_full"
    assert rig.ids()[-1] == before[-1] and clean(rig)
    filler.unlink()
    assert rig.timer() and (rig.folder(rig.ids()[-1]) / "tree" / "a").stat().st_size == size


def test_a_work_file_system_that_is_full(keeper_module, tmp_path, small, real_calls):
    os.umask(0)
    rig = Rig(keeper_module, tmp_path, work=small)
    (rig.work / "a").mkdir()
    (rig.work / "a" / "big").write_bytes(os.urandom(shutil.disk_usage(small).free * 2 // 3))
    folder = rig.snapshot()
    goal = rig.goal()
    with pytest.raises(rig.module.Stop, match="no_space"):
        goal.restore(folder.name, "a", "new")
    assert goal.made is True and shutil.disk_usage(small).free >= MB // 2
    shutil.rmtree(rig.work / "new")
    (rig.work / "a" / "big").unlink()
    rig.restore(folder, "a")


def test_a_tree_of_200000_files(keeper_module, tmp_path, real_calls):
    if os.environ.get("BOX_KEEPER_BIG") != "1":
        pytest.skip("BOX_KEEPER_BIG is not 1")
    os.umask(0)
    rig = Rig(keeper_module, tmp_path)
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
    timed("restore", lambda: rig.restore(taken, "."))
    goal = rig.goal()
    goal._drop(goal.snapshots[0])
    timed("drop", goal.clean)
    assert clean(rig)
    grown = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) // 1024
    print(times, "seconds;", grown, "MB grown")
    assert grown < 100 and all(value < 240 for value in times.values())
