"""The command server of one box. Standard library only; it runs alone in its container.

There are several boxes. A goal is named ``g12`` and has a user of its own, 20000 and its number. A box holds one goal
at a time, and a goal is held when ``hold`` was answered: from then on its commands run here, as its user.

One request per connection of a unix socket that only root may open (``nous/box/protocol.py`` is the other side and
says what the frames hold). Six operations:

- ``hold``: take a goal. While this box holds another one that is in use, or was within ``HOLD_SECONDS``: ``taken``.
  When that one is idle the server answers ``switching`` and ends, and the container starts again without its
  processes, its ``/tmp`` and its shared memory;
- ``run``: one shell command of the held goal, in its folder;
- ``run_relay``: a command with a temporary loopback HTTP endpoint and a token valid only for that command.
  A child of its supervisor forwards bounded authenticated JSON requests over the app's socket;
- ``keep``: the bytes of one regular file of the held goal's folder;
- ``put``: stage a bounded service result as the goal's user and publish it when the client confirms;
- ``health``: whether the server takes commands now, which checks have not passed, and what it holds.

The server process is single-threaded: it reads the requests itself and forks one **supervisor** per ``run`` and
``keep``. A run's supervisor is the reaper of everything below it (``PR_SET_CHILD_SUBREAPER``), so a process that
leaves its session or loses its parent stays its descendant. When the command ends, its time is up, the connection
closes or the free space falls below the floor, the supervisor kills every descendant and waits until it has no child
left; only then does it answer. Where that cannot be done, or the supervisor itself ends in any other way, the server
exits, and the container with it.

Any byte after the request, and the end of the stream (a half-closed connection too), cancels the command: a client
keeps its sending side open until it has the answer.

Commands are refused (``closed``) from the start until the first round of checks has passed, when a check fails, and
when the last round is older than ``CHECK_AGE``. The limits of a command travel in its request.

The folders of the work file system, made here and nowhere else, through handles:

- ``/work``: root's, 0711.
- ``/work/g12``: root's, the goal's group, 0710. It is finished when it is that. Its time is set before a command of the
  goal starts and after it has ended; the keeper reads it.
- ``/work/g12/id``: root's, 0600: the goal's id and a newline, written once. A goal with another id is ``other_goal``.
- ``/work/g12/files``: the goal's. All that its commands write.

Files in the status folder, each replaced in one step:

- ``place.json``, read by the gate, the relay and the keeper:
  ``{"v": 1, "box": 1, "time": 0, "address": "192.0.2.3/24", "goal": "g12", "running": 0}``. ``goal`` is what this box
  holds, or null; ``address`` its own on its network, or null. With null before the server listens, with the goal before
  ``hold`` is answered, with the count before a command's process exists and after it has ended.
- ``box.json``, for the application's screen: what ``health`` answers, and when it was written.

One file is read: the keeper's ``status.json``. Without a keeper that is ready no command runs.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import hmac
import ipaddress
import json
import os
import re
import resource
import select
import selectors
import signal
import socket
import stat
import struct
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

VERSION = 2
MAX_REQUEST = 1024 * 1024
MAX_COMMAND = 131_071  # bytes: the longest one argument of a program may be
MAX_SERVICE = 10 * 1024 * 1024
MAX_KEEP = 50 * 1024 * 1024
KEEP_PIECE = 1024 * 1024
HEAD, TAIL = 40_000, 60_000  # what is kept of each stream, in bytes
MAX_SECONDS = 1800
MAX_COMMANDS = 8
KEEP_PLACES = 2  # apart from the places of commands
MAX_PENDING = 16
REQUEST_SECONDS = 5.0
DRAIN_SECONDS = 1.0
SWEEP_SECONDS = 10.0
NEWEST, MANY_DEAD = 1000, 2000  # of what is below a supervisor: looked at each time; left uncollected
CHECK_EVERY, CHECK_AGAIN, CHECK_AGE, CHECK_SECONDS = 180.0, 15.0, 600.0, 60.0
# Longer than the kernel takes to say that nobody on the link has an address (about 3 s): only a packet that was
# dropped ends in a timeout.
CONNECT_SECONDS = 5.0
PLACE_EVERY = 30.0
COMMAND_NICE = 15
MAX_FILE_BYTES = 2 << 30
NOT_CLEAN = 3  # the exit status of a supervisor that could not end everything below it
HOLD_SECONDS = 120.0  # a goal keeps its box this long after its last use
LEAVE_SECONDS = 2.0  # for the requests that are there when the box is given up
ROOT = 0
USERS = 20_000
KEEPER_BYTES = 256 * 1024
KEEPER_AGE, KEEPER_AHEAD = 600, 60

_TASK = range(1, 1000)
_GOAL = re.compile(r"g[1-9][0-9]{0,3}")
_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")  # as the relay's
# Passes below the floor: one rm, with nothing a shell would do besides.
_RM = re.compile(r"rm [^;&|<>$`()\\\n\r]*")

_libc = ctypes.CDLL(None, use_errno=True) if sys.platform == "linux" else None


@dataclass(frozen=True)
class Config:
    """Where things are, and the host's values. An empty host value closes the server."""

    work: str = "/work"
    sock_dir: str = "/run/nous-box"
    status: str = "/status"  # written by this server
    keeper: str = "/keeper"  # the keeper's status folder, mounted read-only
    shm: str = "/dev/shm"
    ipc: str = "/proc/sys/kernel"
    tmp: str = "/tmp"
    number: int = 0  # which box this is
    work_max_gb: int = 0
    shared_max_bytes: int = 1 << 20  # of each kind of memory that outlives the process that made it
    canary_port: int = 0  # a port of the server's own that the network must keep this container from
    server: str = ""  # an address of the server, asked for through the gate
    probe_public: str = ""  # address:port outside
    probe_name: str = ""
    gate: str = "gate:3128"
    code_host: str = ""  # the code host whose addresses git asks the relay for; empty: none
    relay: str = "relay:8080"

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Config:
        def whole(name: str) -> int:
            text = env.get(name, "")
            return int(text) if text.isascii() and text.isdigit() else 0

        return cls(
            number=whole("BOX_NUMBER"),
            work_max_gb=whole("BOX_WORK_MAX_GB"),
            canary_port=whole("BOX_CANARY_PORT"),
            server=env.get("BOX_SERVER", ""),
            probe_public=env.get("BOX_PROBE_PUBLIC", ""),
            probe_name=env.get("BOX_PROBE_NAME", ""),
            code_host=host if _HOST.fullmatch(host := env.get("BOX_CODE_HOST", "")) else "",
        )


# ---- frames -----------------------------------------------------------------------------------------------------


def frame(obj: object) -> bytes:
    data = json.dumps(obj).encode()
    return struct.pack(">I", len(data)) + data


def send(conn: socket.socket, data: bytes, seconds: float = 5.0) -> bool:
    try:
        conn.settimeout(seconds)
        conn.sendall(data)
        return True
    except OSError:
        return False


def refusal(code: str, why: list[str] | None = None) -> bytes:
    return frame({"v": VERSION, "refused": code, **({"why": why} if why else {})})


class BadRequest(ValueError):
    pass


def _whole(value: object, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise BadRequest
    return value


def _text(value: object, longest: int) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise BadRequest
    try:
        if len(value.encode()) > longest:
            raise BadRequest
    except UnicodeEncodeError as exc:  # half a character
        raise BadRequest from exc
    return value


_KEYS = {
    "health": set(),
    "hold": {"goal", "id"},
    "run": {"goal", "task", "command", "cwd", "timeout", "limits"},
    "keep": {"goal", "task", "path"},
    "put": {"goal", "id", "task", "name", "size", "sha256", "floor_mb", "work_floor_mb"},
}
_LIMIT_KEYS = {"commands", "floor_mb", "work_floor_mb"}
_KEYS["run_relay"] = _KEYS["run"] | {"id", "key_env", "base_env", "auth_header"}
_RESERVED_ENV = frozenset(
    "LD DYLD PATH GIT SSH PYTHON NODE NPM BASH ENV HTTP HTTPS ALL NO AWS KUBERNETES DOCKER NOUS CI SSL".split()
)


def parse(data: bytes) -> dict:
    """The request in ``data``, every field of it checked, or BadRequest."""
    try:
        req = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise BadRequest from exc
    if not isinstance(req, dict) or req.get("v") != VERSION or not isinstance(req.get("op"), str):
        raise BadRequest
    keys = _KEYS.get(req["op"])
    if req["op"] == "run_relay" and "allow_get" in req:
        if req["allow_get"] is not True:
            raise BadRequest
        keys = keys | {"allow_get"}
    if req["op"] == "run_relay" and "methods" in req:
        methods = req["methods"]
        if (
            "allow_get" in req or not isinstance(methods, list) or not 1 <= len(methods) <= 32
            or (methods != ["*"] and (not all(map(relay_http_method, methods)) or len(set(methods)) != len(methods)))
        ):
            raise BadRequest
        keys = keys | {"methods"}
    if keys is None or set(req) != keys | {"v", "op"}:
        raise BadRequest
    if req["op"] == "health":
        return req
    if not isinstance(req["goal"], str) or not _GOAL.fullmatch(req["goal"]):
        raise BadRequest
    if req["op"] == "hold":
        if not isinstance(req["id"], str) or not _ID.fullmatch(req["id"]):
            raise BadRequest
        return req
    _whole(req["task"], _TASK.start, _TASK.stop - 1)
    if req["op"] == "run_relay":
        if (
            not _ID.fullmatch(_text(req["id"], 36))
            or not re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:API_KEY|TOKEN|SECRET)", _text(req["key_env"], 64))
            or not re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:BASE_URL|API_BASE)", _text(req["base_env"], 64))
            or any(req[k].split("_", 1)[0] in _RESERVED_ENV for k in ("key_env", "base_env"))
            or _text(req["auth_header"], 32).lower() not in ("authorization", "x-api-key", "x-goog-api-key")
        ):
            raise BadRequest
    if req["op"] == "put":
        if not (
            _ID.fullmatch(_text(req["id"], 36))
            and re.fullmatch(r"service-[0-9a-f]{32}-[0-9a-f]{24}\.[a-z0-9]{1,12}", _text(req["name"], 96))
            and re.fullmatch(r"[0-9a-f]{64}", _text(req["sha256"], 64))
        ):
            raise BadRequest
        _whole(req["size"], 1, MAX_SERVICE)
        _whole(req["floor_mb"], 0, 1 << 24)
        _whole(req["work_floor_mb"], 0, 1 << 24)
        return req
    if req["op"] == "keep":
        _text(req["path"], 1024)
        return req
    _text(req["command"], MAX_COMMAND)
    _text(req["cwd"], 1024)
    _whole(req["timeout"], 1, MAX_SECONDS)
    limits = req["limits"]
    if not isinstance(limits, dict) or set(limits) != _LIMIT_KEYS:
        raise BadRequest
    _whole(limits["commands"], 1, MAX_COMMANDS)
    _whole(limits["floor_mb"], 0, 1 << 24)
    _whole(limits["work_floor_mb"], 0, 1 << 24)
    return req


# ---- processes --------------------------------------------------------------------------------------------------


def subreaper() -> None:
    if _libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "prctl")


def processes() -> dict[int, int]:
    """Every process and its parent."""
    out: dict[int, int] = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as f:
                out[int(name)] = int(f.read().rpartition(b")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    return out


def below(root: int, table: dict[int, int]) -> list[int]:
    """The processes below ``root``."""
    children: dict[int, list[int]] = {}
    for pid, parent in table.items():
        children.setdefault(parent, []).append(pid)
    out: list[int] = []
    todo = [root]
    while todo:
        for pid in children.get(todo.pop(), ()):
            out.append(pid)
            todo.append(pid)
    return out


def kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def reap(most: int = 1000) -> dict[int, int]:
    """Collect dead children, at most so many at a time: their pids and wait statuses."""
    out: dict[int, int] = {}
    while len(out) < most:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        if pid == 0:
            break
        out[pid] = status
    return out


def has_children() -> bool:
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return False
    return True


def children(pid: int) -> list[int]:
    """The children of a process, the newest last. Empty on a kernel that does not list them."""
    out: list[int] = []
    with contextlib.suppress(OSError):
        for task in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{task}/children", "rb") as f:
                out += map(int, f.read().split())
    return out


def look() -> tuple[int, bool]:
    """Kill what is below this process, the newest first: how many it has, and whether one was still alive.

    The group of each is killed too, a dead one's as well: that reaches every process of the group at once, also one
    that is being made. A child that is not collected keeps its number, so nobody else can have it.
    """
    me, own = os.getpid(), os.getpgrp()
    found = children(me) or below(me, processes())
    for pid in reversed(found[-NEWEST:]):
        kill(pid)
    groups, todo = {0, 1, own}, []
    for pid in reversed(found[-NEWEST:]):
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                state, _, group = f.read().rpartition(b")")[2].split()[:3]
        except (OSError, ValueError):
            continue
        if int(group) not in groups:
            groups.add(int(group))
            with contextlib.suppress(OSError):
                os.killpg(int(group), signal.SIGKILL)
        if state not in (b"Z", b"X"):
            todo.append(pid)
    alive = bool(todo)
    while todo:
        for pid in children(todo.pop()):
            kill(pid)
            todo.append(pid)
    return len(found), alive


def sweep(seconds: float = SWEEP_SECONDS) -> bool:
    """End everything below this process. True only when no child is left: what loses its parent becomes one.

    While something is alive the dead are not collected, up to a number: they keep their places among the processes
    the container may have, and so leave none for new ones.
    """
    end = time.monotonic() + seconds
    looks = 0
    while True:
        looks += 1
        count, alive = look()
        if not alive or count > MANY_DEAD:
            reap(max(1000, 2 * count))
            if not has_children():
                return True
        if looks >= 3 and time.monotonic() > end:  # one look can take long on a machine short of memory
            return False
        time.sleep(0.001)


# ---- the folders ------------------------------------------------------------------------------------------------


def user_of(goal: str) -> int:
    return USERS + int(goal[1:])


def files_of(cfg: Config, goal: str) -> str:
    return f"{cfg.work}/{goal}/files"


def owned(st: os.stat_result, user: int, group: int) -> bool:
    return (st.st_uid, st.st_gid) == (user, group)


def give(fd: int, user: int, group: int) -> None:
    os.fchown(fd, user, group)


class OtherGoal(Exception):
    """The folder of this number is another goal's."""


@contextlib.contextmanager
def opened(name: str, at: int | None = None) -> Iterator[int]:
    """A handle of a folder, not through a link."""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=at)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def opened_work(cfg: Config) -> Iterator[int]:
    """The work folder, which is root's and which nobody else lists."""
    with opened(cfg.work) as work:
        st = os.fstat(work)
        if not owned(st, ROOT, ROOT):
            raise PermissionError(errno.EPERM, "the work folder is not root's")
        if stat.S_IMODE(st.st_mode) != 0o711:
            os.fchmod(work, 0o711)
        yield work


def has_files(top: int, user: int) -> bool:
    try:
        st = os.stat("files", dir_fd=top, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(st.st_mode) and owned(st, user, user)


def read_id(top: int) -> str | None:
    """The id in a goal's folder; None when there is none, or a part of one."""
    try:
        fd = os.open("id", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=top)
    except FileNotFoundError:
        return None
    with open(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not owned(st, ROOT, ROOT):
            raise PermissionError(errno.EPERM, "the id is not root's")
        text = f.read(38).decode("ascii", "replace")
    return text[:-1] if text.endswith("\n") and _ID.fullmatch(text[:-1]) else None


@contextlib.contextmanager
def opened_goal(cfg: Config, goal: str) -> Iterator[int]:
    """The folder of a goal, which must be finished."""
    user = user_of(goal)
    with opened_work(cfg) as work, opened(goal, work) as top:
        st = os.fstat(top)
        if not owned(st, ROOT, user) or stat.S_IMODE(st.st_mode) != 0o710 or not has_files(top, user):
            raise PermissionError(errno.EPERM, "the folder is not a goal's")
        yield top


def stamp(cfg: Config, goal: str) -> None:
    """Set the time the keeper reads: something runs for this goal, or has just ended."""
    with opened_goal(cfg, goal) as top:
        now = time.time_ns()  # finer than the clock the kernel would take
        os.utime(top, ns=(now, now))


def make_folders(cfg: Config, goal: str, goal_id: str) -> None:
    """Make the folders of a goal, or finish what an earlier try left; nothing to do when they are there. What another
    program made in their place is refused, not repaired."""
    user = user_of(goal)
    with opened_work(cfg) as work:
        with contextlib.suppress(FileExistsError):
            os.mkdir(goal, 0o700, dir_fd=work)
        with opened(goal, work) as top:
            st, found = os.fstat(top), read_id(top)
            done = owned(st, ROOT, user) and stat.S_IMODE(st.st_mode) == 0o710
            if found != goal_id and (done or found is not None):
                raise OtherGoal
            if not done:
                ours = owned(st, ROOT, ROOT) or owned(st, ROOT, user)
                if not ours or stat.S_IMODE(st.st_mode) & 0o077:
                    raise PermissionError(errno.EPERM, "the folder is not this server's")
                finish_folders(top, user, goal_id, found)
                os.fsync(work)
    with opened_goal(cfg, goal):
        pass


def finish_folders(top: int, user: int, goal_id: str, found: str | None) -> None:
    if found is None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink("id.new", dir_fd=top)
        fd = os.open("id.new", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=top)
        with open(fd, "w", encoding="ascii") as f:
            f.write(goal_id + "\n")
            f.flush()
            os.fsync(fd)
        os.rename("id.new", "id", src_dir_fd=top, dst_dir_fd=top)
    if not has_files(top, user):
        with contextlib.suppress(FileExistsError):
            os.mkdir("files", 0o700, dir_fd=top)
        with opened("files", top) as files:
            if not owned(os.fstat(files), ROOT, ROOT):
                raise PermissionError(errno.EPERM, "the folder is not this server's")
            give(files, user, user)
    give(top, ROOT, user)
    os.fchmod(top, 0o710)
    os.fsync(top)


# ---- the command ------------------------------------------------------------------------------------------------


class Kept:
    """The first and the last part of a stream; what lies between is counted and dropped."""

    def __init__(self, token: bytes = b"") -> None:
        self.head = b""
        self.tail = b""
        self.size = 0
        self.token = token
        self.pending = b""

    def add(self, data: bytes) -> None:
        if self.token:
            data = (self.pending + data).replace(self.token, b"[relay token]")
            self.pending = b""
            for length in range(min(len(self.token) - 1, len(data)), 0, -1):
                if data.endswith(self.token[:length]):
                    self.pending = data[-length:]
                    data = data[:-length]
                    break
        self._keep(data)

    def _keep(self, data: bytes) -> None:
        self.size += len(data)
        room = HEAD - len(self.head)
        self.head += data[:room]
        if len(data) > room:
            self.tail = (self.tail + data[room:])[-TAIL:]

    def out(self) -> dict:
        self._keep(self.pending)
        self.pending = b""
        return {
            "head": self.head.decode("utf-8", "replace"),
            "tail": self.tail.decode("utf-8", "replace"),
            "dropped": self.size - len(self.head) - len(self.tail),
        }


def become(user: int) -> None:
    os.setgroups([])
    os.setresgid(user, user, user)
    os.setresuid(user, user, user)


def not_traceable() -> None:
    """A child that became the work user and is still this program: no command may trace it."""
    if _libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), "prctl")


class _Filter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint)]


class _Program(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_Filter))]


_LOAD, _EQ, _GE, _RETURN = 0x20, 0x15, 0x35, 0x06  # seccomp_data: the call's number is at 0, the architecture at 4
_NO_TRACE = (
    (_LOAD, 0, 0, 4),
    (_EQ, 0, 3, 0xC000003E),  # x86-64
    (_LOAD, 0, 0, 0),
    (_GE, 5, 0, 0x40000000),  # its other numbering
    (_EQ, 4, 3, 101),
    (_EQ, 0, 3, 0xC00000B7),  # arm64
    (_LOAD, 0, 0, 0),
    (_EQ, 1, 0, 117),
    (_RETURN, 0, 0, 0x7FFF0000),  # go on
    (_RETURN, 0, 0, 0x00050001),  # EPERM
)


def no_tracing() -> None:
    """For this process and all it starts: no ptrace, and no programs of another architecture."""
    rules = (_Filter * len(_NO_TRACE))(*(_Filter(*rule) for rule in _NO_TRACE))
    program = _Program(len(rules), rules)
    if _libc.prctl(38, 1, 0, 0, 0) != 0 or _libc.prctl(22, 2, ctypes.byref(program), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")  # PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP


def close_all_but(keep: int) -> None:
    os.closerange(3, keep)
    os.closerange(keep + 1, 4096)  # more than this server ever holds open


def command_env(cfg: Config, req: dict) -> dict[str, str]:
    proxy = f"http://t{req['task']}:x@{cfg.gate}"
    home = f"{files_of(cfg, req['goal'])}/.home"
    direct = "localhost,127.0.0.1"
    git = [("safe.directory", "*")]
    if cfg.code_host:  # the relay answers for the listed repositories and sends the rest of a read back to the host
        git.append((f"url.http://{cfg.relay}/.insteadOf", f"https://{cfg.code_host}/"))
        direct += f",{cfg.relay.partition(':')[0]}"
    lines = {
        f"GIT_CONFIG_{what}_{n}": text
        for n, pair in enumerate(git)
        for what, text in zip(("KEY", "VALUE"), pair, strict=True)
    }
    return {
        "PATH": f"/usr/local/bin:/usr/bin:/bin:/usr/lib/postgresql/17/bin:{home}/.local/bin",
        "HOME": home,
        "TMPDIR": cfg.tmp,
        "LANG": "C.UTF-8",
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
        "NO_PROXY": direct,
        "no_proxy": direct,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": str(len(git)),
        **lines,
    }


def start_command(cfg: Config, req: dict, out: int, err: int) -> None:
    """In the child: become the command. Never returns."""
    try:
        os.dup2(os.open("/dev/null", os.O_RDONLY), 0)
        os.dup2(out, 1)
        os.dup2(err, 2)
        close_all_but(2)
        os.setsid()
        os.nice(COMMAND_NICE)  # the supervisor keeps its own, and so ends a command on a busy machine
        for sig in (signal.SIGPIPE, signal.SIGXFSZ):  # ignored by Python, and that would be inherited
            signal.signal(sig, signal.SIG_DFL)
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
        for what, most in (
            (resource.RLIMIT_CORE, 0),
            (resource.RLIMIT_FSIZE, MAX_FILE_BYTES),
            (resource.RLIMIT_NOFILE, 4096),
        ):
            hard = resource.getrlimit(what)[1]
            most = most if hard == resource.RLIM_INFINITY else min(most, hard)
            resource.setrlimit(what, (most, most))
        become(user_of(req["goal"]))
        not_traceable()
        no_tracing()
        os.umask(0o022)
        files = files_of(cfg, req["goal"])
        if not os.access(files, os.R_OK | os.W_OK | os.X_OK):  # taken away by a command: every later one needs it
            os.chmod(files, 0o700)
        files = os.path.realpath(files)
        cwd = os.path.realpath(os.path.join(files, req["cwd"]))
        if cwd != files and not cwd.startswith(files + "/"):
            raise PermissionError("the directory is outside the work folder")
        with contextlib.suppress(OSError):  # a file of that name, or no room: a command can still repair that
            os.mkdir(f"{files}/.home")
        os.chdir(cwd)
        os.execve("/bin/bash", ["bash", "-c", req["command"]], command_env(cfg, req) | req.get("relay_env", {}))
    except BaseException as exc:
        os.write(2, f"box: {type(exc).__name__}: {exc}\n".encode("utf-8", "replace"))
    os._exit(127)


def free_mb(path: str) -> int:
    v = os.statvfs(path)
    return v.f_bavail * v.f_frsize >> 20


def below_floor(cfg: Config, limits: dict) -> bool:
    """Whether the server's disk (the status volume is on it) or the work file system has too little room."""
    return free_mb(cfg.status) < limits["floor_mb"] or free_mb(cfg.work) < limits["work_floor_mb"]


def drain(streams: dict[int, Kept], seconds: float) -> None:
    """What was written before the end. Bounded."""
    stop = time.monotonic() + seconds
    for fd, kept in streams.items():
        os.set_blocking(fd, False)
        try:
            while time.monotonic() < stop and (data := os.read(fd, 65536)):
                kept.add(data)
        except BlockingIOError:
            pass


def relay_http_method(method: object) -> bool:
    return (
        isinstance(method, str)
        and bool(re.fullmatch(r"[A-Z][A-Z0-9-]{0,31}", method))
        and method not in ("CONNECT", "TRACE", "TRACK")
    )


def relay_content_type(value: object) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        return False
    token = r"[!#$%&'*+.^_$|~0-9A-Za-z\x60-]+"
    parameter = rf'{token}=(?:{token}|"[ !#-\[\]-~]*")'
    return bool(re.fullmatch(rf"{token}/{token}(?: *; *{parameter})*", value))


def relay_method_allowed(method: str, path: str, methods) -> bool:
    return relay_http_method(method) and (
        method in methods or "*" in methods or (method in ("GET", "POST") and path.startswith("/_nous/jobs/"))
    )


def relay_get_path(path: object) -> bool:
    """Same origin-form target rules as the independently validating app in nous/box/protocol.py."""
    if not isinstance(path, str) or not 1 <= len(path) <= 4096 or not path.startswith("/") or path.startswith("//"):
        return False
    if not re.fullmatch(r"[a-zA-Z0-9._~!$&'()*+,;=:@/?%\-]+", path):
        return False
    if re.search(r"%(?![0-9a-f]{2})|%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)", path, re.I):
        return False
    route = path.partition("?")[0]
    if re.search(r"%25", route, re.I):
        return False
    route = re.sub(r"%2f", "/", re.sub(r"%2e", ".", route, flags=re.I), flags=re.I)
    return not route.startswith("//") and all(part not in (".", "..") for part in route.split("/"))


def local_request(peer: socket.socket, req: dict, port: int, token: str) -> tuple[str, str, str | None, bytes]:
    """One authenticated local request. No shell-supplied headers travel to the host."""
    peer.settimeout(5)
    with peer.makefile("rb") as stream:
        line = stream.readline(4200)
        match = re.fullmatch(rb"([A-Z][A-Z0-9-]{0,31}) ([!-~]+) HTTP/1\.[01]\r\n", line)
        if not match:
            raise BadRequest
        method = match[1].decode("ascii")
        path = match[2].decode("ascii")
        methods = req.get("methods")
        if methods:
            if not relay_method_allowed(method, path, methods) or not relay_get_path(path):
                raise BadRequest
        elif method == "GET":
            if not req.get("allow_get") or not relay_get_path(path):
                raise BadRequest
        elif (
            method != "POST" or len(path) > 1024
            or not re.fullmatch(r"(?:/[a-zA-Z0-9._:~-]+)+(?:\?alt=sse)?", path)
            or any(p in (".", "..") for p in path.partition("?")[0].split("/"))
        ):
            raise BadRequest
        headers = {}
        used = 0
        while (line := stream.readline(8193)) != b"\r\n":
            used += len(line)
            key, sep, value = line.removesuffix(b"\r\n").partition(b":")
            key = key.lower()
            if (
                not sep
                or not line.endswith(b"\r\n")
                or used > 16384
                or len(headers) >= 64
                or not re.fullmatch(rb"[a-z0-9-]{1,128}", key)
                or key in headers
            ):
                raise BadRequest
            headers[key] = value.strip()
        auth = req["auth_header"].lower().encode()
        expected = ("Bearer " if auth == b"authorization" else "") + token
        if (
            headers.get(b"host") != f"127.0.0.1:{port}".encode()
            or not hmac.compare_digest(headers.get(auth, b""), expected.encode())
            or b"transfer-encoding" in headers
            or b"content-encoding" in headers
            or b"upgrade" in headers
            or b"upgrade" in (part.strip().lower() for part in headers.get(b"connection", b"").split(b","))
            or token in path
        ):
            raise BadRequest
        if methods:
            media = headers[b"content-type"].decode("ascii") if b"content-type" in headers else None
            length = headers.get(b"content-length", b"0")
            if (
                not relay_content_type(media) or (media and token in media)
                or not re.fullmatch(rb"0|[1-9][0-9]{0,6}", length)
            ):
                raise BadRequest
            size = _whole(int(length), 0, 0 if method in ("GET", "HEAD") else MAX_REQUEST)
            body = stream.read(size)
            if len(body) != size or token.encode() in body:
                raise BadRequest
            return method, path, media, body
        if method == "GET":
            if headers.get(b"content-length", b"0") != b"0":
                raise BadRequest
            return method, path, None, b""
        if headers.get(b"content-type", b"").partition(b";")[
            0
        ].strip().lower() != b"application/json" or not re.fullmatch(
            rb"[1-9][0-9]{0,6}", headers.get(b"content-length", b"")
        ):
            raise BadRequest
        size = _whole(int(headers[b"content-length"]), 1, MAX_REQUEST)
        body = stream.read(size)
        if len(body) != size or token.encode() in body or not isinstance(json.loads(body.decode("utf-8")), dict):
            raise BadRequest
        return method, path, None, body


def relay_loop(conn: socket.socket, listener: socket.socket, req: dict, token: str) -> None:
    """The supervisor's short-lived child. It handles one authenticated loopback request at a time."""
    become(user_of(req["goal"]))
    not_traceable()
    no_tracing()
    port = listener.getsockname()[1]
    conn.setblocking(True)
    with conn.makefile("rb") as replies:

        def receive(maximum: int) -> bytes:
            prefix = replies.read(4)
            if len(prefix) != 4:
                raise EOFError
            size = _whole(struct.unpack(">I", prefix)[0], 0, maximum)
            data = replies.read(size)
            if len(data) != size:
                raise EOFError
            return data

        while True:
            ready, _, _ = select.select([conn, listener], [], [])
            if conn in ready:
                return
            peer, _ = listener.accept()
            with peer:
                try:
                    method, path, content_type, body = local_request(peer, req, port, token)
                except (ValueError, OSError, RecursionError):
                    send(peer, b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                    continue
                fields = {"v": VERSION, "path": path, "size": len(body)}
                marker = b"G" if method == "GET" else b"R"
                if req.get("methods"):
                    marker = b"M"
                    fields.update(method=method, content_type=content_type)
                header = marker + json.dumps(fields).encode()
                conn.sendall(struct.pack(">I", len(header)) + header + struct.pack(">I", len(body)) + body)
                reply = json.loads(receive(1024))
                if not isinstance(reply, dict) or set(reply) != {"status", "media", "size"}:
                    raise BadRequest
                status = _whole(reply["status"], 200, 599)
                media = _text(reply["media"], 129)
                size = _whole(reply["size"], 0, MAX_SERVICE)
                if 300 <= status < 400 or not re.fullmatch(r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", media):
                    raise BadRequest
                result = receive(size)
                if len(result) != size:
                    raise BadRequest
                head = (
                    f"HTTP/1.1 {status} Response\r\nContent-Type: {media}\r\n"
                    f"Content-Length: {size}\r\nConnection: close\r\n\r\n"
                )
                send(peer, head.encode() + (b"" if method == "HEAD" else result))


def supervise_run(cfg: Config, conn: socket.socket, req: dict) -> None:
    subreaper()
    relay_pid = None
    token = ""
    try:
        if req["op"] == "run_relay":
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(4)
                token = os.urandom(32).hex()
                req["relay_env"] = {
                    req["key_env"]: token,
                    req["base_env"]: f"http://127.0.0.1:{listener.getsockname()[1]}",
                }
                relay_pid = os.fork()
                if relay_pid == 0:
                    try:
                        relay_loop(conn, listener, req, token)
                    finally:
                        os._exit(0)
        (out_r, out_w), (err_r, err_w) = os.pipe(), os.pipe()
        first = os.fork()
    except OSError:
        if relay_pid is not None:
            kill(relay_pid)
            os.waitpid(relay_pid, 0)
        send(conn, refusal("busy"))
        return
    if first == 0:
        start_command(cfg, req, out_w, err_w)
    os.close(out_w)
    os.close(err_w)
    streams = {out_r: Kept(token.encode()), err_r: Kept(token.encode())}
    reading = {out_r, err_r}
    end = time.monotonic() + req["timeout"]
    guarded = not _RM.fullmatch(req["command"])
    code: int | None = None
    ended: str | None = None
    try:
        if relay_pid is None:
            conn.setblocking(False)
        else:
            disconnect = select.poll()
            disconnect.register(conn, select.POLLRDHUP)
        while code is None and ended is None:
            watched = [*reading, conn] if relay_pid is None else list(reading)
            for fd in select.select(watched, [], [], 0.1)[0]:
                if fd is conn:
                    ended = "cancelled"
                    continue
                data = os.read(fd, 65536)
                if data:
                    streams[fd].add(data)
                else:
                    reading.discard(fd)
            dead = reap()  # every one of them: an orphan that ended would otherwise hold its place
            if first in dead:
                code = os.waitstatus_to_exitcode(dead[first])
            elif relay_pid is not None and (relay_pid in dead or disconnect.poll(0)):
                ended = "cancelled"
            elif ended is None and time.monotonic() > end:
                ended = "timeout"
            elif ended is None and guarded and below_floor(cfg, req["limits"]):
                ended = "disk"
    finally:
        if code is None:  # not collected: its number is still its own, and so is its group's
            with contextlib.suppress(OSError):
                os.killpg(first, signal.SIGKILL)
        if not sweep():
            send(conn, frame({"v": VERSION, "refused": "lost"}))
            os._exit(NOT_CLEAN)
    drain({fd: streams[fd] for fd in reading}, DRAIN_SECONDS)
    code = None if ended else code
    answer = {"v": VERSION, "exit": code, "ended": ended, "out": streams[out_r].out(), "err": streams[err_r].out()}
    send(conn, frame(answer))


# ---- one file out -----------------------------------------------------------------------------------------------


def open_kept(files: str, path: str) -> int:
    """Open ``path`` under the goal's folder, step by step through folder handles, following no link."""
    parts = [p for p in path.removeprefix(files + "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts or path.startswith("/") and not path.startswith(files + "/"):
        raise FileNotFoundError(path)
    at = os.open(files, os.O_RDONLY | os.O_DIRECTORY)
    for part in parts[:-1]:
        at = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
    return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at)


def fetch_handle(cfg: Config, goal: str, path: str) -> int | str:
    """A handle of ``path``, opened by a child that became the goal's user, or the code of the refusal."""
    ours, theirs = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        try:
            close_all_but(theirs.fileno())
            become(user_of(goal))
            not_traceable()
            socket.send_fds(theirs, [b"1"], [open_kept(files_of(cfg, goal), path)])
        except OSError as exc:
            theirs.send(b"l" if exc.errno == errno.ELOOP else b"n")
        finally:
            os._exit(0)
    theirs.close()
    ours.settimeout(REQUEST_SECONDS)
    try:
        said, fds, _flags, _addr = socket.recv_fds(ours, 1, 1)
    except OSError:
        said, fds = b"", []
    kill(pid)
    return fds[0] if said == b"1" and fds else ("not_regular" if said == b"l" else "no_file")


def supervise_keep(cfg: Config, conn: socket.socket, req: dict) -> None:
    try:
        fd = fetch_handle(cfg, req["goal"], req["path"])
    except OSError:
        fd = "busy"
    if isinstance(fd, str):
        send(conn, refusal(fd))
        return
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        send(conn, refusal("not_regular"))
        return
    with open(fd, "rb") as f:
        if info.st_size > MAX_KEEP:
            send(conn, refusal("too_large"))
            return
        remaining = info.st_size
        if not send(conn, frame({"v": VERSION, "size": remaining})):
            return
        while remaining:
            piece = f.read(min(KEEP_PIECE, remaining))
            if not piece:
                return  # incomplete transfer; the host discards its staging file
            remaining -= len(piece)
            if not remaining:
                after = os.fstat(fd)
                if (after.st_size, after.st_mtime_ns) != (info.st_size, info.st_mtime_ns):
                    return
            if not send(conn, struct.pack(">I", len(piece)) + piece, 30.0):
                return


# ---- checks -----------------------------------------------------------------------------------------------------


def supervise_put(cfg: Config, conn: socket.socket, req: dict) -> None:
    """Receive into an unnamed inode, then publish it exactly once after the application authorizes commit."""
    end = time.monotonic() + 30.0

    def receive(n: int) -> bytes:
        data = bytearray()
        while len(data) < n:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError
            conn.settimeout(left)
            piece = conn.recv(n - len(data))
            if not piece:
                raise EOFError
            data.extend(piece)
        return bytes(data)

    def phase(name: str) -> None:
        if not send(conn, frame({"v": VERSION, "phase": name})):
            raise EOFError

    try:
        with opened_goal(cfg, req["goal"]) as top:
            if read_id(top) != req["id"]:
                send(conn, refusal("other_goal"))
                return
            size_mb = (req["size"] + (1 << 20) - 1) >> 20
            if below_floor(cfg, req) or free_mb(cfg.work) - size_mb < req["work_floor_mb"]:
                send(conn, refusal("disk"))
                return
            user = user_of(req["goal"])
            become(user)
            not_traceable()
            with opened("files", top) as files:
                fd = os.open(".", os.O_RDWR | os.O_TMPFILE, 0o600, dir_fd=files)
                with open(fd, "wb") as output:
                    phase("ready")
                    digest = hashlib.sha256()
                    remaining = req["size"]
                    while remaining:
                        size = struct.unpack(">I", receive(4))[0]
                        if size != min(remaining, KEEP_PIECE):
                            raise BadRequest
                        piece = receive(size)
                        digest.update(piece)
                        output.write(piece)
                        remaining -= size
                    output.flush()
                    if digest.hexdigest() != req["sha256"]:
                        raise BadRequest
                    os.fsync(fd)
                    phase("received")
                    if receive(10) != struct.pack(">I", 6) + b"commit":
                        raise BadRequest
                    volume = os.fstatvfs(files)
                    if volume.f_bavail * volume.f_frsize >> 20 < req["work_floor_mb"]:
                        send(conn, refusal("disk"))
                        return
                    folder = f"t{req['task']}"
                    with contextlib.suppress(FileExistsError):
                        os.mkdir(folder, 0o700, dir_fd=files)
                    with opened(folder, files) as task:
                        if not owned(os.fstat(task), user, user):
                            raise BadRequest

                        os.link(f"/proc/self/fd/{fd}", req["name"], dst_dir_fd=task, follow_symlinks=True)
                        os.fsync(task)
                    phase("stored")
    except (BadRequest, OSError, EOFError):
        send(conn, refusal("bad_request"))


def read_only(path: str) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def own_file_system(cfg: Config) -> bool:
    """Whether the work folder is a file system of its own, of at most the stated size: told by device numbers."""
    most = cfg.work_max_gb << 30
    device = os.stat(cfg.work).st_dev
    others = {os.stat(p).st_dev for p in ("/", cfg.status, cfg.sock_dir, cfg.keeper, cfg.tmp)}
    v = os.statvfs(cfg.work)
    return device not in others and 0 < v.f_blocks * v.f_frsize <= most


def small_shm(cfg: Config) -> bool:
    """Memory that stays after the process that made it: the files of ``shm``, and what is named by a key (shared
    memory, message queues, semaphores), each bounded by the kernel's own limits for this container."""

    def limit(name: str, at: int = 0) -> int:
        with open(f"{cfg.ipc}/{name}") as f:
            return int(f.read().split()[at])

    sizes = [
        limit("shmall") * os.sysconf("SC_PAGE_SIZE"),
        limit("msgmni") * limit("msgmnb"),
        limit("sem", 1) * 128,  # semaphores in all, and more than one of them takes
    ]
    with contextlib.suppress(FileNotFoundError):
        v = os.statvfs(cfg.shm)
        sizes.append(v.f_blocks * v.f_frsize)
    return max(sizes) <= cfg.shared_max_bytes


def standing_problems(cfg: Config) -> list[str]:
    """What is asked again before every command."""
    out = []
    for name, check in (("work", own_file_system), ("shm", small_shm), ("keeper", keeper_ready)):
        try:
            if not check(cfg):
                out.append(name)
        except (OSError, ValueError, IndexError):
            out.append(name)
    return out


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key twice")
    return out


def read_object(path: str, most: int = 4096) -> dict[str, object] | None:
    """The JSON object in a plain file of at most ``most`` bytes, not through a link; None for anything else."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = f.read(most + 1)
        if len(data) > most:
            return None
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs)
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_whole(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**62


def keeper_ready(cfg: Config) -> bool:
    """Whether a keeper stands by: it reports, and says that it is ready. Nothing here can write its folder, and only
    root reads it."""
    if not read_only(cfg.keeper):
        return False
    with opened(cfg.keeper) as folder:
        st = os.fstat(folder)
        if not owned(st, ROOT, ROOT) or stat.S_IMODE(st.st_mode) != 0o700:
            return False
    told = read_object(f"{cfg.keeper}/status.json", KEEPER_BYTES)
    if told is None or type(told.get("v")) is not int or told["v"] != 2 or not _is_whole(told.get("time")):
        return False
    return told.get("ready") is True and -KEEPER_AHEAD <= int(time.time()) - told["time"] <= KEEPER_AGE


def addresses() -> list[ipaddress.IPv4Interface]:
    """This container's own address on each of its networks."""
    import fcntl

    out = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _index, name in socket.if_nameindex():
            if name == "lo":
                continue
            ask = struct.pack("256s", name.encode()[:15])
            try:
                parts = [socket.inet_ntoa(fcntl.ioctl(s, what, ask)[20:24]) for what in (0x8915, 0x891B)]
            except OSError:
                continue
            out.append(ipaddress.IPv4Interface("/".join(parts)))
    return out


def own_address() -> str | None:
    """The address on the one network; None while there is none, or more than one."""
    found = addresses()
    return found[0].with_prefixlen if len(found) == 1 else None


def gateways() -> list[str]:
    """The first address of each network this container is on: its gateway."""
    return [str(a.network.network_address + 1) for a in addresses()]


def connects(host: str, port: int) -> str:
    """``open``, ``timeout`` (nothing came back) or ``answered`` (refused, unreachable: something did)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(CONNECT_SECONDS)
        try:
            s.connect((host, port))
            return "open"
        except TimeoutError:
            return "timeout"
        except OSError:
            return "answered"


def host_port(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    return host, int(port)


def canary_closed(cfg: Config) -> bool:
    found = gateways()
    return bool(cfg.canary_port and found) and all(connects(g, cfg.canary_port) == "timeout" for g in found)


def public_closed(cfg: Config) -> bool:
    host, port = host_port(cfg.probe_public)
    socket.inet_pton(socket.AF_INET, host)  # an address: a name is another check
    return 0 < port < 65536 and connects(host, port) != "open"


def name_closed(cfg: Config) -> bool:
    if not cfg.probe_name:
        return False
    try:
        socket.getaddrinfo(cfg.probe_name, 443, socket.AF_INET)
    except socket.gaierror:
        return True
    return False


def gate_refuses(cfg: Config) -> bool:
    """The gate is open, and refuses the server's own address as that. A gate that refuses everything (it is starting,
    switched off, or has not read its settings) says another word, and is no pass."""
    if not cfg.server or not cfg.canary_port:
        return False
    with socket.create_connection(host_port(cfg.gate), CONNECT_SECONDS) as s:
        s.settimeout(3 * CONNECT_SECONDS)
        s.sendall(f"CONNECT {cfg.server}:{cfg.canary_port} HTTP/1.1\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 4096 and (data := s.recv(4096)):
            head += data
    first, *lines = head.partition(b"\r\n\r\n")[0].split(b"\r\n")
    return first.split(b" ")[1:2] == [b"403"] and b"x-gate: server" in [line.lower() for line in lines]


NETWORK_CHECKS = (("canary", canary_closed), ("public", public_closed), ("name", name_closed), ("gate", gate_refuses))


def network_problems(cfg: Config) -> list[str]:
    out = []
    for name, check in NETWORK_CHECKS:
        try:
            if not check(cfg):
                out.append(name)
        except (OSError, ValueError):
            out.append(name)
    return out


# ---- the server -------------------------------------------------------------------------------------------------


@dataclass
class Pending:
    buf: bytes = b""
    since: float = field(default_factory=time.monotonic)


class Server:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.pending: dict[socket.socket, Pending] = {}
        self.runs: set[int] = set()
        self.keeps: set[int] = set()
        self.puts: set[int] = set()
        self.check: tuple[int, int, float] | None = None  # pid, pipe, started
        self.next_check = 0.0
        self.checked_at: float | None = None
        self.network: list[str] = []
        self.written: object = None
        self.next_place = 0.0
        self.goal: str | None = None  # what this box holds
        self.goal_id = ""
        self.used = 0.0  # when the held goal was last in use
        self.leaving = False  # the box is given up, and this process ends

    # -- state

    def problems(self) -> list[str]:
        if self.checked_at is None or time.monotonic() - self.checked_at > CHECK_AGE:
            return ["not_checked"]
        return self.network + standing_problems(self.cfg)

    def in_use(self) -> bool:
        return bool(self.runs or self.keeps or self.puts)

    def health(self) -> dict:
        why = self.problems()
        return {
            "v": VERSION,
            "open": not why,
            "why": why,
            "goal": self.goal or "",
            "commands": len(self.runs),
            "idle": 0 if self.goal is None or self.in_use() else int(time.monotonic() - self.used),
        }

    def write_status(self) -> None:
        """The state for the app's screen and when it was written; replaced in one step."""
        told = {**self.health(), "written": int(time.time())}
        key = (told["open"], told["why"], told["goal"], told["commands"], told["written"] // 30)
        if self.written != key and self.put("box.json", told):
            self.written = key

    def put(self, name: str, told: dict) -> bool:
        """Replace one file of the status folder in one step."""
        path = f"{self.cfg.status}/{name}"
        try:
            with open(path + ".new", "w") as f:
                json.dump(told, f)
            os.replace(path + ".new", path)
        except OSError as exc:
            print(f"box: {name} not written ({type(exc).__name__})", file=sys.stderr, flush=True)
            return False
        return True

    def write_place(self, goal: str | None, running: int = 0) -> bool:
        """What the gate, the relay and the keeper read."""
        self.next_place = time.monotonic() + PLACE_EVERY
        told = {"v": 1, "box": self.cfg.number, "time": int(time.time()), "address": own_address()}
        return self.put("place.json", {**told, "goal": goal, "running": running})

    def note(self, running: int) -> bool:
        """Say that the held goal has so many commands, and that it was in use now."""
        self.used = time.monotonic()
        try:
            stamp(self.cfg, self.goal)
        except OSError as exc:
            print(f"box: the folder's time was not set ({type(exc).__name__})", file=sys.stderr, flush=True)
            return False
        return self.write_place(self.goal, running)

    def begin(self) -> None:
        """Say that this box holds no goal. A command that ended with the last server ended now, for the keeper."""
        old = read_object(f"{self.cfg.status}/place.json") or {}
        goal, running = old.get("goal"), old.get("running")
        if isinstance(goal, str) and _GOAL.fullmatch(goal) and running != 0:
            with contextlib.suppress(OSError):
                stamp(self.cfg, goal)
        if not self.write_place(None):
            raise SystemExit(71)  # an older file may name a goal

    # -- children

    def fork(self, conn: socket.socket | None) -> int:
        """A child that holds ``conn`` and nothing else of the server; -1 when none can be started."""
        try:
            pid = os.fork()
        except OSError:
            return -1
        if pid == 0:
            close_all_but(conn.fileno() if conn is not None else 2)
        return pid

    def start(self, conn: socket.socket, req: dict, places: set[int], work) -> None:
        pid = self.fork(conn)
        if pid == 0:
            code = 1
            try:
                work(self.cfg, conn, req)
                code = 0
            finally:
                os._exit(code)
        if pid < 0:
            send(conn, refusal("busy"), 1.0)
        else:
            places.add(pid)

    def start_run(self, conn: socket.socket, req: dict) -> None:
        if not self.note(len(self.runs) + 1):
            send(conn, refusal("closed", ["place"]), 1.0)
            return
        before = len(self.runs)
        self.start(conn, req, self.runs, supervise_run)
        if len(self.runs) == before:
            self.write_place(self.goal, before)

    def start_check(self) -> None:
        self.next_check = time.monotonic() + CHECK_EVERY
        r, w = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            os.close(r)
            os.close(w)
            self.next_check = time.monotonic() + 5.0
            return
        if pid == 0:
            try:
                close_all_but(w)
                os.write(w, json.dumps(network_problems(self.cfg)).encode())
            finally:
                os._exit(0)
        os.close(w)
        self.check = (pid, r, time.monotonic())

    def end_check(self) -> None:
        pid, r, started = self.check
        if not select.select([r], [], [], 0)[0]:
            if time.monotonic() - started < CHECK_SECONDS:
                return
            kill(pid)
        data = b""
        try:
            os.set_blocking(r, False)
            data = os.read(r, 4096)
        except OSError:
            pass
        os.close(r)
        self.check = None
        try:
            self.network = list(json.loads(data))
            self.checked_at = time.monotonic()
            if self.network:
                self.next_check = time.monotonic() + CHECK_AGAIN
        except ValueError:
            self.checked_at = None
            self.next_check = time.monotonic() + 5.0

    def collect(self) -> None:
        ended = False
        for pid, status in reap().items():
            known = pid in self.runs
            ended = ended or known or pid in self.keeps or pid in self.puts
            self.runs.discard(pid)
            self.keeps.discard(pid)
            self.puts.discard(pid)
            if known and status != 0:
                print("box: a command could not be ended, or its supervisor ended", file=sys.stderr, flush=True)
                raise SystemExit(70)
        if ended:
            self.note(len(self.runs))

    # -- requests

    def handle(self, conn: socket.socket, data: bytes) -> None:
        try:
            req = parse(data)
        except BadRequest:
            send(conn, refusal("bad_request"), 1.0)
            return
        if self.leaving:
            send(conn, refusal("switching"), 1.0)
        elif req["op"] == "health":
            send(conn, frame(self.health()), 1.0)
        elif req["op"] == "hold":
            code, why = self.hold(req["goal"], req["id"])
            send(conn, refusal(code, why) if code else frame({"v": VERSION, "goal": self.goal}), 1.0)
        elif self.goal != req["goal"]:
            send(conn, refusal("wrong_goal"), 1.0)
        elif req["op"] == "keep":
            if len(self.keeps) >= KEEP_PLACES:
                send(conn, refusal("busy"), 1.0)
            else:
                self.start(conn, req, self.keeps, supervise_keep)
        elif why := self.problems():
            send(conn, refusal("closed", why), 1.0)
        elif req["op"] == "run_relay" and req["id"] != self.goal_id:
            send(conn, refusal("other_goal"), 1.0)
        elif req["op"] == "put":
            if req["id"] != self.goal_id:
                send(conn, refusal("other_goal"), 1.0)
            elif self.runs or len(self.puts) >= KEEP_PLACES:
                send(conn, refusal("busy"), 1.0)
            else:
                self.start(conn, req, self.puts, supervise_put)
        elif self.puts:
            send(conn, refusal("busy"), 1.0)
        elif len(self.runs) >= req["limits"]["commands"]:
            send(conn, refusal("busy"), 1.0)
        elif not _RM.fullmatch(req["command"]) and below_floor(self.cfg, req["limits"]):
            send(conn, refusal("disk"), 1.0)
        else:
            self.start_run(conn, req)

    def hold(self, goal: str, goal_id: str) -> tuple[str, list[str]]:
        """Take ``goal``: the code of the refusal, or an empty one when it is held."""
        if self.goal == goal:
            if self.goal_id != goal_id:
                return "other_goal", []
            self.used = time.monotonic()
            return "", []
        if self.goal is not None:
            if self.in_use() or time.monotonic() - self.used < HOLD_SECONDS:
                return "taken", []
            self.leaving = True
            return "switching", []
        if why := standing_problems(self.cfg):
            return "closed", why
        try:
            make_folders(self.cfg, goal, goal_id)
        except OtherGoal:
            return "other_goal", []
        except OSError as exc:
            print(f"box: the folders of a goal were not made ({type(exc).__name__})", file=sys.stderr, flush=True)
            return "closed", ["work"]
        if not self.write_place(goal):
            self.write_place(None)
            return "closed", ["place"]
        self.goal, self.goal_id, self.used = goal, goal_id, time.monotonic()
        return "", []

    def leave(self, sel: selectors.BaseSelector, listener: socket.socket) -> None:
        """Give the box up: nobody new can come, whoever is there is told, and the container ends."""
        self.write_place(None)
        with contextlib.suppress(OSError):
            os.unlink(f"{self.cfg.sock_dir}/box.sock")
        end = time.monotonic() + LEAVE_SECONDS
        while (come := self.accept(sel, listener, most=None)) or (self.pending and time.monotonic() < end):
            if not come:
                for key, _events in sel.select(0.05):
                    if key.fileobj is not listener:
                        self.read(sel, key.fileobj)
        for conn in list(self.pending):
            send(conn, refusal("switching"), 1.0)
            self.drop(sel, conn)
        raise SystemExit(0)

    def accept(self, sel: selectors.BaseSelector, listener: socket.socket, most: int | None) -> bool:
        """Take one connection; False when there is none. Beyond ``most`` it is closed at once."""
        try:
            conn, _addr = listener.accept()
        except OSError:
            return False
        if most is not None and len(self.pending) >= most:
            conn.close()
            return True
        conn.setblocking(False)
        self.pending[conn] = Pending()
        sel.register(conn, selectors.EVENT_READ)
        return True

    def drop(self, sel: selectors.BaseSelector, conn: socket.socket) -> None:
        sel.unregister(conn)
        del self.pending[conn]
        conn.close()

    def read(self, sel: selectors.BaseSelector, conn: socket.socket) -> None:
        p = self.pending[conn]
        try:
            data = conn.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.drop(sel, conn)
            return
        p.buf += data
        if len(p.buf) < 4:
            return
        size = struct.unpack(">I", p.buf[:4])[0]
        if size > MAX_REQUEST or len(p.buf) > 4 + size:
            send(conn, refusal("bad_request"), 1.0)
            self.drop(sel, conn)
        elif len(p.buf) == 4 + size:
            self.handle(conn, p.buf[4:])
            self.drop(sel, conn)

    def serve(self, listener: socket.socket) -> None:
        sel = selectors.DefaultSelector()
        listener.setblocking(False)
        sel.register(listener, selectors.EVENT_READ)
        while True:
            for key, _events in sel.select(0.2):
                if key.fileobj is listener:
                    self.accept(sel, listener, MAX_PENDING)
                elif key.fileobj in self.pending:
                    self.read(sel, key.fileobj)
            if self.leaving:
                self.leave(sel, listener)
            for conn, p in list(self.pending.items()):
                if time.monotonic() - p.since > REQUEST_SECONDS:
                    send(conn, refusal("bad_request"), 1.0)
                    self.drop(sel, conn)
            self.collect()
            if self.check is not None:
                self.end_check()
            elif time.monotonic() >= self.next_check:
                self.start_check()
            if time.monotonic() >= self.next_place:
                self.write_place(self.goal, len(self.runs))
            self.write_status()


def listen(cfg: Config) -> socket.socket:
    path = f"{cfg.sock_dir}/box.sock"
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    old = os.umask(0o177)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.bind(path)
    os.umask(old)
    s.listen(MAX_PENDING)
    return s


def main(cfg: Config) -> None:
    if not 1 <= cfg.number <= 9:
        raise SystemExit("box: BOX_NUMBER is not 1 to 9")
    subreaper()
    server = Server(cfg)
    server.begin()
    server.write_status()  # closed: no check has passed yet, whatever an older file says
    server.serve(listen(cfg))


if __name__ == "__main__":
    main(Config.from_env(dict(os.environ)))
