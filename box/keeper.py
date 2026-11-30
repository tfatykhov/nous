"""The keeper of the work sandbox: snapshots of the work folder, and restore.

One file, standard library only, Linux only. It runs as the user that owns the work folder, without a network. It
mounts the work folder, its store (a file system of its own, whose size is the store's limit), its status folder, the
requests folder (read only) and the status folder of the command server (read only).

Every file below is JSON in UTF-8 with exactly the keys shown, without floats, NaN or repeated keys, written under a
temporary name and renamed. Times are whole seconds since 1970 (UTC). A goal id and a request id match
``[a-z0-9][a-z0-9-]{0,63}``.

``goal.json`` in the status folder: whose files the work folder holds
    ``{"v": 1, "goal": "g12", "state": "ready", "time": 1790000000}``. ``state`` is ``ready``, ``none`` (no goal was
    picked) or ``error`` (the keeper cannot tell); a reader must also know ``changing``. ``goal`` is null in all but
    ``ready``. A command may run only when ``state`` is ``ready`` and ``goal`` is the request's. ``time`` is when this
    state began: it is not a heartbeat.

``activity.json`` in the command server's status folder: written by the server, read here
    ``{"v": 1, "time": 1790000000, "running": 0, "last": null, "goal": null}``: when it was written (at least every 60
    seconds), the commands now, when a command last started or ended, and the goal the server last read as ready.

Requests: one file ``<id>.json`` each in the requests folder, at most 4096 bytes
    ``{"v": 1, "id": "r1", "time": 1790000000, "op": "change", "goal": "g12"}``, and for ``restore`` also
    ``snapshot`` and ``folder``. ``id`` is the file's name and is never used twice; the app deletes the file after it
    has read the answer. They are served one at a time, oldest file first. One that is older than 60 minutes
    (``stale``) or more than a minute ahead (``ahead``) when its turn comes is refused.

    * ``change``: make ``goal`` the goal of the work folder. Only the first goal can be picked: another one is refused
      with ``goal_fixed``.
    * ``session_start``: take a snapshot now. The answer names it.
    * ``restore``: copy one folder of a snapshot into a new folder ``restored-<time>/<last part of the folder>`` of
      the work folder. ``folder`` is a path below the work folder, or ``.`` for all of it. The answer names the new
      folder, also when it is only partly filled (``failed``). Nothing that exists is changed.

``status.json`` in the status folder, at most 1 MB, written at least every 30 seconds
    * ``v``, ``time``, ``goal`` (or null), ``doing``: ``idle``, ``snapshot``, ``restore``, ``cleaning`` (what was
      dropped is being deleted; requests go first) or ``error``.
    * ``problem``: null, or ``{"code", "since"}``: why there is no new snapshot, or nothing is done at all.
    * ``activity``: ``ok``, ``old`` (10 minutes), ``missing`` or ``bad``: the state of ``activity.json``.
    * ``store``: ``{"size", "free"}`` in bytes. ``unreadable``: snapshots in the store that cannot be read.
    * ``snapshots``: newest first, at most 150: ``{"id", "time", "reason", "files", "bytes", "opened", "skipped",
      "folders", "kept"}``. ``reason``: ``timer`` or ``session``. ``opened``: folders and files whose owner had no
      right to read them and was given it. ``skipped``: a count for each kind that is not in the snapshot: ``pipe``,
      ``socket``, ``device``, ``cache``, ``not_ours``, ``unreadable``, ``gone``, ``too_deep``, ``too_many``.
      ``folders``: at most 30 folder names at the top (letters, digits and ``._-`` only). ``kept``: never dropped.
    * ``answers``: ``{"id", "op", "state", "code", "time", "snapshot", "folder"}``, ``state`` is ``running``,
      ``done``, ``refused`` (nothing was made) or ``failed`` (it was begun). ``op`` is null when the request could not
      be read. ``folder`` ends in a name that a command chose. An answer stays as long as its request file.
      While there are 600 answers no request is served.
    * Codes: ``malformed``, ``stale``, ``ahead``, ``wrong_goal``, ``goal_fixed``, ``work_not_empty``,
      ``work_no_access``, ``work_replaced`` (another file system is there), ``store_shared`` (the store is not a file
      system of its own), ``store_full``, ``no_space`` (the work folder), ``no_snapshot``, ``bad_folder``,
      ``not_found``, ``unreadable``, ``too_large``, ``interrupted``, ``disk_error``, ``state_damaged``.

Snapshots are taken every 30 minutes when commands ran since the last one, or when ``activity.json`` is not ``ok``. A
file is a hard link to the previous snapshot when inode, size and ctime are the same and the ctime is at least 2
seconds older than the start of the snapshot that copied it. Everything else is copied: each inode once, holes kept,
links as links. Times are kept; modes too, except that the owner may always read. Extended attributes are not kept,
``.home/.cache`` is left out. Snapshots are numbered, and the number says which is newer.

Kept: the last 48 hours, then the newest of each day for 14 days; always the newest, and the newest 2 of reason
``session``. Each new snapshot drops at most two by age. When the store is full the oldest others go, one by one, as
long as that can help.

Environment: ``KEEPER_WORK``, ``KEEPER_STORE``, ``KEEPER_STATUS``, ``KEEPER_REQUESTS``, ``KEEPER_BOX_STATUS`` (folders;
``/work``, ``/store``, ``/status``, ``/conf/keeper``, ``/box-status``). The file system of the work folder is
remembered; after it was replaced on purpose, set ``disk`` in the store's ``state.json`` to null, keeper stopped.
"""

from __future__ import annotations

import bisect
import contextlib
import ctypes
import errno
import fcntl
import json
import os
import re
import resource
import sqlite3
import stat
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

MB = 1024 * 1024
BLOCK = 4096
SETTLE_NS = 2 * 10**9
INTERVAL = 30 * 60
BEAT = 15
KEEP_ALL = 48 * 3600
KEEP_DAYS = 14 * 86400
KEEP_SESSIONS = 2
DROP_BY_AGE = 2
ACTIVITY_OLD = 600
STALE = 3600
AHEAD = 60
RESERVE = 256 * MB  # stays free in the store (its index, its state) and in the work folder (commands)
RESERVE_INODES = 1000
BATCH = 10_000
MAX_ENTRIES = 3_000_000
MAX_PENDING = 20_000  # folder names of a snapshot that wait in memory; a restore's wait in its index
CLEAN_SECONDS = 5
MAX_PATH = 4095
MAX_SMALL = 4096
MAX_ANSWERS = 100  # whose files are gone
MAX_ALL_ANSWERS = 600  # then no request is served until files are deleted
CACHE = b".home/.cache"

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SNAPSHOT = re.compile(r"[0-9]{8}-[0-9]{8}T[0-9]{6}Z")
SHOWN_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
OPS: dict[str, frozenset[str]] = {
    "change": frozenset(),
    "session_start": frozenset(),
    "restore": frozenset({"snapshot", "folder"}),
}


class Bad(ValueError):
    """A file that is not what its format says."""


class Stop(Exception):
    """An operation that ends with a code of the status file."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ---- files with a format ----------------------------------------------------------------------------------------


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise Bad("repeated key")
    return found


def _no_number(text: str) -> Any:
    raise Bad("not a whole number")


def parse_json(data: bytes, keys: set[str] | None = None) -> dict[str, Any]:
    """One JSON object: UTF-8, no repeated key, no float, no NaN; with ``keys``, exactly these and version 1."""
    try:
        value = json.loads(data.decode(), object_pairs_hook=_pairs, parse_float=_no_number, parse_constant=_no_number)
    except (ValueError, RecursionError) as error:
        raise Bad(type(error).__name__) from None
    if not isinstance(value, dict):
        raise Bad("not an object")
    if keys is not None and (value.keys() != keys or type(value["v"]) is not int or value["v"] != 1):
        raise Bad("keys")
    return value


def whole(value: Any) -> bool:
    """A whole number from 0 up to 2**62; True and False are not numbers."""
    return type(value) is int and 0 <= value < 2**62


def is_id(value: Any) -> bool:
    return type(value) is str and ID.fullmatch(value) is not None


def read_small(name: str, limit: int = MAX_SMALL, dir_fd: int | None = None) -> bytes:
    """The bytes of a plain file of at most ``limit`` bytes, not through a link and without waiting."""
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Bad("not a plain file")
        data = b""
        while part := os.read(fd, limit + 1 - len(data)):
            data += part
        if len(data) > limit:
            raise Bad("too long")
        return data
    finally:
        os.close(fd)


def is_gone(name: str, dir_fd: int) -> bool:
    """True when there is no such name; not when it cannot be told."""
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def write_small(folder: str, name: str, value: dict[str, Any]) -> None:
    """Replace a file: a temporary name in the same folder, made durable, then a rename."""
    temporary = os.path.join(folder, f".{name}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        write_all(fd, json.dumps(value, separators=(",", ":")).encode(), 0)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.rename(temporary, os.path.join(folder, name))
    sync_folder(folder)


def write_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    while view:
        done = os.pwrite(fd, view, offset)
        view, offset = view[done:], offset + done


def sync_folder(path: str) -> None:
    """Make the names in a folder durable."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_disk(fd: int) -> None:
    """Write out the whole file system of an open folder and report a write error."""
    if ctypes.CDLL(None, use_errno=True).syncfs(fd) != 0:
        raise OSError(ctypes.get_errno(), "syncfs")


def code_of(error: Exception, full: str) -> str:
    """The code of a call that failed; ``full`` when the disk is. A database of ours fails when it cannot grow."""
    if isinstance(error, Stop):
        return error.code
    if isinstance(error, sqlite3.Error) or getattr(error, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
        return full
    return "disk_error"


# ---- trees ------------------------------------------------------------------------------------------------------


def kind_of(mode: int) -> str:
    for kind, test in (("dir", stat.S_ISDIR), ("file", stat.S_ISREG), ("link", stat.S_ISLNK), ("pipe", stat.S_ISFIFO)):
        if test(mode):
            return kind
    return "socket" if stat.S_ISSOCK(mode) else "device"


def key(inode: int) -> int:
    """An inode number as sqlite holds it (signed, 64 bits)."""
    return inode - 2**64 if inode >= 2**63 else inode


def own_entry(st: os.stat_result) -> bool:
    return st.st_uid == os.geteuid()


def depth_limit() -> int:
    """How many folders deep a walk may go: a few open folders a level."""
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    return max(32, min((soft - 64) // 3, 2100))


def raise_open_files() -> None:
    """Allow as many open files as a walk of the deepest path needs, where the hard limit lets us."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = 8192 if hard == resource.RLIM_INFINITY else min(8192, hard)
    if soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))


def give_owner(name: str, parent: int | None, bits: int) -> bool:
    """Give the owner of a folder or file of ours the rights in ``bits``; not through a link."""
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if not own_entry(st) or kind_of(st.st_mode) not in ("file", "dir") or mode & bits == bits:
            return False
        os.chmod(f"/proc/self/fd/{fd}", mode | bits)
        return True
    finally:
        os.close(fd)


def open_folder(name: str, parent: int) -> int:
    """Open a folder by handle, not through a link."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)


def open_below(root: int, parts: list[str]) -> int:
    """Open a folder below ``root`` part by part, never through a link."""
    fd = os.dup(root)
    try:
        for part in parts:
            deeper = open_folder(part, fd)
            os.close(fd)
            fd = deeper
    except BaseException:
        os.close(fd)
        raise
    return fd


def by_inode(listing: Iterable[os.DirEntry[str]]) -> Iterator[os.DirEntry[str]]:
    """The entries of a folder, some at a time in the order of their inodes: the order they lie on a disk."""
    entries = iter(listing)
    while some := list(islice(entries, BATCH)):
        yield from sorted(some, key=lambda entry: entry.inode())


def data_ranges(fd: int, size: int) -> Iterator[tuple[int, int]]:
    """The parts of a file that are not holes. The file may become shorter meanwhile."""
    position = 0
    try:
        while position < size and (start := os.lseek(fd, position, os.SEEK_DATA)) < size:
            position = min(os.lseek(fd, start, os.SEEK_HOLE), size)
            yield start, position
    except OSError as error:
        if error.errno != errno.ENXIO:
            raise


def empty_folder(trash: int, tick: Callable[[], bool]) -> bool:
    """Delete all in an open folder, by handle and never through a link, until ``tick`` says stop.

    A folder is taken apart by moving its folders up into ``trash``, so nothing here depends on depth or on how many
    names a folder holds, and it can be stopped anywhere. False when something cannot be deleted.
    """
    stuck: set[str] = set()
    prefix, number = time.time_ns(), 0

    def take_apart(name: str) -> None:
        nonlocal number
        fd = open_folder(name, trash)
        try:
            while True:
                with os.scandir(fd) as listing:
                    some = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in islice(listing, BATCH)]
                if not some:
                    break
                for inner, folder in some:
                    if tick():
                        return
                    if not folder:
                        os.unlink(inner, dir_fd=fd)
                        continue
                    give_owner(inner, fd, 0o700)
                    number += 1
                    os.rename(inner, f"{prefix}.{number}", src_dir_fd=fd, dst_dir_fd=trash)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=trash)

    while True:
        with os.scandir(trash) as listing:
            some = [(e.name, e.is_dir(follow_symlinks=False)) for e in islice(listing, BATCH) if e.name not in stuck]
        if not some:
            return not stuck
        for name, folder in some:
            if tick():
                return not stuck
            try:
                if folder:
                    take_apart(name)
                else:
                    os.unlink(name, dir_fd=trash)
            except OSError:
                stuck.add(name)


Row = tuple[int, int, int, int, bytes]


class Index:
    """What a copy holds, by the inode of the source: on disk, so that memory does not grow with the files."""

    def __init__(self, path: str, read_only: bool = False) -> None:
        if read_only:
            self.db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, isolation_level=None)
            return
        self.db = sqlite3.connect(path, isolation_level=None)
        for line in ("journal_mode=OFF", "synchronous=OFF", "cache_size=-4096"):
            self.db.execute("PRAGMA " + line)
        columns = "ino INTEGER PRIMARY KEY, ctime INTEGER, size INTEGER, copied INTEGER, target INTEGER, path BLOB"
        self.db.execute(f"CREATE TABLE f ({columns})")
        self.db.execute("CREATE TABLE waiting (n INTEGER PRIMARY KEY, name BLOB)")
        self.db.execute("BEGIN")

    def get(self, inode: int) -> Row | None:
        """(ctime, size, start of the snapshot that copied it, inode of the copy, path of the copy)."""
        found = self.db.execute("SELECT ctime, size, copied, target, path FROM f WHERE ino = ?", (key(inode),))
        return found.fetchone()

    def put(self, st: os.stat_result, copied: int, target: int, path: bytes) -> None:
        row = (key(st.st_ino), st.st_ctime_ns, st.st_size, copied, key(target), path)
        self.db.execute("INSERT OR REPLACE INTO f VALUES (?, ?, ?, ?, ?, ?)", row)

    def append(self, name: str) -> None:
        """Put a folder's name on the stack of those that wait."""
        self.db.execute("INSERT INTO waiting (name) VALUES (?)", (os.fsencode(name),))

    def pop(self) -> str:
        """Take the last name from the stack."""
        number, name = self.db.execute("SELECT n, name FROM waiting ORDER BY n DESC LIMIT 1").fetchone()
        self.db.execute("DELETE FROM waiting WHERE n = ?", (number,))
        return os.fsdecode(name)

    def close(self) -> None:
        if self.db.in_transaction:
            self.db.execute("COMMIT")
        self.db.close()


class Parents:
    """Opens the folder that holds a path below a root, and keeps the last one open."""

    def __init__(self, root: int) -> None:
        self.root, self.path, self.fd = root, None, -1

    def open(self, path: bytes) -> tuple[int, str]:
        folder, _, name = path.rpartition(b"/")
        if folder != self.path:
            self.close()
            self.fd = open_below(self.root, [os.fsdecode(part) for part in folder.split(b"/") if part])
            self.path = folder
        return self.fd, os.fsdecode(name)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
        self.fd, self.path = -1, None


@dataclass
class Frame:
    """One folder of a copy that is under way."""

    source: int
    target: int
    path: bytes
    st: os.stat_result
    waiting: int = 0  # of its folders, not yet entered


@dataclass
class Counts:
    """What a copy did. ``new_bytes`` and ``new_inodes`` are what it took; ``bytes`` and ``inodes`` what it holds."""

    files: int = 0
    copied: int = 0
    opened: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    folders: list[str] = field(default_factory=list)
    bytes: int = 0
    inodes: int = 0
    new_bytes: int = 0
    new_inodes: int = 0

    def skip(self, what: str) -> None:
        self.skipped[what] = self.skipped.get(what, 0) + 1

    def holds(self, size: int, new: bool = True) -> None:
        self.bytes += size
        self.inodes += 1
        if new:
            self.new_bytes += size
            self.new_inodes += 1


class Copy:
    """Copies a tree from one open folder to another.

    ``live`` says the source is the work folder: it may change meanwhile, entries at its top that are not ours stay
    out, what its owner may not read is opened up, and the copy is readable by its owner. ``earlier`` is the previous
    snapshot: its index and its tree. ``room`` is asked before each write, with its size, and raises Stop. With ``top``
    the target itself gets the mode and times of the source.
    """

    def __init__(
        self,
        source: int,
        target: int,
        index: Index,
        *,
        started: int = 0,
        room: Callable[[Counts, int], None],
        tick: Callable[[], None],
        live: bool = False,
        earlier: tuple[Index, int] | None = None,
        top: bool = False,
    ) -> None:
        self.source, self.target, self.index, self.started = source, target, index, started
        self.ask_room, self.tick, self.live, self.top = room, tick, live, top
        self.earlier = earlier[0] if earlier else None
        self.earlier_parents = Parents(earlier[1]) if earlier else None
        self.parents = Parents(target)
        self.count = Counts()
        self.entries = self.pending = 0
        # A stack: the last names in it are those of the folder that is open deepest.
        self.waiting: list[str] | Index = [] if live else index

    def room(self, size: int) -> None:
        self.ask_room(self.count, -(-size // BLOCK) * BLOCK)

    def run(self) -> Counts:
        """Copy everything; raises Stop at a limit and OSError when the target cannot be written."""
        stack: list[Frame] = []
        deepest = depth_limit()
        try:
            self._enter(stack, os.dup(self.source), os.dup(self.target), b"")
            while stack:
                frame = stack[-1]
                if frame.waiting:
                    frame.waiting -= 1
                    self.pending -= 1
                    self._folder(stack, frame, self.waiting.pop(), deepest)
                    continue
                self._leave(stack.pop())
        finally:
            for frame in stack:
                os.close(frame.source)
                os.close(frame.target)
            self.parents.close()
            if self.earlier_parents:
                self.earlier_parents.close()
        return self.count

    def _enter(self, stack: list[Frame], source: int, target: int, path: bytes) -> None:
        frame = Frame(source, target, path, os.fstat(source))
        stack.append(frame)
        with os.scandir(source) as listing:
            for entry in by_inode(listing):
                self.tick()
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise Stop("too_large")
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as error:
                    self._lost(error)
                    continue
                if not path and self.live and not own_entry(st):
                    self.count.skip("not_ours")
                    continue
                try:
                    self._entry(frame, entry.name, st)
                except FileExistsError:
                    if not self.live:
                        raise
                    self.count.skip("gone")  # A listing may show a name twice when the folder changes meanwhile.

    def _entry(self, frame: Frame, name: str, st: os.stat_result) -> None:
        kind = kind_of(st.st_mode)
        if kind == "file":
            self._file(frame, name, self._path(frame, name), st)
        elif kind == "link":
            self._link(frame, name, st)
        elif kind != "dir":
            self.count.skip(kind)
        elif self.live and self.pending >= MAX_PENDING:
            self.count.skip("too_many")
        else:
            self.pending += 1
            frame.waiting += 1
            self.waiting.append(name)
            if not frame.path and SHOWN_NAME.fullmatch(name):
                bisect.insort(self.count.folders, name)
                del self.count.folders[30:]

    def _path(self, frame: Frame, name: str) -> bytes:
        return frame.path + b"/" + os.fsencode(name) if frame.path else os.fsencode(name)

    def _folder(self, stack: list[Frame], frame: Frame, name: str, deepest: int) -> None:
        path = self._path(frame, name)
        if self.live and path == CACHE:
            self.count.skip("cache")
            return
        if len(stack) >= deepest or len(path) > MAX_PATH - 256:
            self.count.skip("too_deep")
            return
        try:
            if self.live and give_owner(name, frame.source, 0o500):
                self.count.opened += 1
            source = open_folder(name, frame.source)
        except OSError as error:
            self._lost(error)
            return
        try:
            self.room(BLOCK)
            os.mkdir(name, 0o700, dir_fd=frame.target)
            target = open_folder(name, frame.target)
        except BaseException as error:
            os.close(source)
            if isinstance(error, FileExistsError) and self.live:
                self.count.skip("gone")
                return
            raise
        self._enter(stack, source, target, path)

    def _leave(self, frame: Frame) -> None:
        try:
            if frame.path or self.top:
                self._mode(frame.target, frame.st, 0o500)
            self.count.holds(os.fstat(frame.target).st_blocks * 512)
        finally:
            os.close(frame.source)
            os.close(frame.target)

    def _mode(self, fd: int, st: os.stat_result, least: int) -> None:
        """The mode and times of the source. What is in the store stays readable by its owner."""
        os.fchmod(fd, stat.S_IMODE(st.st_mode) | (least if self.live else 0))
        os.utime(fd, ns=(st.st_atime_ns, st.st_mtime_ns))

    def _link(self, frame: Frame, name: str, st: os.stat_result) -> None:
        try:
            goes_to = os.readlink(name, dir_fd=frame.source)
        except OSError as error:
            self._lost(error)
            return
        self.room(BLOCK)
        os.symlink(goes_to, name, dir_fd=frame.target)
        os.utime(name, ns=(st.st_atime_ns, st.st_mtime_ns), dir_fd=frame.target, follow_symlinks=False)
        self.count.holds(BLOCK if len(os.fsencode(goes_to)) > 59 else 0)

    def _file(self, frame: Frame, name: str, path: bytes, st: os.stat_result) -> None:
        self.room(0)
        row = self.index.get(st.st_ino)
        if row and row[:2] == (st.st_ctime_ns, st.st_size) and self._hard_link(self.parents, row, frame, name):
            self.count.files += 1
            return
        if self.earlier is not None and self.earlier_parents is not None:
            try:
                row = self.earlier.get(st.st_ino)
            except sqlite3.Error:
                self.earlier = row = None  # A damaged index: from here on everything is copied.
            if row and linkable(row, st) and self._hard_link(self.earlier_parents, row, frame, name):
                self.index.put(st, row[2], row[3], path)
                self.count.files += 1
                self.count.holds(st.st_blocks * 512, new=False)
                return
        self._copy(frame, name, path)

    def _hard_link(self, parents: Parents, row: Row, frame: Frame, name: str) -> bool:
        """Link a copy that exists under a new name; False when it must be copied instead."""
        try:
            folder, last = parents.open(row[4])
            if key(os.stat(last, dir_fd=folder, follow_symlinks=False).st_ino) != row[3]:
                return False
            os.link(last, name, src_dir_fd=folder, dst_dir_fd=frame.target, follow_symlinks=False)
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT, errno.EEXIST):
                raise
            return False
        return True

    def _open_file(self, frame: Frame, name: str) -> int:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
        try:
            return os.open(name, flags, dir_fd=frame.source)
        except PermissionError:
            if not self.live or not give_owner(name, frame.source, 0o400):
                raise
            self.count.opened += 1
            return os.open(name, flags, dir_fd=frame.source)

    def _copy(self, frame: Frame, name: str, path: bytes) -> None:
        try:
            source = self._open_file(frame, name)
        except OSError as error:
            self._lost(error)
            return
        try:
            st = os.fstat(source)
            if not stat.S_ISREG(st.st_mode):
                self.count.skip(kind_of(st.st_mode))
                return
            self.room(st.st_blocks * 512)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            target = os.open(name, flags, 0o600, dir_fd=frame.target)
            try:
                self._content(source, target, st.st_size)
                self._mode(target, st, 0o400)
                done = os.fstat(target)
            finally:
                os.close(target)
        finally:
            os.close(source)
        self.index.put(st, self.started, done.st_ino, path)
        self.count.files += 1
        self.count.copied += 1
        self.count.holds(done.st_blocks * 512)

    def _content(self, source: int, target: int, size: int) -> None:
        """Copy the data of one file, not its holes. It may become shorter meanwhile."""
        for start, end in data_ranges(source, size):
            while start < end and (data := os.pread(source, min(MB, end - start), start)):
                self.room(len(data))
                write_all(target, data, start)
                start += len(data)
                self.tick()
        os.ftruncate(target, size)

    def _lost(self, error: OSError) -> None:
        """Something of the source that could not be read: it is gone, or there is no right to."""
        gone = error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENXIO)
        self.count.skip("gone" if gone else "unreadable")


def linkable(row: Row, st: os.stat_result) -> bool:
    """True when the copy in an earlier snapshot is the file as it is now."""
    return row[:2] == (st.st_ctime_ns, st.st_size) and st.st_ctime_ns <= row[2] - SETTLE_NS


# ---- requests ---------------------------------------------------------------------------------------------------


def read_request(data: bytes, name: str) -> dict[str, Any]:
    """A request that is well formed, or Bad."""
    op = parse_json(data).get("op")
    if type(op) is not str or op not in OPS:
        raise Bad("operation")
    value = parse_json(data, {"v", "id", "time", "op", "goal"} | OPS[op])
    if value["id"] != name or not whole(value["time"]) or not is_id(value["goal"]):
        raise Bad("head")
    if op == "restore":
        snapshot, folder = value["snapshot"], value["folder"]
        if type(snapshot) is not str or not SNAPSHOT.fullmatch(snapshot) or type(folder) is not str:
            raise Bad("snapshot")
    return value


def folder_parts(text: str) -> list[str]:
    """The parts of a folder's path below the work folder, or Stop."""
    if text == ".":
        return []
    parts = text.split("/")
    try:
        sizes = [len(part.encode()) for part in parts]
    except UnicodeEncodeError:
        raise Stop("bad_folder") from None
    if "\0" in text or len(parts) > 64 or max(sizes) > 255 or any(part in ("", ".", "..") for part in parts):
        raise Stop("bad_folder")
    return parts


# ---- the keeper -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """The folders."""

    work: str = "/work"
    store: str = "/store"
    status: str = "/status"
    requests: str = "/conf/keeper"
    box_status: str = "/box-status"

    @staticmethod
    def from_env(env: dict[str, str]) -> Config:
        names = ("work", "store", "status", "requests", "box_status")
        return Config(**{name: env[f"KEEPER_{name.upper()}"] for name in names if env.get(f"KEEPER_{name.upper()}")})


def own_file_system(config: Config) -> bool:
    """Whether the store is a file system of its own: told by device numbers."""
    try:
        others = {os.stat(path).st_dev for path in ("/", config.work, config.status)}
        return os.stat(config.store).st_dev not in others
    except OSError:
        return False


class Keeper:
    """The state of the keeper and its operations. ``start`` once, then ``step`` again and again."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.goals = os.path.join(config.store, "goals")
        self.trash = os.path.join(config.store, "trash")
        self.state: dict[str, Any] = {"v": 1, "goal": None, "disk": None, "next": 1, "answers": {}}
        self.snapshots: list[dict[str, Any]] = []  # of the goal, oldest first
        self.unreadable = 0
        self.broken: str | None = None
        self.problem: dict[str, Any] | None = None
        self.doing = "idle"
        self.beaten = float("-inf")
        self.tried = 0
        self.unsaved = False
        self.partly: str | None = None  # what a restore has made

    def now_ns(self) -> int:
        return time.time_ns()

    def now(self) -> int:
        return self.now_ns() // 10**9

    # -- start ----------------------------------------------------------------

    def start(self) -> None:
        """Read the state, write the marker, and remove what an earlier run left half done."""
        os.umask(0)
        raise_open_files()
        try:
            self._load_state()
            self._load_snapshots()
            for answer in self.state["answers"].values():
                if answer["state"] == "running":
                    answer.update(state="failed", code="interrupted", time=self.now())
            self._save_state()
        except (Bad, KeyError, TypeError, AttributeError):
            return self.give_up("state_damaged")
        except OSError:
            return self.give_up("disk_error")
        self._write_marker()
        self._write_status()

    def give_up(self, code: str) -> None:
        """Say that nothing is done any more, and why."""
        self.broken = code
        self.state.update(goal=None, answers={})
        self.snapshots, self.doing = [], "error"
        self._set_problem(code)
        self._write_marker()
        self._write_status()

    def _load_state(self) -> None:
        os.makedirs(self.goals, mode=0o700, exist_ok=True)
        os.makedirs(self.trash, mode=0o700, exist_ok=True)
        try:
            data = read_small(os.path.join(self.config.store, "state.json"), 4 * MB)
        except FileNotFoundError:
            with os.scandir(self.goals) as listing:
                if any(listing):
                    raise Bad("the store holds snapshots but no state") from None
            return
        state = parse_json(data, {"v", "goal", "disk", "next", "answers"})
        answers = state["answers"]
        if not (state["goal"] is None or is_id(state["goal"])) or not whole(state["next"]):
            raise Bad("state")
        if type(answers) is not dict:
            raise Bad("answers")
        if any(answer["id"] != name or type(answer["state"]) is not str for name, answer in answers.items()):
            raise Bad("answers")
        self.state = state

    def _save_state(self) -> None:
        self.unsaved = True
        write_small(self.config.store, "state.json", self.state)
        self.unsaved = False

    def _folder(self) -> str:
        return os.path.join(self.goals, self.state["goal"])

    def _load_snapshots(self) -> None:
        """Read the manifests. One that cannot be read is counted, and its snapshot is left alone."""
        if self.state["goal"] is None:
            return
        os.makedirs(self._folder(), mode=0o700, exist_ok=True)
        for name in sorted(os.listdir(self._folder())):
            path = os.path.join(self._folder(), name)
            if not SNAPSHOT.fullmatch(name):
                self._to_trash(path)
                continue
            self.state["next"] = max(self.state["next"], int(name[:8]) + 1)
            try:
                manifest = parse_json(read_small(os.path.join(path, "manifest.json"), 64 * 1024), set(MANIFEST))
                if manifest["id"] != name or any(type(manifest[k]) is not kind for k, kind in MANIFEST.items()):
                    raise Bad("manifest")
                self.snapshots.append(manifest)
            except (Bad, OSError):
                self.unreadable += 1
        self.tried = self.snapshots[-1]["time"] if self.snapshots else 0

    def _to_trash(self, path: str) -> None:
        """Take something out of the store at once; it is deleted afterwards."""
        number = 0
        while os.path.lexists(place := os.path.join(self.trash, f"{os.path.basename(path)}-{number}")):
            number += 1
        os.rename(path, place)

    def _clean(self, seconds: float = float("inf")) -> bool:
        """Delete what is in the trash, for so many seconds; True when there is more to do."""
        end = time.monotonic() + seconds

        def tick() -> bool:
            self.beat()
            return time.monotonic() >= end

        try:
            fd = os.open(self.trash, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                if not empty_folder(fd, tick):
                    self._set_problem("disk_error")
                    return False
                return time.monotonic() >= end
            finally:
                os.close(fd)
        except OSError:
            self._set_problem("disk_error")
            return False

    def _has_trash(self) -> bool:
        with os.scandir(self.trash) as listing:
            return any(listing)

    # -- status ---------------------------------------------------------------

    def _set_problem(self, code: str) -> None:
        if self.problem is None or self.problem["code"] != code:
            self.problem = {"code": code, "since": self.now()}

    def beat(self) -> None:
        """Called often, also inside long work: write the status every 15 seconds."""
        if time.monotonic() - self.beaten >= BEAT:
            self._write_status()

    def _write_marker(self) -> None:
        """Say in the status folder whose files the work folder holds; the time stays while that stays the same."""
        goal = self.state["goal"]
        state = "error" if self.broken else "ready" if goal else "none"
        try:
            old = parse_json(read_small(os.path.join(self.config.status, "goal.json")), {"v", "goal", "state", "time"})
            if (old["goal"], old["state"]) == (goal, state) and whole(old["time"]):
                return
        except (Bad, OSError):
            pass
        write_small(self.config.status, "goal.json", {"v": 1, "goal": goal, "state": state, "time": self.now()})

    def _activity(self) -> tuple[str, dict[str, Any]]:
        """What the command server says about its commands: ``ok``, ``old``, ``missing`` or ``bad``."""
        try:
            data = read_small(os.path.join(self.config.box_status, "activity.json"))
            value = parse_json(data, {"v", "time", "running", "last", "goal"})
        except FileNotFoundError:
            return "missing", {}
        except (Bad, OSError):
            return "bad", {}
        numbers = [value["time"], value["running"], 0 if value["last"] is None else value["last"]]
        if not all(whole(number) for number in numbers) or not (value["goal"] is None or is_id(value["goal"])):
            return "bad", {}
        return ("old" if value["time"] < self.now() - ACTIVITY_OLD else "ok"), value

    def _write_status(self) -> None:
        self.beaten = time.monotonic()
        try:
            disk = os.statvfs(self.config.store)
            store = {"size": disk.f_blocks * disk.f_frsize, "free": disk.f_bavail * disk.f_frsize}
        except OSError:
            store = {"size": 0, "free": 0}
        kept = self._kept()
        shown = ("id", "time", "reason", "files", "bytes", "opened", "skipped", "folders")
        snapshots = [{k: m[k] for k in shown} | {"kept": m["id"] in kept} for m in self.snapshots[::-1][:150]]
        status = {
            "v": 1,
            "time": self.now(),
            "goal": self.state["goal"],
            "doing": self.doing,
            "problem": self.problem,
            "activity": self._activity()[0],
            "store": store,
            "unreadable": self.unreadable,
            "snapshots": snapshots,
            "answers": list(self.state["answers"].values()),
        }
        write_small(self.config.status, "status.json", status)

    # -- the loop -------------------------------------------------------------

    def step(self) -> bool:
        """One round: one request, else a snapshot that is due, else some cleaning; True when there is more to do."""
        self.beat()
        more = False
        if not self.broken and not own_file_system(self.config):
            self.give_up("store_shared")
        if self.broken:
            return more
        try:
            if self.unsaved:
                self._save_state()
            self._write_marker()
            request = self._next_request()
            if request is not None:
                self._serve(request)
                self._write_marker()
            elif self._due():
                self.tried = self.now()
                self._take("timer")
            elif self._has_trash():
                self.doing = "cleaning"
                self._write_status()
                more = self._clean(CLEAN_SECONDS)
            else:
                return more
        except Stop:
            pass  # The status says why; the next try is in 30 minutes.
        except OSError as error:
            self._set_problem(code_of(error, "store_full"))
        finally:
            self.doing = "idle"
        if not more:
            self._write_status()
        return more

    def _due(self) -> bool:
        """Whether a timer snapshot is due. A time that lies ahead of the clock does not hold it up."""
        now = self.now()
        if self.state["goal"] is None or 0 <= now - self.tried < INTERVAL:
            return False
        word, activity = self._activity()
        taken = self.snapshots[-1]["time"] if self.snapshots else 0
        if word != "ok" or taken > now or activity["running"] > 0:
            return True
        return activity["last"] is not None and activity["last"] >= taken

    def _next_request(self) -> dict[str, Any] | None:
        """The oldest request file without an answer; what is not a request gets its answer here."""
        answers = self.state["answers"]
        oldest: tuple[int, str] | None = None
        try:
            fd = os.open(self.config.requests, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            with os.scandir(fd) as listing:
                for entry in listing:
                    name, dot, kind = entry.name.partition(".")
                    if not is_id(name) or dot + kind != ".json" or name in answers:
                        continue
                    found = (entry.stat(follow_symlinks=False).st_mtime_ns, name)
                    oldest = found if oldest is None else min(oldest, found)
            if len(answers) > MAX_ANSWERS:
                gone = [n for n in answers if answers[n]["state"] != "running" and is_gone(n + ".json", fd)]
                for name in gone[: max(0, len(gone) - MAX_ANSWERS)]:
                    del answers[name]
            if oldest and len(answers) < MAX_ALL_ANSWERS:
                return self._read_request(oldest[1], fd)
        except OSError:
            pass  # A file went away meanwhile; the next round looks again.
        finally:
            os.close(fd)
        return None

    def _read_request(self, name: str, folder: int) -> dict[str, Any]:
        """The request, or one whose operation is None and whose code says why it is refused."""
        try:
            request = read_request(read_small(name + ".json", MAX_SMALL, folder), name)
        except FileNotFoundError:
            raise
        except (Bad, OSError):
            return {"id": name, "op": None, "code": "malformed"}
        if request["time"] < self.now() - STALE:
            return {"id": name, "op": request["op"], "code": "stale"}
        if request["time"] > self.now() + AHEAD:
            return {"id": name, "op": request["op"], "code": "ahead"}
        return request

    def _answer(self, request: dict[str, Any], state: str, code: str | None = None, **more: Any) -> None:
        answer = {"id": request["id"], "op": request["op"], "state": state, "code": code, "time": self.now()}
        self.state["answers"][request["id"]] = {**answer, "snapshot": None, "folder": None, **more}
        self._save_state()

    def _serve(self, request: dict[str, Any]) -> None:
        if "code" in request:
            self._answer(request, "refused", request["code"])
            return
        try:
            self._answer(request, "running")
        except OSError:
            del self.state["answers"][request["id"]]  # Not begun; the next round tries again.
            raise
        self.partly = None
        work = {"change": self._change, "session_start": self._session_start, "restore": self._restore}
        try:
            more = work[request["op"]](request)
        except (Stop, OSError, sqlite3.Error) as error:
            code = code_of(error, "no_space")
            self._answer(request, "failed" if self.partly else "refused", code, folder=self.partly)
        else:
            self._answer(request, "done", **more)

    def _change(self, request: dict[str, Any]) -> dict[str, Any]:
        """Pick the first goal."""
        goal = request["goal"]
        if self.state["goal"] == goal:
            return {}
        if self.state["goal"] is not None:
            raise Stop("goal_fixed")
        work = self._open_work()
        try:
            with os.scandir(work) as listing:
                if any(own_entry(entry.stat(follow_symlinks=False)) for entry in listing):
                    raise Stop("work_not_empty")
        finally:
            os.close(work)
        self.state["goal"] = goal
        try:
            self._save_state()
        except OSError:
            self.state["goal"] = None
            raise
        return {}

    def _session_start(self, request: dict[str, Any]) -> dict[str, Any]:
        self._need_goal(request)
        self.tried = self.now()
        return {"snapshot": self._take("session")["id"]}

    def _need_goal(self, request: dict[str, Any]) -> None:
        if request["goal"] != self.state["goal"]:
            raise Stop("wrong_goal")

    # -- snapshots ------------------------------------------------------------

    def _open_work(self) -> int:
        """A handle of the work folder, when it is the file system it was and we may use it."""
        try:
            give_owner(self.config.work, None, 0o700)
            fd = os.open(self.config.work, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            raise Stop("work_no_access") from None
        disk = str(os.fstatvfs(fd).f_fsid)
        if self.state["disk"] is None or self.state["goal"] is None:
            self.state["disk"] = disk
        if self.state["disk"] != disk or not os.access(self.config.work, os.R_OK | os.W_OK | os.X_OK):
            os.close(fd)
            raise Stop("work_replaced" if self.state["disk"] != disk else "work_no_access")
        return fd

    def _kept(self) -> set[str]:
        """Snapshots that are never dropped: the newest, and the newest of reason ``session``."""
        sessions = [m["id"] for m in self.snapshots if m["reason"] == "session"]
        return {m["id"] for m in self.snapshots[-1:]} | set(sessions[-KEEP_SESSIONS:])

    def _drop(self, manifest: dict[str, Any]) -> None:
        self._to_trash(os.path.join(self._folder(), manifest["id"]))
        self.snapshots.remove(manifest)

    def _prune(self) -> None:
        """Drop what is older than the times snapshots are kept for, the oldest first and few at a time."""
        now, kept = self.now(), self._kept()
        days: set[int] = set()
        old: list[dict[str, Any]] = []
        for manifest in reversed(self.snapshots):
            age, day = now - manifest["time"], manifest["time"] // 86400
            if age <= KEEP_ALL:
                continue
            if (age > KEEP_DAYS or day in days) and manifest["id"] not in kept:
                old.append(manifest)
            days.add(day)
        for manifest in old[::-1][:DROP_BY_AGE]:
            self._drop(manifest)

    def _room(self, made: Counts, size: int) -> None:
        """Make sure that ``size`` bytes fit into the store: drop the oldest as long as that can help, else Stop."""
        cleaned = False
        while True:
            disk = os.statvfs(self.config.store)
            free, inodes = disk.f_bavail * disk.f_frsize, disk.f_favail
            lacks_bytes, lacks_inodes = free - size < RESERVE, inodes < RESERVE_INODES
            if not lacks_bytes and not lacks_inodes:
                return
            if not cleaned:
                self._clean()
                cleaned = True
                continue
            kept = self._kept()
            others = [m for m in self.snapshots if m["id"] not in kept]
            # The most that could become free: all but what this snapshot took and the largest that stays holds.
            stays = [m for m in self.snapshots if m["id"] in kept]
            most = free + (disk.f_blocks - disk.f_bfree) * disk.f_frsize - made.new_bytes
            most -= max((m["bytes"] for m in stays), default=0)
            most_inodes = inodes + disk.f_files - disk.f_ffree - made.new_inodes
            most_inodes -= max((m["inodes"] for m in stays), default=0)
            if not others or most - size < RESERVE or most_inodes < RESERVE_INODES:
                raise Stop("store_full")
            self._drop(others[0])
            self._clean()
            after = os.statvfs(self.config.store)
            if lacks_bytes and after.f_bavail * after.f_frsize <= free or lacks_inodes and after.f_favail <= inodes:
                raise Stop("store_full")

    def _take(self, reason: str) -> dict[str, Any]:
        """Take one snapshot of the work folder; Stop when it cannot be taken, and then nothing is left of it."""
        self.doing = "snapshot"
        self._write_status()
        build, final = os.path.join(self._folder(), "new"), None
        work, earlier = -1, None
        try:
            work = self._open_work()
            started = self.now_ns()
            sync_disk(work)
            earlier = self._earlier()
            os.makedirs(self._folder(), mode=0o700, exist_ok=True)
            if os.path.lexists(build):
                self._to_trash(build)
            os.makedirs(os.path.join(build, "tree"), mode=0o700)
            manifest = self._build(build, work, earlier, reason, started)
            final = os.path.join(self._folder(), manifest["id"])
            os.rename(build, final)
            sync_folder(self._folder())
        except (Stop, OSError, sqlite3.Error) as error:
            stop = Stop(code_of(error, "store_full"))
            self._set_problem(stop.code)
            for path in (build, final):
                if path and os.path.lexists(path):
                    self._to_trash(path)
            raise stop from None
        finally:
            if work >= 0:
                os.close(work)
            if earlier:
                earlier[0].close()
                os.close(earlier[1])
        self.snapshots.append(manifest)
        self.problem = None
        try:
            self._save_state()
            self._prune()
        except OSError as error:
            self._set_problem(code_of(error, "store_full"))  # The snapshot is there all the same.
        return manifest

    def _earlier(self) -> tuple[Index, int] | None:
        """The newest snapshot, or None: then all is copied. One whose tree cannot be opened counts as unreadable."""
        if not self.snapshots:
            return None
        folder = os.path.join(self._folder(), self.snapshots[-1]["id"])
        try:
            tree = os.open(os.path.join(folder, "tree"), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        except OSError:
            self.snapshots.pop()
            self.unreadable += 1
            return None
        try:
            return Index(os.path.join(folder, "index.db"), read_only=True), tree
        except sqlite3.Error:
            os.close(tree)
            return None

    def _build(
        self, build: str, work: int, earlier: tuple[Index, int] | None, reason: str, started: int
    ) -> dict[str, Any]:
        """Fill the folder of a new snapshot: the tree, its index and its manifest, all durable."""
        index = Index(os.path.join(build, "index.db"))
        tree = os.open(os.path.join(build, "tree"), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            count = Copy(
                work, tree, index, started=started, room=self._room, tick=self.beat, live=True, earlier=earlier
            ).run()
        finally:
            index.close()
            os.close(tree)
        number = self.state["next"]
        self.state["next"] = number + 1
        moment = started // 10**9
        manifest = {
            "v": 1,
            "id": f"{number:08d}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(moment))}",
            "time": moment,
            "reason": reason,
        }
        manifest |= {name: getattr(count, name) for name in MANIFEST if name not in manifest}
        write_small(build, "manifest.json", manifest)
        fd = os.open(build, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            sync_disk(fd)
        finally:
            os.close(fd)
        return manifest

    # -- restore --------------------------------------------------------------

    def _restore(self, request: dict[str, Any]) -> dict[str, Any]:
        """Copy one folder of a snapshot into a new folder of the work folder."""
        self._need_goal(request)
        parts = folder_parts(request["folder"])
        if request["snapshot"] not in {m["id"] for m in self.snapshots}:
            raise Stop("no_snapshot")
        self.doing = "restore"
        self._write_status()
        opened = [self._open_work()]
        try:
            tree = os.path.join(self._folder(), request["snapshot"], "tree")
            opened.append(os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
            try:
                opened.append(open_below(opened[1], parts))
            except OSError:
                raise Stop("not_found") from None
            source = opened[2]
            self.partly = self._new_folder(opened[0])
            opened.append(open_folder(self.partly, opened[0]))
            if parts:
                os.mkdir(parts[-1], 0o755, dir_fd=opened[-1])
                opened.append(open_folder(parts[-1], opened[-1]))
                self.partly += "/" + parts[-1]
            self._answer(request, "running", snapshot=request["snapshot"], folder=self.partly)
            self._copy_back(source, opened[-1], opened[0], top=bool(parts))
        finally:
            for fd in opened:
                os.close(fd)
        return {"snapshot": request["snapshot"], "folder": self.partly}

    def _new_folder(self, work: int) -> str:
        base = "restored-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now()))
        for name in [base] + [f"{base}-{number}" for number in range(2, 100)]:
            try:
                os.mkdir(name, 0o755, dir_fd=work)
                return name
            except FileExistsError:
                continue
        raise Stop("disk_error")

    def _copy_back(self, source: int, target: int, work: int, top: bool) -> None:
        def room(made: Counts, size: int) -> None:
            disk = os.fstatvfs(work)
            if disk.f_bavail * disk.f_frsize - size < RESERVE:
                raise Stop("no_space")

        path = os.path.join(self.trash, "restore.db")
        if os.path.lexists(path):
            os.unlink(path)
        index = Index(path)
        try:
            count = Copy(source, target, index, room=room, tick=self.beat, top=top).run()
        finally:
            index.close()
            os.unlink(path)
        if count.skipped:
            raise Stop("unreadable")


MANIFEST: dict[str, type] = {
    "v": int,
    "id": str,
    "time": int,
    "reason": str,
    "files": int,
    "copied": int,
    "opened": int,
    "skipped": dict,
    "folders": list,
    "bytes": int,
    "inodes": int,
}


def main() -> int:
    """Run until the container is stopped."""
    config = Config.from_env(dict(os.environ))
    keeper = Keeper(config)
    try:
        if own_file_system(config):
            lock = os.open(os.path.join(config.store, "lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            keeper.start()
        else:
            keeper.give_up("store_shared")
    except BlockingIOError:
        print("keeper: another keeper has this store", file=sys.stderr, flush=True)
        return 2
    except OSError as error:
        print(f"keeper: the store or the status folder cannot be used: {error.strerror}", file=sys.stderr, flush=True)
        keeper.broken = "disk_error"
        with contextlib.suppress(OSError):
            keeper.give_up("disk_error")
    while keeper.broken not in ("disk_error", "store_shared"):
        more = False
        try:
            more = keeper.step()
        except (OSError, sqlite3.Error, Stop) as error:
            print(f"keeper: {type(error).__name__}", file=sys.stderr, flush=True)
        if not more:
            time.sleep(2)
    print(f"keeper: {keeper.broken}", file=sys.stderr, flush=True)
    return 1  # The container is started again, and that looks at the folders again.


if __name__ == "__main__":
    sys.exit(main())
