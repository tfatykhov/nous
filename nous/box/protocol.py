"""The frames between the app and the command server of the separate box (``box/server.py``).

A frame is a four-byte big-endian length and that many bytes. One connection carries one request frame, a JSON object
with exactly the keys of its operation, and the answer. The client keeps its sending side open until it has the whole
answer: closing it, half of it too, or sending one more byte, cancels a command.

- ``health``: ``{v, op}``. Answer ``{v, open, why, goal, commands, idle}``: what the box holds, and the seconds
  since its last use.
- ``hold``: ``{v, op, goal, id}``. Answer ``{v, goal}``: the box holds that goal.
- ``run``: ``{v, op, goal, task, command, cwd, timeout, limits}``. Answer ``{v, exit, ended, out, err}``; a stream is
  ``{head, tail, dropped}``. ``ended`` says why the server ended the command (``ENDED``), and ``exit`` is then null.
- ``run_relay``: adds the held goal's UUID, two environment variable names and a local authentication header.
  Before the ordinary run result, the supervisor may send an R-prefixed JSON frame with path and size, followed by a
  frame containing a POST body. An opt-in run also accepts G-prefixed GET metadata and an empty body frame.
  A methods grant uses M-prefixed metadata with an explicit method and nullable content_type, then a raw body frame.
  The client checks both and answers with a status, media type and size in a JSON frame
  followed by a body frame. Requests are serial. The real provider credential stays in the host's forward callback.
- ``keep``: ``{v, op, goal, task, path}``. Answer ``{v, size}``, then frames of raw bytes until that many have come.
- ``put``: the held goal and its UUID, task, generated basename, size, digest, and disk floors. The client waits for
  ``ready`` before sending raw frames (KEEP_PIECE bytes except the last), then waits for ``received``, rechecks access,
  and sends the framed word ``commit``. Only ``stored`` confirms that the file was published.

Any operation may be answered ``{v, refused, why?}`` instead: nothing was started, except for ``lost``, which says a
command's outcome is not known. The server is not trusted: every answer is bounded, and read as data with exactly
these keys. Standard library only; the server's copies of the numbers are compared with these by a test.
"""

from __future__ import annotations

import json
import re
import struct
from dataclasses import dataclass
from typing import Any

VERSION = 2
MAX_REQUEST = 1024 * 1024
MAX_COMMAND = 131_071  # bytes
MAX_ANSWER = 2 * 1024 * 1024
MAX_SERVICE = 10 * 1024 * 1024
MAX_KEEP = 50 * 1024 * 1024
KEEP_PIECE = 1024 * 1024
MAX_SECONDS = 1800
MAX_COMMANDS = 8
STREAM_MAX = 100_000  # bytes of one stream the server keeps
REFUSALS = frozenset(
    "bad_request busy closed disk lost no_file not_regular other_goal switching taken too_large wrong_goal".split()
)
ENDED = frozenset({"cancelled", "disk", "timeout"})
_WHY_MAX = 16


class ProtocolError(ValueError):
    """An answer that is not one of the server's."""


@dataclass(frozen=True)
class Limits:
    """What bounds one command: the commands at once, and the free space (MB) of the server's disk and of the work
    file system below which commands are refused and ended."""

    commands: int = 2
    floor_mb: int = 20 * 1024
    work_floor_mb: int = 256


@dataclass(frozen=True)
class Stream:
    head: str
    tail: str
    dropped: int


@dataclass(frozen=True)
class RunResult:
    exit: int | None
    ended: str | None
    out: Stream
    err: Stream


@dataclass(frozen=True)
class Health:
    open: bool
    why: tuple[str, ...]
    goal: str
    commands: int
    idle: int


@dataclass(frozen=True)
class Refused:
    code: str
    why: tuple[str, ...] = ()


def frame(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _request(op: str, **fields: Any) -> bytes:
    data = json.dumps({"v": VERSION, "op": op, **fields}).encode()
    if len(data) > MAX_REQUEST:
        raise ValueError("the request is too large")
    return frame(data)


def health_request() -> bytes:
    return _request("health")


def hold_request(*, goal: str, goal_id: str) -> bytes:
    return _request("hold", goal=goal, id=goal_id)


def run_request(
    *,
    goal: str,
    task: int,
    command: str,
    cwd: str,
    timeout: int,
    limits: Limits,
    relay: dict[str, object] | None = None,
) -> bytes:
    if len(command.encode()) > MAX_COMMAND:  # raises for half a character, as ValueError too
        raise ValueError("the command is too long")
    cwd.encode()
    return _request(
        "run_relay" if relay is not None else "run",
        goal=goal,
        task=task,
        command=command,
        cwd=cwd,
        timeout=timeout,
        limits={"commands": limits.commands, "floor_mb": limits.floor_mb, "work_floor_mb": limits.work_floor_mb},
        **(relay or {}),
    )


def relay_path(path: object) -> bool:
    if not isinstance(path, str) or len(path) > 1024:
        return False
    route, sep, query = path.partition("?")
    return (
        bool(re.fullmatch(r"(?:/[a-zA-Z0-9._:~-]+)+", route))
        and all(part not in (".", "..") for part in route.split("/"))
        and (not sep or query == "alt=sse")
    )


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
    """A bounded ASCII HTTP origin-form target. Keep percent-encoded query values intact."""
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


def read_relay_request(
    data: bytes, *, allow_get: bool = False, methods=()
) -> tuple[str, int] | tuple[str, int, str, str | None] | None:
    """M frames carry explicit methods and media. R and G belong to legacy runs."""
    if data.startswith(b"M"):
        obj = _object(data[1:], {"path", "size", "method", "content_type"})
        if not methods or isinstance(obj, Refused) or not relay_get_path(obj["path"]):
            raise ProtocolError("invalid method-aware relay request")
        method, path = obj["method"], obj["path"]
        if not relay_method_allowed(method, path, methods) or not relay_content_type(obj["content_type"]):
            raise ProtocolError("invalid relay method or media type")
        size = _whole(obj["size"], 0, 0 if method in ("GET", "HEAD") else MAX_REQUEST)
        return path, size, method, obj["content_type"]
    if methods and data.startswith((b"G", b"R")):
        raise ProtocolError("legacy request on a method-aware relay")
    if data.startswith(b"G"):
        obj = _object(data[1:], {"path", "size"})
        if not allow_get or isinstance(obj, Refused) or not relay_get_path(obj["path"]):
            raise ProtocolError("invalid relay GET")
        return obj["path"], _whole(obj["size"], 0, 0)
    if not data.startswith(b"R"):
        return None
    obj = _object(data[1:], {"path", "size"})
    if isinstance(obj, Refused) or not relay_path(obj["path"]):
        raise ProtocolError("invalid relay request")
    return obj["path"], _whole(obj["size"], 1, MAX_REQUEST)


def check_relay_body(body: bytes, size: int) -> None:
    try:
        valid = len(body) == size and isinstance(json.loads(body.decode("utf-8")), dict)
    except (ValueError, RecursionError):
        valid = False
    if not valid:
        raise ProtocolError("invalid relay body")


def relay_reply(status: int, media: str, body: bytes) -> bytes:
    if (
        type(status) is not int
        or not 200 <= status <= 599
        or 300 <= status < 400
        or not isinstance(media, str)
        or not re.fullmatch(r"[A-Za-z0-9.+-]{1,64}/[A-Za-z0-9.+-]{1,64}", media)
        or not isinstance(body, bytes)
        or len(body) > MAX_SERVICE
    ):
        raise ProtocolError("invalid relay response")
    return frame(json.dumps({"status": status, "media": media, "size": len(body)}).encode()) + frame(body)


def keep_request(*, goal: str, task: int, path: str) -> bytes:
    path.encode()
    return _request("keep", goal=goal, task=task, path=path)


def put_request(*, goal: str, goal_id: str, task: int, name: str, size: int, digest: str, limits: Limits) -> bytes:
    if not re.fullmatch(r"service-[0-9a-f]{32}-[0-9a-f]{24}\.[a-z0-9]{1,12}", name) or not 0 < size <= MAX_SERVICE:
        raise ValueError("invalid service file")
    return _request(
        "put",
        goal=goal,
        id=goal_id,
        task=task,
        name=name,
        size=size,
        sha256=digest,
        floor_mb=limits.floor_mb,
        work_floor_mb=limits.work_floor_mb,
    )


def read_put(data: bytes, phase: str) -> Refused | None:
    obj = _object(data, {"phase"})
    if isinstance(obj, Refused):
        return obj
    if obj["phase"] != phase:
        raise ProtocolError("unexpected upload phase")
    return None


# ---- answers ----------------------------------------------------------------------------------------------------


def _whole(value: Any, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise ProtocolError("a number")
    return value


def _text(value: Any, longest: int) -> str:
    if not isinstance(value, str) or len(value) > longest:
        raise ProtocolError("a text")
    return value.encode("utf-8", "replace").decode()  # a lone surrogate is no text


def _words(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > _WHY_MAX:
        raise ProtocolError("a list of words")
    return tuple(_text(item, 64) for item in value)


def _object(data: bytes, keys: set[str]) -> dict[str, Any] | Refused:
    """The object in ``data`` with exactly ``keys``, or the refusal it is."""
    try:
        obj = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("not JSON") from exc
    if not isinstance(obj, dict) or obj.get("v") != VERSION:
        raise ProtocolError("not an answer")
    if "refused" in obj:
        if not set(obj) <= {"v", "refused", "why"} or obj["refused"] not in tuple(REFUSALS):
            raise ProtocolError("not a refusal")
        return Refused(obj["refused"], _words(obj.get("why", [])))
    if set(obj) != keys | {"v"}:
        raise ProtocolError("other keys")
    return obj


def _stream(value: Any) -> Stream:
    if not isinstance(value, dict) or set(value) != {"head", "tail", "dropped"}:
        raise ProtocolError("a stream")
    return Stream(
        _text(value["head"], STREAM_MAX), _text(value["tail"], STREAM_MAX), _whole(value["dropped"], 0, 1 << 62)
    )


def read_run(data: bytes) -> RunResult | Refused:
    obj = _object(data, {"exit", "ended", "out", "err"})
    if isinstance(obj, Refused):
        return obj
    ended = obj["ended"]
    if ended is not None and ended not in tuple(ENDED):
        raise ProtocolError("another end")
    code = None if obj["exit"] is None else _whole(obj["exit"], -128, 255)
    if (code is None) != (ended is not None):
        raise ProtocolError("an exit code and an end")
    return RunResult(code, ended, _stream(obj["out"]), _stream(obj["err"]))


def read_health(data: bytes) -> Health | Refused:
    obj = _object(data, {"open", "why", "goal", "commands", "idle"})
    if isinstance(obj, Refused):
        return obj
    if not isinstance(obj["open"], bool):
        raise ProtocolError("open")
    commands, idle = _whole(obj["commands"], 0, MAX_COMMANDS), _whole(obj["idle"], 0, 1 << 40)
    return Health(obj["open"], _words(obj["why"]), _text(obj["goal"], 64), commands, idle)


def read_hold(data: bytes, goal: str) -> Refused | None:
    """None: the box holds ``goal``."""
    obj = _object(data, {"goal"})
    if isinstance(obj, Refused):
        return obj
    if obj["goal"] != goal:
        raise ProtocolError("another goal")
    return None


def read_keep(data: bytes) -> int | Refused:
    """The size of the file whose bytes follow."""
    obj = _object(data, {"size"})
    return obj if isinstance(obj, Refused) else _whole(obj["size"], 0, MAX_KEEP)
