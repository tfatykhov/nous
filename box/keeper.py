"""The keeper of the work sandbox: snapshots of each goal's files, and restore.

One file, standard library only, Linux only, without a network. The parent is root with SETUID, SETGID, CHOWN and KILL;
it looks at names, owners and modes and reads what root owns, and opens nothing that a command can write. What has to
be read and copied is done by a child, one at a time, that has become the goal's user before it opens anything: user
and group 20000 + the goal's number. It mounts the work file system, its store (a file system of its own, whose size is
the store's limit), its status folder, the requests folder and the status folder of each box's command server (these
two read only).

Every file below is JSON in UTF-8 with exactly the keys shown, without floats, NaN or repeated keys, written under a
temporary name and renamed. Times are whole seconds since 1970 (UTC). A goal is ``g1`` to ``g9999``; its id is a uuid in
its lower-case form; a request's id matches ``[a-z0-9][a-z0-9-]{0,63}``.

The folders of a goal, made by the command server
    ``/work/g12`` is ``root:20012`` with mode 0710: only then it is a goal's folder. Its time is the **stamp**: set
    before a command starts and after it has ended. ``/work/g12/id`` (root, 0600) holds the goal's id.
    ``/work/g12/files`` is the goal's.

``place.json`` in ``<boxes>/<number>``: written by the command server, read here
    ``{"v": 1, "box": 1, "time", "address", "goal", "running"}``. ``running`` commands of ``goal`` count while ``time``
    is at most 10 minutes old. Without such a file the stamp alone counts.

Requests: one file ``<id>.json`` each in the requests folder, at most 4096 bytes
    ``{"v": 1, "id": "r1", "time": 1790000000, "op": "session_start", "goal": "g12"}``, and for ``restore`` also
    ``snapshot`` and ``folder``. ``id`` is the file's name and is never used twice; the app deletes the file after it
    has read the answer. They are served one at a time, oldest file first. One that is older than 60 minutes
    (``stale``) or more than a minute ahead (``ahead``) when its turn comes is refused.

    * ``session_start``: take a snapshot now. The answer names it.
    * ``restore``: copy one folder of a snapshot into a new folder ``restored-<time>-<id>/<last part of the folder>``
      of the goal's files. ``folder`` is a path below them, or ``.`` for all. The answer names the new folder before it
      is made, and also when it is only partly filled (``failed``). Nothing that exists is changed.

``status.json`` in the status folder (root's: 0700, its files 0600), at most 256 KB, written at least every 30 seconds
    * ``v`` (2), ``time``, ``doing``: ``idle``, ``snapshot``, ``restore``, ``cleaning`` (what was dropped is being
      deleted; requests go first) or ``error``.
    * ``ready``: the keeper runs, its state is whole, its store is a file system of its own and the work file system is
      the one it remembers. A command needs it. ``problem``: null, or ``{"code", "since"}``: why not.
    * ``store``: ``{"size", "free"}`` in bytes. ``odd``: folders of the work file system that are named as a goal's and
      are not one (or not yet).
    * ``goals``: ``{"g12": {"last", "snapshots", "bytes", "unreadable", "problem"}}``, the newest snapshot first, at
      most 1,000; ``more`` counts the rest. ``last``: the time of the newest snapshot or null; ``bytes``: its size;
      ``unreadable``: snapshots that cannot be read; ``problem``: why this goal has no new one.
    * ``answers``: ``{"id", "op", "goal", "state", "code", "time", "snapshot", "folder"}``, ``state`` is ``running``,
      ``done``, ``refused`` (nothing was made) or ``failed`` (it was begun). ``op`` and ``goal`` are null when the
      request could not be read. ``folder`` is null when its name is not plain. An answer stays as long as its request
      file. While there are 200 answers no request is served.
    * Codes: ``malformed``, ``stale``, ``ahead``, ``wrong_goal`` (no finished folder), ``other_goal`` (the store has
      another goal's id for this number), ``work_no_access``, ``work_replaced`` (another file system is there),
      ``store_shared`` (the store is not a file system of its own), ``store_full``, ``no_space`` (the work file system),
      ``no_snapshot``, ``bad_folder``, ``not_found``, ``unreadable``, ``too_large``, ``interrupted`` (the child or the
      keeper ended, or the child took longer than 2 hours), ``disk_error``, ``state_damaged`` (the store's state cannot
      be read; or it has none, and there are goals' folders: put back the store, or remove them).

``snapshots-g12.json`` beside it, one per goal, at most 1 MB
    ``{"v": 1, "goal", "time", "snapshots"}``, newest first, at most 150: ``{"id", "time", "reason", "files", "bytes",
    "opened", "skipped", "folders", "kept"}``. ``reason``: ``timer`` or ``session``. ``opened``: folders and files whose
    owner had no right to read them and was given it. ``skipped``: a count for each kind that is not in the snapshot:
    ``pipe``, ``socket``, ``device``, ``cache``, ``not_ours``, ``unreadable``, ``gone``, ``too_deep``, ``too_many``.
    ``folders``: at most 30 folder names at the top (letters, digits and ``._-`` only). ``kept``: never dropped.

A snapshot of a goal is due when its stamp differs from the one before its newest snapshot began, or when a box says it
runs a command of it, at most every 30 minutes; the goal whose newest is the oldest comes first. A file is a hard link
to the previous snapshot when inode, size and ctime are the same and the ctime is at least 2 seconds older than the
start of the snapshot that copied it. Everything else is copied: each inode once, holes kept, links as links. Times are
kept; modes too, except that the owner may always read. Extended attributes are not kept, ``.home/.cache`` is left out.
Snapshots are numbered, and the number says which is newer.

Kept, for each goal alone: the last 48 hours, then the newest of each day for 14 days; always the newest, and the newest
2 of reason ``session``. Each new snapshot drops at most two by age, and so does each day without one. When the store is
full the oldest others **of the same goal** go, one by one, as long as that can help; and they never take more than half
of the store's bytes or inodes.

The store: ``/store/goals/g12`` is the goal's (0700). ``/store/state.json`` (root, 0600) holds each goal's id, its stamp
and when it was last looked through for old snapshots; an entry whose folder is gone is forgotten. The work file system
is remembered with the first goal; after it was replaced on purpose, set ``disk`` there to null, keeper stopped. When
the work folder of a number has another id than the entry, nothing of the goal before is read, shown or written.

Environment: ``KEEPER_WORK``, ``KEEPER_STORE``, ``KEEPER_STATUS``, ``KEEPER_REQUESTS``, ``KEEPER_BOXES`` (folders;
``/work``, ``/store``, ``/status``, ``/conf/keeper``, ``/boxes``).
"""

from __future__ import annotations

import bisect
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import resource
import select
import signal
import sqlite3
import stat
import struct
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
PLACE_OLD = 600
STALE = 3600
AHEAD = 60
RESERVE = 256 * MB  # stays free in the store (its index, its state) and in the work file system (commands)
RESERVE_INODES = 1000
BATCH = 10_000
MAX_ENTRIES = 3_000_000
MAX_PENDING = 20_000  # folder names of a snapshot that wait in memory; a restore's wait in its index
CLEAN_SECONDS = 5
CHILD_SECONDS = 2 * 3600
PRUNE = 86400
MAX_PATH = 4095
MAX_SMALL = 4096
MAX_FRAME = MB
MAX_ROWS = 150
MAX_GOALS = 1000
MAX_ANSWERS = 100  # whose files are gone
MAX_ALL_ANSWERS = 200  # then no request is served until files are deleted
CACHE = b".home/.cache"
ROOT = 0

ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
GOAL = re.compile(r"g[1-9][0-9]{0,3}")
GOAL_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
BOX = re.compile(r"[1-9]")
SNAPSHOT = re.compile(r"[0-9]{8}-[0-9]{8}T[0-9]{6}Z")
SHOWN_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
SHOWN_PATH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
OPS: dict[str, frozenset[str]] = {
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


def parse_json(data: bytes, keys: set[str] | None = None, version: int = 1) -> dict[str, Any]:
    """One JSON object: UTF-8, no repeated key, no float, no NaN; with ``keys``, exactly these and the version."""
    try:
        value = json.loads(data.decode(), object_pairs_hook=_pairs, parse_float=_no_number, parse_constant=_no_number)
    except (ValueError, RecursionError) as error:
        raise Bad(type(error).__name__) from None
    if not isinstance(value, dict):
        raise Bad("not an object")
    if keys is not None and (value.keys() != keys or type(value["v"]) is not int or value["v"] != version):
        raise Bad("keys")
    return value


def whole(value: Any) -> bool:
    """A whole number from 0 up to 2**62; True and False are not numbers."""
    return type(value) is int and 0 <= value < 2**62


def is_text(value: Any, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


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
    """Replace a file, for its owner only: a temporary name in the same folder, made durable, then a rename."""
    temporary = os.path.join(folder, f".{name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(temporary)  # It may be another user's, or have another mode.
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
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

    ``live`` says the source is the goal's files: they may change meanwhile, entries at its top that are not ours stay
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
    if value["id"] != name or not whole(value["time"]) or not is_text(value["goal"], GOAL):
        raise Bad("head")
    if op == "restore" and not (is_text(value["snapshot"], SNAPSHOT) and type(value["folder"]) is str):
        raise Bad("snapshot")
    return value


def folder_parts(text: str) -> list[str]:
    """The parts of a folder's path below a goal's files, or Stop."""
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


# ---- one goal, in a child that has become its user --------------------------------------------------------------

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
    "total_bytes": int,  # what this and all snapshots before it took
    "total_inodes": int,
}
ROW: dict[str, type] = {k: MANIFEST[k] for k in "id time reason files bytes opened skipped folders".split()}
SKIPPED = frozenset("pipe socket device cache not_ours unreadable gone too_deep too_many".split())


class Goal:
    """The snapshots of one goal. ``place`` is a handle of its folder in the work file system, or -1."""

    def __init__(self, store: str, place: int, now_ns: Callable[[], int]) -> None:
        self.store, self.place, self.now_ns = store, place, now_ns
        self.trash = os.path.join(store, "trash")
        self.snapshots: list[dict[str, Any]] = []  # oldest first
        self.unreadable = 0
        self.next = 1
        self.made = False  # whether a restore has made its folder

    def now(self) -> int:
        return self.now_ns() // 10**9

    def load(self) -> None:
        """Read the manifests. One that cannot be read is counted, and its snapshot is left alone; what an earlier run
        left half done goes to the trash."""
        os.makedirs(self.trash, mode=0o700, exist_ok=True)
        for name in sorted(os.listdir(self.store)):
            path = os.path.join(self.store, name)
            if name == "trash":
                continue
            if not SNAPSHOT.fullmatch(name):
                self._to_trash(path)
                continue
            self.next = max(self.next, int(name[:8]) + 1)
            try:
                manifest = parse_json(read_small(os.path.join(path, "manifest.json"), 64 * 1024), set(MANIFEST))
                if manifest["id"] != name or any(type(manifest[k]) is not kind for k, kind in MANIFEST.items()):
                    raise Bad("manifest")
                self.snapshots.append(manifest)
            except (Bad, OSError):
                self.unreadable += 1

    def rows(self) -> list[dict[str, Any]]:
        kept = self._kept()
        return [{k: m[k] for k in ROW} | {"kept": m["id"] in kept} for m in self.snapshots[::-1][:MAX_ROWS]]

    def _to_trash(self, path: str) -> None:
        """Take something out of the store at once; it is deleted afterwards."""
        number = 0
        while os.path.lexists(place := os.path.join(self.trash, f"{os.path.basename(path)}-{number}")):
            number += 1
        os.rename(path, place)

    def has_trash(self) -> bool:
        with os.scandir(self.trash) as listing:
            return any(listing)

    def clean(self, seconds: float = float("inf")) -> bool:
        """Delete what is in the trash, for so many seconds; True when there is more to do. Stop when some of it
        cannot be deleted."""
        end = time.monotonic() + seconds
        fd = os.open(self.trash, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            if not empty_folder(fd, lambda: time.monotonic() >= end):
                raise Stop("disk_error")
        finally:
            os.close(fd)
        return time.monotonic() >= end

    # -- which are kept -------------------------------------------------------

    def _kept(self) -> set[str]:
        """Snapshots that are never dropped: the newest, and the newest of reason ``session``."""
        sessions = [m["id"] for m in self.snapshots if m["reason"] == "session"]
        return {m["id"] for m in self.snapshots[-1:]} | set(sessions[-KEEP_SESSIONS:])

    def _others(self) -> list[dict[str, Any]]:
        kept = self._kept()
        return [m for m in self.snapshots if m["id"] not in kept]

    def _frees(self, what: str) -> int:
        """The most of ``bytes`` or ``inodes`` that dropping can free: what those that may be dropped took, and no more
        than what this goal's snapshots hold without the largest one that stays."""
        kept, total = self._kept(), "total_" + what
        took = held = 0
        for before, m in zip([None, *self.snapshots], self.snapshots):
            took_here = min(m[total] - before[total], m[what]) if before else m[what]
            held += took_here
            took += 0 if m["id"] in kept else took_here
        return min(took, held - max((m[what] for m in self.snapshots if m["id"] in kept), default=0))

    def _drop(self, manifest: dict[str, Any]) -> None:
        self._to_trash(os.path.join(self.store, manifest["id"]))
        self.snapshots.remove(manifest)

    def prune(self) -> None:
        """Drop what is older than the times snapshots are kept for, the oldest first and few at a time; and while
        those that may be dropped take more than half of the store, the oldest of them."""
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
        disk = os.statvfs(self.store)
        half, half_inodes = disk.f_blocks * disk.f_frsize // 2, disk.f_files // 2
        while others := self._others():
            if self._frees("bytes") <= half and self._frees("inodes") <= half_inodes:
                break
            self._drop(others[0])

    def _room(self, made: Counts, size: int) -> None:
        """Make sure that ``size`` bytes fit into the store: drop this goal's oldest as long as that can help, else
        Stop."""
        cleaned = False
        while True:
            disk = os.statvfs(self.store)
            free, inodes = disk.f_bavail * disk.f_frsize, disk.f_favail
            lacks_bytes, lacks_inodes = free - size < RESERVE, inodes < RESERVE_INODES
            if not lacks_bytes and not lacks_inodes:
                return
            if not cleaned:
                with contextlib.suppress(Stop):
                    self.clean()
                cleaned = True
                continue
            others = self._others()
            if not others or free + self._frees("bytes") - size < RESERVE:
                raise Stop("store_full")
            if inodes + self._frees("inodes") < RESERVE_INODES:
                raise Stop("store_full")
            self._drop(others[0])
            with contextlib.suppress(Stop):
                self.clean()
            after = os.statvfs(self.store)
            if lacks_bytes and after.f_bavail * after.f_frsize <= free or lacks_inodes and after.f_favail <= inodes:
                raise Stop("store_full")

    # -- snapshots ------------------------------------------------------------

    def _open_files(self) -> int:
        """A handle of the goal's files."""
        try:
            give_owner("files", self.place, 0o700)
            fd = open_folder("files", self.place)
        except OSError:
            raise Stop("work_no_access") from None
        if not own_entry(os.fstat(fd)):
            os.close(fd)
            raise Stop("work_no_access")
        return fd

    def take(self, reason: str) -> dict[str, Any]:
        """Take one snapshot of the files; Stop when it cannot be taken, and then nothing is left of it."""
        build, final = os.path.join(self.store, "new"), None
        work, earlier = -1, None
        try:
            work = self._open_files()
            started = self.now_ns()
            sync_disk(work)
            earlier = self._earlier()
            os.makedirs(os.path.join(build, "tree"), mode=0o700)
            manifest = self._build(build, work, earlier, reason, started)
            final = os.path.join(self.store, manifest["id"])
            os.rename(build, final)
            sync_folder(self.store)
        except (Stop, OSError, sqlite3.Error) as error:
            for path in (build, final):
                if path and os.path.lexists(path):
                    self._to_trash(path)
            raise Stop(code_of(error, "store_full")) from None
        finally:
            if work >= 0:
                os.close(work)
            if earlier:
                earlier[0].close()
                os.close(earlier[1])
        self.snapshots.append(manifest)
        with contextlib.suppress(OSError):  # The snapshot is there all the same.
            self.prune()
        return manifest

    def _earlier(self) -> tuple[Index, int] | None:
        """The newest snapshot, or None: then all is copied. One whose tree cannot be opened counts as unreadable."""
        if not self.snapshots:
            return None
        folder = os.path.join(self.store, self.snapshots[-1]["id"])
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
                work, tree, index, started=started, room=self._room, tick=lambda: None, live=True, earlier=earlier
            ).run()
        finally:
            index.close()
            os.close(tree)
        moment = started // 10**9
        last = self.snapshots[-1] if self.snapshots else {"total_bytes": 0, "total_inodes": 0}
        manifest = {
            "v": 1,
            "id": f"{self.next:08d}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(moment))}",
            "time": moment,
            "reason": reason,
            "total_bytes": last["total_bytes"] + count.new_bytes,
            "total_inodes": last["total_inodes"] + count.new_inodes,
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

    def restore(self, snapshot: str, folder: str, name: str) -> None:
        """Copy one folder of a snapshot into the new folder ``name`` of the files."""
        parts = folder_parts(folder)
        if snapshot not in {m["id"] for m in self.snapshots}:
            raise Stop("no_snapshot")
        opened = [self._open_files()]
        try:
            tree = os.path.join(self.store, snapshot, "tree")
            opened.append(os.open(tree, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
            try:
                opened.append(open_below(opened[1], parts))
            except OSError:
                raise Stop("not_found") from None
            source = opened[2]
            os.mkdir(name, 0o755, dir_fd=opened[0])
            self.made = True
            opened.append(open_folder(name, opened[0]))
            if parts:
                os.mkdir(parts[-1], 0o755, dir_fd=opened[-1])
                opened.append(open_folder(parts[-1], opened[-1]))
            self._copy_back(source, opened[-1], opened[0], top=bool(parts))
        except (OSError, sqlite3.Error) as error:
            raise Stop(code_of(error, "no_space")) from None
        finally:
            for fd in opened:
                os.close(fd)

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
            count = Copy(source, target, index, room=room, tick=lambda: None, top=top).run()
        finally:
            index.close()
            os.unlink(path)
        if count.skipped:
            raise Stop("unreadable")


# ---- parent and child -------------------------------------------------------------------------------------------

RESULT: dict[str, tuple[type, ...]] = {
    "code": (str, type(None)),
    "snapshot": (str, type(None)),
    "made": (bool,),
    "last": (int, type(None)),
    "count": (int,),
    "bytes": (int,),
    "unreadable": (int,),
    "more": (bool,),
    "rows": (list,),
}
CODES = frozenset(
    "work_no_access store_full no_space no_snapshot bad_folder not_found unreadable too_large disk_error".split()
)


def ids_of(goal: str) -> tuple[int, int]:
    """The user and the group of a goal's files."""
    return 20000 + int(goal[1:]), 20000 + int(goal[1:])


def become(user: int, group: int) -> None:
    """Become a goal's user for good: no groups, no rights, and never any again."""
    os.setgroups([])
    os.setresgid(group, group, group)
    os.setresuid(user, user, user)
    if os.getresuid() != (user,) * 3 or os.getresgid() != (group,) * 3 or os.getgroups():
        raise OSError(errno.EPERM, "not the goal's user")
    if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")  # PR_SET_NO_NEW_PRIVS
    end_with_parent()  # A change of user takes this back, so it comes last.


def end_with_parent() -> None:
    if ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")  # PR_SET_PDEATHSIG


def send_frame(fd: int, value: dict[str, Any]) -> None:
    """A length of four bytes and an object."""
    data = json.dumps(value, separators=(",", ":")).encode()
    view = memoryview(struct.pack(">I", len(data)) + data)
    while view:
        view = view[os.write(fd, view) :]


def recv_frame(read: Callable[[int], bytes]) -> dict[str, Any] | None:
    """What ``send_frame`` sent, or Bad; None at the end."""
    head = read(4)
    if not head:
        return None
    if len(head) < 4 or (size := struct.unpack(">I", head)[0]) > MAX_FRAME:
        raise Bad("frame")
    return parse_json(read(size))


def read_result(value: dict[str, Any]) -> dict[str, Any]:
    """What a child may say at its end, or Bad: it has read what a command wrote."""
    if value.keys() != RESULT.keys() or any(type(value[k]) not in kinds for k, kinds in RESULT.items()):
        raise Bad("result")
    numbers = [value["count"], value["bytes"], value["unreadable"], value["last"] or 0]
    if not all(whole(number) for number in numbers) or not (value["code"] is None or value["code"] in CODES):
        raise Bad("result")
    if not (value["snapshot"] is None or SNAPSHOT.fullmatch(value["snapshot"])) or len(value["rows"]) > MAX_ROWS:
        raise Bad("result")
    for row in value["rows"]:
        if type(row) is not dict or row.keys() != ROW.keys() | {"kept"} or type(row["kept"]) is not bool:
            raise Bad("row")
        if any(type(row[k]) is not kind for k, kind in ROW.items()) or not SNAPSHOT.fullmatch(row["id"]):
            raise Bad("row")
        numbers = [row["time"], row["files"], row["bytes"], row["opened"], *row["skipped"].values()]
        if row["reason"] not in ("timer", "session") or not row["skipped"].keys() <= SKIPPED:
            raise Bad("row")
        if not all(whole(number) for number in numbers) or len(row["folders"]) > 30:
            raise Bad("row")
        if not all(is_text(name, SHOWN_NAME) for name in row["folders"]):
            raise Bad("row")
    return value


# ---- the keeper -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    """The folders."""

    work: str = "/work"
    store: str = "/store"
    status: str = "/status"
    requests: str = "/conf/keeper"
    boxes: str = "/boxes"

    @staticmethod
    def from_env(env: dict[str, str]) -> Config:
        names = ("work", "store", "status", "requests", "boxes")
        return Config(**{name: env[f"KEEPER_{name.upper()}"] for name in names if env.get(f"KEEPER_{name.upper()}")})


def own_file_system(config: Config) -> bool:
    """Whether the store is a file system of its own: told by device numbers."""
    try:
        others = {os.stat(path).st_dev for path in ("/", config.work, config.status)}
        return os.stat(config.store).st_dev not in others
    except OSError:
        return False


@dataclass
class Known:
    """What the parent knows of a goal from its last child."""

    last: int | None = None
    count: int = 0
    bytes: int = 0
    unreadable: int = 0
    more: bool = False
    aside: bool = False  # the number is another goal's now
    listed: str | None = None  # a digest of the list that was written; the list itself is not held
    problem: dict[str, Any] | None = None
    tried: int = 0


class Keeper:
    """The parent: the state, the requests, the status, and which child is next. ``start`` once, then ``step``."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.goals = os.path.join(config.store, "goals")
        self.state: dict[str, Any] = {"v": 2, "disk": None, "goals": {}, "answers": {}}
        self.known: dict[str, Known] = {}
        self.odd = 0
        self.ready = False
        self.broken: str | None = None
        self.problem: dict[str, Any] | None = None
        self.doing = "idle"
        self.beaten = float("-inf")
        self.unsaved = False

    def now_ns(self) -> int:
        return time.time_ns()

    def now(self) -> int:
        return self.now_ns() // 10**9

    # -- start ----------------------------------------------------------------

    def take_status_folder(self) -> None:
        """The status folder is root's alone, also one that an earlier keeper wrote as another user."""
        fd = os.open(self.config.status, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            st, path = os.fstat(fd), f"/proc/self/fd/{fd}"
            if (st.st_uid, st.st_gid) != (ROOT, os.getegid()):
                os.chown(path, ROOT, os.getegid())
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.chmod(path, 0o700)
        finally:
            os.close(fd)

    def start(self) -> None:
        """Read the state; nothing is ready before that."""
        os.umask(0)
        raise_open_files()
        self._write_status()
        try:
            self._load_state()
            for answer in self.state["answers"].values():
                if answer["state"] == "running":
                    answer.update(state="failed", code="interrupted", time=self.now())
            self._save_state()
        except (Bad, KeyError, TypeError, AttributeError):
            return self.give_up("state_damaged")
        except OSError:
            return self.give_up("disk_error")

    def give_up(self, code: str) -> None:
        """Say that nothing is done any more, and why."""
        self.broken, self.ready, self.doing = code, False, "error"
        self.state.update(answers={})
        self.known = {}
        self.problem = said(self.problem, code, self.now())
        self._write_status()

    def _load_state(self) -> None:
        os.makedirs(self.goals, mode=0o711, exist_ok=True)
        try:
            data = read_small(os.path.join(self.config.store, "state.json"), 4 * MB)
        except FileNotFoundError:
            with os.scandir(self.goals) as listing:
                if any(listing) or self._places():
                    raise Bad("there are goals, or snapshots of them, but no state") from None
            return
        state = parse_json(data, {"v", "disk", "goals", "answers"}, version=2)
        if not (state["disk"] is None or type(state["disk"]) is str):
            raise Bad("disk")
        for goal, entry in state["goals"].items():
            if (
                not is_text(goal, GOAL)
                or entry.keys() != {"id", "stamp", "pruned"}
                or not is_text(entry["id"], GOAL_ID)
            ):
                raise Bad("goal")
            if not (entry["stamp"] is None or whole(entry["stamp"])) or not whole(entry["pruned"]):
                raise Bad("goal")
        if any(answer["id"] != name or type(answer["state"]) is not str for name, answer in state["answers"].items()):
            raise Bad("answers")
        self.state = state
        for goal in [goal for goal in state["goals"] if not self._has_store(goal)]:
            del state["goals"][goal]
        self.known = {goal: Known() for goal in state["goals"]}

    def _save_state(self) -> None:
        self.unsaved = True
        write_small(self.config.store, "state.json", self.state)
        self.unsaved = False

    # -- status ---------------------------------------------------------------

    def beat(self) -> None:
        """Called often, also while a child works: write the status every 15 seconds."""
        if time.monotonic() - self.beaten >= BEAT:
            self._write_status()

    def _write_status(self) -> None:
        self.beaten = time.monotonic()
        try:
            disk = os.statvfs(self.config.store)
            store = {"size": disk.f_blocks * disk.f_frsize, "free": disk.f_bavail * disk.f_frsize}
        except OSError:
            store = {"size": 0, "free": 0}
        newest = sorted(self.known.items(), key=lambda item: -(item[1].last or 0))
        goals = {
            goal: {
                "last": known.last,
                "snapshots": known.count,
                "bytes": known.bytes,
                "unreadable": known.unreadable,
                "problem": known.problem,
            }
            for goal, known in newest[:MAX_GOALS]
        }
        status = {
            "v": 2,
            "time": self.now(),
            "ready": self.ready,
            "doing": self.doing,
            "problem": self.problem,
            "store": store,
            "odd": self.odd,
            "more": len(newest) - len(goals),
            "goals": goals,
            "answers": list(self.state["answers"].values()),
        }
        write_small(self.config.status, "status.json", status)

    # -- the loop -------------------------------------------------------------

    def step(self) -> bool:
        """One round: one request, else one goal's snapshot that is due, else some cleaning; True when there is more."""
        self.beat()
        more, worked, told = False, True, (self.ready, self.odd, self.problem)
        if not self.broken and not own_file_system(self.config):
            self.give_up("store_shared")
        if self.broken:
            return more
        try:
            if self.unsaved:
                self._save_state()
            places = self._places()
            if not self._disk_is_ours():
                return more
            self.ready, self.problem = True, None
            self._set_aside(places)
            request = self._next_request()
            if request is not None:
                self._serve(request)
            elif (goal := self._not_looked()) is not None:
                self._child(goal, "look")
                more = True
            elif (goal := self._due(places)) is not None:
                self.known.setdefault(goal, Known()).tried = self.now()
                self._snapshot(goal, "timer")
            elif (goal := next((g for g, k in self.known.items() if k.more and not k.aside), None)) is not None:
                self.doing = "cleaning"
                self._write_status()
                more = self._child(goal, "clean")["more"]
            elif (goal := self._to_prune()) is not None:
                self.state["goals"][goal]["pruned"] = self.now()
                self._save_state()
                self._child(goal, "prune")
            else:
                worked = False
        except Stop:
            pass  # The goal's row says why; the next try is in 30 minutes.
        except OSError as error:
            self.problem = said(self.problem, code_of(error, "store_full"), self.now())
        finally:
            self.doing = "idle"
            if (worked and not more) or told != (self.ready, self.odd, self.problem):
                self._write_status()
        return more

    def _set_aside(self, places: dict[str, tuple[str, int]]) -> None:
        """A number whose folder is another goal's now: nothing of the one before is read, shown or written."""
        for goal, (goal_id, _) in places.items():
            entry, known = self.state["goals"].get(goal), self.known.get(goal)
            other = entry is not None and entry["id"] != goal_id and self._has_store(goal)
            if other and (known is None or not known.aside):
                self.known[goal] = Known(aside=True, problem=said(None, "other_goal", self.now()))
                self._write_list(goal, [])
            elif not other and known is not None and known.aside:
                self.known[goal] = Known()

    def _not_looked(self) -> str | None:
        """A goal whose snapshots no child has listed since the start."""
        mine = (goal for goal, known in self.known.items() if known.listed is None and not known.aside)
        return next((goal for goal in mine if self._has_store(goal)), None)

    def _to_prune(self) -> str | None:
        """A goal whose snapshots were not looked through for old ones for a day."""
        now = self.now()
        for goal, entry in self.state["goals"].items():
            known = self.known.get(goal)
            if not 0 <= now - entry["pruned"] < PRUNE and known is not None and not known.aside:
                if self._has_store(goal):
                    return goal
        return None

    def _disk_is_ours(self) -> bool:
        """Whether the work file system is the one that is remembered; it is, with the first goal."""
        try:
            disk = str(os.statvfs(self.config.work).f_fsid)
        except OSError:
            disk = None
        if disk is not None and (self.state["disk"] is None or not self.state["goals"]):
            self.state["disk"] = disk
        if disk is None or self.state["disk"] != disk:
            self.ready = False
            self.problem = said(self.problem, "work_no_access" if disk is None else "work_replaced", self.now())
        return disk is not None and self.state["disk"] == disk

    # -- the goals' folders, by handle -------------------------------------------

    def _places(self) -> dict[str, tuple[str, int]]:
        """The goals that have a finished folder, and the id and the stamp of each."""
        found: dict[str, tuple[str, int]] = {}
        self.odd = 0
        try:
            with os.scandir(self.config.work) as listing:
                names = [entry.name for entry in listing if GOAL.fullmatch(entry.name)]
        except OSError:
            return found
        for name in names:
            try:
                fd, goal_id, stamp = self._open_place(name)
                os.close(fd)
                found[name] = (goal_id, stamp)
            except Stop:
                self.odd += 1
        return found

    def _open_place(self, goal: str) -> tuple[int, str, int]:
        """A handle of a goal's folder that is finished, the goal's id and the stamp. Nothing in it but the id, which
        is root's, is opened."""
        fd = -1
        try:
            work = os.open(self.config.work, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                fd = os.open(goal, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=work)
                same_disk = os.fstat(fd).st_dev == os.fstat(work).st_dev
            finally:
                os.close(work)
            st = os.fstat(fd)
            if not same_disk or (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (ROOT, ids_of(goal)[1], 0o710):
                raise Bad("not finished")
            text = os.stat("id", dir_fd=fd, follow_symlinks=False)
            if text.st_uid != ROOT or stat.S_IMODE(text.st_mode) != 0o600:
                raise Bad("id")
            goal_id = read_small("id", 37, fd).decode("ascii")
            if goal_id[-1:] != "\n" or not GOAL_ID.fullmatch(goal_id[:-1]):
                raise Bad("id")
            return fd, goal_id[:-1], st.st_mtime_ns
        except (OSError, ValueError):
            if fd >= 0:
                os.close(fd)
            raise Stop("wrong_goal") from None

    def _has_store(self, goal: str) -> bool:
        return os.path.lexists(os.path.join(self.goals, goal))

    def _own_store(self, goal: str, goal_id: str) -> None:
        """Make sure that the store's folder of this number is this goal's. An entry without a folder is forgotten."""
        path, entry = os.path.join(self.goals, goal), self.state["goals"].get(goal)
        if self._has_store(goal):
            if entry is None or entry["id"] != goal_id:
                raise Stop("other_goal")
        else:
            # The entry first: a folder is never without one.
            self.state["goals"][goal] = {"id": goal_id, "stamp": None, "pruned": self.now()}
            self._save_state()
            os.mkdir(path, 0o700)
            sync_folder(self.goals)
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if st.st_uid == ROOT:
                os.chown(f"/proc/self/fd/{fd}", *ids_of(goal))
                st = os.fstat(fd)
            if (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (*ids_of(goal), 0o700):
                raise Stop("disk_error")
        finally:
            os.close(fd)

    def _running(self) -> set[str]:
        """The goals a box says it runs commands of now."""
        found: set[str] = set()
        try:
            names = [name for name in os.listdir(self.config.boxes) if BOX.fullmatch(name)]
        except OSError:
            return found
        for name in names:
            try:
                data = read_small(os.path.join(self.config.boxes, name, "place.json"))
                value = parse_json(data, {"v", "box", "time", "address", "goal", "running"})
            except (Bad, OSError):
                continue
            if not whole(value["time"]) or not whole(value["running"]) or not is_text(value["goal"], GOAL):
                continue
            if value["running"] > 0 and value["time"] >= self.now() - PLACE_OLD:
                found.add(value["goal"])
        return found

    def _due(self, places: dict[str, tuple[str, int]]) -> str | None:
        """The goal whose snapshot is due and whose newest is the oldest. A time that lies ahead holds nothing up."""
        now, running = self.now(), self._running()
        due: list[tuple[int, str]] = []
        for goal, (_, stamp) in places.items():
            known, entry = self.known.get(goal, Known()), self.state["goals"].get(goal)
            if known.aside or 0 <= now - known.tried < INTERVAL or 0 <= now - (known.last or 0) < INTERVAL:
                continue
            if entry is None or entry["stamp"] != stamp or goal in running:
                due.append((known.last or 0, goal))
        return min(due)[1] if due else None

    # -- children ---------------------------------------------------------------

    def _child(self, goal: str, op: str, place: int = -1, **more: Any) -> dict[str, Any]:
        """Let a child that has become the goal's user do ``op``; its result. Stop when it ended without one."""
        known = self.known.setdefault(goal, Known())
        r, w = os.pipe()
        parent = os.getpid()
        try:
            pid = os.fork()
        except OSError:
            os.close(r)
            os.close(w)
            raise
        if pid == 0:
            code = 1
            try:
                keep = {w, place}
                for fd in set(range(3, 256)) - keep:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                become(*ids_of(goal))
                if os.getppid() == parent:
                    send_frame(w, self._in_child(goal, op, place, more))
                    code = 0
            finally:
                os._exit(code)
        os.close(w)
        end = time.monotonic() + CHILD_SECONDS
        result: dict[str, Any] | None = None
        try:
            frame = recv_frame(lambda size: self._read(r, size, end))
            result = read_result(frame) if frame is not None else None
        except Bad:
            pass
        finally:
            os.close(r)
            os.kill(pid, signal.SIGKILL)  # Whatever it still does: it has said all there is to say.
            os.waitpid(pid, 0)
        if result is None:
            known.problem = said(known.problem, "interrupted", self.now())
            known.listed, known.more = known.listed or "", False
            raise Stop("interrupted")
        listed = hashlib.sha256(json.dumps(result["rows"]).encode()).hexdigest()
        known.last, known.count, known.bytes = result["last"], result["count"], result["bytes"]
        known.unreadable, known.more = result["unreadable"], result["more"]
        if result["code"] is not None and op != "restore":
            known.problem = said(known.problem, result["code"], self.now())
        elif op == "take":
            known.problem = None
        if listed != known.listed and self._write_list(goal, result["rows"]):
            known.listed = listed
        return result

    def _write_list(self, goal: str, rows: list[dict[str, Any]]) -> bool:
        """The list of a goal's snapshots. When it cannot be written, what was done is done all the same."""
        value = {"v": 1, "goal": goal, "time": self.now(), "snapshots": rows}
        try:
            write_small(self.config.status, f"snapshots-{goal}.json", value)
        except OSError:
            return False
        return True

    def _read(self, fd: int, size: int, end: float) -> bytes:
        """So many bytes of a child, or fewer at its end or when its time is up; the status goes on meanwhile."""
        data = b""
        while len(data) < size and time.monotonic() < end:
            self.beat()
            if not select.select([fd], [], [], 1.0)[0]:
                continue
            part = os.read(fd, min(65536, size - len(data)))
            if not part:
                break
            data += part
        return data

    def _in_child(self, goal: str, op: str, place: int, more: dict[str, Any]) -> dict[str, Any]:
        work = Goal(os.path.join(self.goals, goal), place, self.now_ns)
        code = snapshot = None
        left = False
        try:
            work.load()
            if op == "take":
                snapshot = work.take(more["reason"])["id"]
            elif op == "restore":
                work.restore(more["snapshot"], more["folder"], more["name"])
                snapshot = more["snapshot"]
            elif op == "clean":
                left = work.clean(CLEAN_SECONDS)
            elif op == "prune":
                work.prune()
        except (Stop, OSError, sqlite3.Error) as error:
            code = code_of(error, "store_full")
        newest = work.snapshots[-1] if work.snapshots else {"time": None, "bytes": 0}
        return {
            "code": code,
            "snapshot": snapshot,
            "made": work.made,
            "last": newest["time"],
            "count": len(work.snapshots),
            "bytes": newest["bytes"],
            "unreadable": work.unreadable,
            "more": left or (op != "clean" and work.has_trash()),
            "rows": work.rows(),
        }

    def _snapshot(self, goal: str, reason: str) -> str:
        """Take a snapshot of a goal; returns its name."""
        place, goal_id, stamp = self._open_place(goal)
        try:
            self._own_store(goal, goal_id)
            self.doing = "snapshot"
            self._write_status()
            result = self._child(goal, "take", place, reason=reason)
        except Stop as stop:
            known = self.known.setdefault(goal, Known())
            known.problem = said(known.problem, stop.code, self.now())
            raise
        finally:
            os.close(place)
        if result["code"] is not None:
            raise Stop(result["code"])
        self.state["goals"][goal]["stamp"] = stamp
        with contextlib.suppress(OSError):  # It is saved in the next round; the snapshot is there.
            self._save_state()
        return result["snapshot"]

    # -- requests -------------------------------------------------------------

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
                    if not is_text(name, ID) or dot + kind != ".json" or name in answers:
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
        """The request, or one whose code says why it is refused."""
        try:
            request = read_request(read_small(name + ".json", MAX_SMALL, folder), name)
        except FileNotFoundError:
            raise
        except (Bad, OSError):
            return {"id": name, "op": None, "goal": None, "code": "malformed"}
        if request["time"] < self.now() - STALE:
            return {**request, "code": "stale"}
        if request["time"] > self.now() + AHEAD:
            return {**request, "code": "ahead"}
        return request

    def _answer(self, request: dict[str, Any], state: str, code: str | None = None, **more: Any) -> None:
        answer = {"id": request["id"], "op": request["op"], "goal": request["goal"], "state": state, "code": code}
        answer |= {"time": self.now(), "snapshot": None, "folder": None, **more}
        if answer["folder"] is not None and not SHOWN_PATH.fullmatch(answer["folder"]):
            answer["folder"] = None
        self.state["answers"][request["id"]] = answer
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
        work = {"session_start": self._session_start, "restore": self._restore}
        begun: dict[str, Any] = {}
        try:
            more = work[request["op"]](request, begun)
        except (Stop, OSError) as error:
            self._answer(request, "failed" if begun else "refused", code_of(error, "no_space"), **begun)
        else:
            self._answer(request, "done", **more)

    def _session_start(self, request: dict[str, Any], begun: dict[str, Any]) -> dict[str, Any]:
        return {"snapshot": self._snapshot(request["goal"], "session")}

    def _restore(self, request: dict[str, Any], begun: dict[str, Any]) -> dict[str, Any]:
        goal = request["goal"]
        parts = folder_parts(request["folder"])
        place, goal_id, _ = self._open_place(goal)
        try:
            if not self._has_store(goal):
                raise Stop("no_snapshot")
            self._own_store(goal, goal_id)
            self.doing = "restore"
            self._write_status()
            name = f"restored-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(self.now()))}-{request['id']}"
            told = {"snapshot": request["snapshot"], "folder": "/".join([name, *parts[-1:]])}
            self._answer(request, "running", **told)
            begun |= told
            result = self._child(
                goal, "restore", place, snapshot=request["snapshot"], folder=request["folder"], name=name
            )
        finally:
            os.close(place)
        if result["code"] is not None:
            if not result["made"]:
                begun.clear()
            raise Stop(result["code"])
        return begun


def said(problem: dict[str, Any] | None, code: str, now: int) -> dict[str, Any]:
    """A problem, since when: the time stays while it is the same."""
    return problem if problem is not None and problem["code"] == code else {"code": code, "since": now}


def main() -> int:
    """Run until the container is stopped."""
    config = Config.from_env(dict(os.environ))
    keeper = Keeper(config)
    try:
        keeper.take_status_folder()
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
        except (OSError, Stop) as error:
            print(f"keeper: {type(error).__name__}", file=sys.stderr, flush=True)
        if not more:
            time.sleep(2)
    print(f"keeper: {keeper.broken}", file=sys.stderr, flush=True)
    return 1  # The container is started again, and that looks at the folders again.


if __name__ == "__main__":
    sys.exit(main())
