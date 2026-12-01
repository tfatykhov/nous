"""The command server of the separate box. Standard library only; it runs alone in its container.

One request per connection of a unix socket that only root may open (``nous/box/protocol.py`` is the other side and
says what the frames hold). Three operations:

- ``run``: one shell command as the work user, in ``/work``;
- ``keep``: the bytes of one regular file under ``/work``;
- ``health``: whether the server takes commands now, and which checks have not passed.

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

Two files shared with the keeper (``box/keeper.py``), JSON with exactly these keys and no others:

- ``goal.json`` in the keeper's status folder, read here: ``{"v": 1, "goal": "g12", "state": "ready", "time": 0}``. A
  command runs only while ``state`` is ``ready`` and ``goal`` is the request's; the other states are ``changing``,
  ``none`` and ``error``, with ``goal`` null. Anything else in the file counts as no goal. ``time`` is not aged.
- ``activity.json`` in this server's status folder, written here: ``{"v": 1, "time", "running", "last", "goal"}``: when
  it was written, the commands now, when a command last started or ended (kept over a restart) and the goal last read
  as ready. Written before a command's process exists, after it has ended and every ``ACTIVITY_EVERY``. A command is
  counted first, and the goal is then read again.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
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
from dataclasses import dataclass, field

VERSION = 1
MAX_REQUEST = 1024 * 1024
MAX_COMMAND = 131_071  # bytes: the longest one argument of a program may be
MAX_KEEP = 10 * 1024 * 1024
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
ACTIVITY_EVERY = 30.0
COMMAND_NICE = 15
MAX_FILE_BYTES = 2 << 30
NOT_CLEAN = 3  # the exit status of a supervisor that could not end everything below it

_TASK = range(1, 1000)
_GOAL = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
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
    keeper: str = "/keeper"  # the keeper's status folder, mounted read-only: which goal's files are in ``work``
    shm: str = "/dev/shm"
    ipc: str = "/proc/sys/kernel"
    tmp: str = "/tmp"
    uid: int = 2000
    gid: int = 2000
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
    "run": {"goal", "task", "command", "cwd", "timeout", "limits"},
    "keep": {"goal", "task", "path"},
}
_LIMIT_KEYS = {"commands", "floor_mb", "work_floor_mb"}


def parse(data: bytes) -> dict:
    """The request in ``data``, every field of it checked, or BadRequest."""
    try:
        req = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise BadRequest from exc
    if not isinstance(req, dict) or req.get("v") != VERSION or not isinstance(req.get("op"), str):
        raise BadRequest
    keys = _KEYS.get(req["op"])
    if keys is None or set(req) != keys | {"v", "op"}:
        raise BadRequest
    if req["op"] == "health":
        return req
    if not isinstance(req["goal"], str) or not _GOAL.fullmatch(req["goal"]):
        raise BadRequest
    _whole(req["task"], _TASK.start, _TASK.stop - 1)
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


# ---- the command ------------------------------------------------------------------------------------------------


class Kept:
    """The first and the last part of a stream; what lies between is counted and dropped."""

    def __init__(self) -> None:
        self.head = b""
        self.tail = b""
        self.size = 0

    def add(self, data: bytes) -> None:
        self.size += len(data)
        room = HEAD - len(self.head)
        self.head += data[:room]
        if len(data) > room:
            self.tail = (self.tail + data[room:])[-TAIL:]

    def out(self) -> dict:
        return {
            "head": self.head.decode("utf-8", "replace"),
            "tail": self.tail.decode("utf-8", "replace"),
            "dropped": self.size - len(self.head) - len(self.tail),
        }


def become(uid: int, gid: int) -> None:
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)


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


def command_env(cfg: Config, task: int) -> dict[str, str]:
    proxy = f"http://t{task}:x@{cfg.gate}"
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
        "PATH": f"/usr/local/bin:/usr/bin:/bin:/usr/lib/postgresql/17/bin:{cfg.work}/.home/.local/bin",
        "HOME": f"{cfg.work}/.home",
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
        become(cfg.uid, cfg.gid)
        not_traceable()
        no_tracing()
        os.umask(0o022)
        if not os.access(cfg.work, os.R_OK | os.W_OK | os.X_OK):  # taken away by a command: every later one needs it
            os.chmod(cfg.work, 0o755)
        work = os.path.realpath(cfg.work)
        cwd = os.path.realpath(os.path.join(work, req["cwd"]))
        if cwd != work and not cwd.startswith(work + "/"):
            raise PermissionError("the directory is outside the work folder")
        with contextlib.suppress(OSError):  # a file of that name, or no room: a command can still repair that
            os.mkdir(f"{cfg.work}/.home")
        os.chdir(cwd)
        os.execve("/bin/bash", ["bash", "-c", req["command"]], command_env(cfg, req["task"]))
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


def supervise_run(cfg: Config, conn: socket.socket, req: dict) -> None:
    subreaper()
    (out_r, out_w), (err_r, err_w) = os.pipe(), os.pipe()
    try:
        first = os.fork()
    except OSError:
        send(conn, refusal("busy"))
        return
    if first == 0:
        start_command(cfg, req, out_w, err_w)
    os.close(out_w)
    os.close(err_w)
    streams = {out_r: Kept(), err_r: Kept()}
    reading = {out_r, err_r}
    end = time.monotonic() + req["timeout"]
    guarded = not _RM.fullmatch(req["command"])
    code: int | None = None
    ended: str | None = None
    try:
        conn.setblocking(False)
        while code is None and ended is None:
            for fd in select.select([*reading, conn], [], [], 0.1)[0]:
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


def open_kept(cfg: Config, path: str) -> int:
    """Open ``path`` under the work folder, step by step through folder handles, following no link."""
    parts = [p for p in path.removeprefix(cfg.work + "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts or path.startswith("/") and not path.startswith(cfg.work + "/"):
        raise FileNotFoundError(path)
    at = os.open(cfg.work, os.O_RDONLY | os.O_DIRECTORY)
    for part in parts[:-1]:
        at = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
    return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=at)


def fetch_handle(cfg: Config, path: str) -> int | str:
    """A handle of ``path``, opened by a child that became the work user, or the code of the refusal."""
    ours, theirs = socket.socketpair()
    pid = os.fork()
    if pid == 0:
        try:
            close_all_but(theirs.fileno())
            become(cfg.uid, cfg.gid)
            not_traceable()
            socket.send_fds(theirs, [b"1"], [open_kept(cfg, path)])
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
        fd = fetch_handle(cfg, req["path"])
    except OSError:
        fd = "busy"
    if isinstance(fd, str):
        send(conn, refusal(fd))
        return
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        send(conn, refusal("not_regular"))
        return
    with open(fd, "rb") as f:
        data = f.read(MAX_KEEP + 1)  # one read of one handle: the file may change, the answer is one state of it
    if len(data) > MAX_KEEP:
        send(conn, refusal("too_large"))
        return
    if not send(conn, frame({"v": VERSION, "size": len(data)})):
        return
    for i in range(0, len(data), KEEP_PIECE):
        piece = data[i : i + KEEP_PIECE]
        if not send(conn, struct.pack(">I", len(piece)) + piece, 30.0):
            return


# ---- checks -----------------------------------------------------------------------------------------------------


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
    for name, check in (("work", own_file_system), ("shm", small_shm), ("goal", lambda c: read_only(c.keeper))):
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


def read_object(path: str) -> dict[str, object] | None:
    """The JSON object in a plain file of at most 4096 bytes, not through a link; None for anything else."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            data = f.read(4097)
        if len(data) > 4096:
            return None
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs)
    except (OSError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_whole(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**62


def current_goal(cfg: Config) -> str | None:
    """The goal whose files are in the work folder and ready, as the keeper says it."""
    told = read_object(f"{cfg.keeper}/goal.json")
    if told is None or told.keys() != {"v", "goal", "state", "time"}:
        return None
    if type(told["v"]) is not int or told["v"] != 1 or not _is_whole(told["time"]) or told["state"] != "ready":
        return None
    goal = told["goal"]
    return goal if isinstance(goal, str) and _GOAL.fullmatch(goal) else None


def gateways() -> list[str]:
    """The first address of each network this container is on: its gateway."""
    import fcntl

    out = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _index, name in socket.if_nameindex():
            if name == "lo":
                continue
            ask = struct.pack("256s", name.encode()[:15])
            try:
                addr = struct.unpack(">I", fcntl.ioctl(s, 0x8915, ask)[20:24])[0]
                mask = struct.unpack(">I", fcntl.ioctl(s, 0x891B, ask)[20:24])[0]
            except OSError:
                continue
            out.append(socket.inet_ntoa(struct.pack(">I", (addr & mask) + 1)))
    return out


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
        self.check: tuple[int, int, float] | None = None  # pid, pipe, started
        self.next_check = 0.0
        self.checked_at: float | None = None
        self.network: list[str] = []
        self.written: object = None
        self.next_activity = 0.0
        # A command that ended with the container, or a file that is not whole, counts as one that ended now.
        old = read_object(f"{cfg.status}/activity.json") or {}
        known = type(old.get("running")) is int and old["running"] == 0 and "last" in old
        known = known and (old["last"] is None or _is_whole(old["last"]))
        self.last: int | None = old["last"] if known else int(time.time())

    # -- state

    def problems(self) -> list[str]:
        if self.checked_at is None or time.monotonic() - self.checked_at > CHECK_AGE:
            return ["not_checked"]
        return self.network + standing_problems(self.cfg)

    def health(self) -> dict:
        why = self.problems()
        return {
            "v": VERSION,
            "open": not why,
            "why": why,
            "goal": current_goal(self.cfg) or "",
            "commands": len(self.runs),
        }

    def write_status(self) -> None:
        """The state for the app's screen and when it was written; replaced in one step."""
        told = {**self.health(), "written": int(time.time())}
        if self.written == (told["open"], told["why"], told["written"] // 30):
            return
        if self.put("box.json", told):
            self.written = (told["open"], told["why"], told["written"] // 30)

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

    def write_activity(self, starting: int = 0) -> bool:
        """What the keeper reads. ``starting``: the command that is about to start."""
        self.next_activity = time.monotonic() + ACTIVITY_EVERY
        running, goal = len(self.runs) + starting, current_goal(self.cfg)
        told = {"v": 1, "time": int(time.time()), "running": running, "last": self.last, "goal": goal}
        return self.put("activity.json", told)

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
        self.last = int(time.time())
        if not self.write_activity(starting=1):
            send(conn, refusal("closed", ["activity"]), 1.0)
            return
        if current_goal(self.cfg) == req["goal"]:  # again: now the keeper, which waits for the count, sees this one
            self.start(conn, req, self.runs, supervise_run)
        else:
            send(conn, refusal("wrong_goal"), 1.0)
        self.write_activity()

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
            ended = ended or known
            self.runs.discard(pid)
            self.keeps.discard(pid)
            if known and status != 0:
                print("box: a command could not be ended, or its supervisor ended", file=sys.stderr, flush=True)
                raise SystemExit(70)
        if ended:
            self.last = int(time.time())
            self.write_activity()

    # -- requests

    def handle(self, conn: socket.socket, data: bytes) -> None:
        try:
            req = parse(data)
        except BadRequest:
            send(conn, refusal("bad_request"), 1.0)
            return
        if req["op"] == "health":
            send(conn, frame(self.health()), 1.0)
        elif current_goal(self.cfg) != req["goal"]:
            send(conn, refusal("wrong_goal"), 1.0)
        elif req["op"] == "keep":
            if len(self.keeps) >= KEEP_PLACES:
                send(conn, refusal("busy"), 1.0)
            else:
                self.start(conn, req, self.keeps, supervise_keep)
        elif why := self.problems():
            send(conn, refusal("closed", why), 1.0)
        elif len(self.runs) >= req["limits"]["commands"]:
            send(conn, refusal("busy"), 1.0)
        elif not _RM.fullmatch(req["command"]) and below_floor(self.cfg, req["limits"]):
            send(conn, refusal("disk"), 1.0)
        else:
            self.start_run(conn, req)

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
                if key.fileobj is not listener:
                    self.read(sel, key.fileobj)
                    continue
                try:
                    conn, _addr = listener.accept()
                except OSError:
                    continue
                if len(self.pending) >= MAX_PENDING:
                    conn.close()
                    continue
                conn.setblocking(False)
                self.pending[conn] = Pending()
                sel.register(conn, selectors.EVENT_READ)
            for conn, p in list(self.pending.items()):
                if time.monotonic() - p.since > REQUEST_SECONDS:
                    send(conn, refusal("bad_request"), 1.0)
                    self.drop(sel, conn)
            self.collect()
            if self.check is not None:
                self.end_check()
            elif time.monotonic() >= self.next_check:
                self.start_check()
            if time.monotonic() >= self.next_activity:
                self.write_activity()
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
    subreaper()
    server = Server(cfg)
    server.write_activity()
    server.write_status()  # closed: no check has passed yet, whatever an older file says
    server.serve(listen(cfg))


if __name__ == "__main__":
    main(Config.from_env(dict(os.environ)))
