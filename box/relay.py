"""The relay: git over http for the listed repositories of one code host. One file, standard library only.

It listens on the internal networks and speaks TLS to the code host over its own outward network, IPv4 only. The key is
added here. It starts closed and opens when its first checks pass. While it is closed it forwards nothing.

Each box has an internal network of its own. The relay has a listener for each, bound to its device, and knows the box
by the network and the address a connection came from, and the box's goal from the ``place.json`` of that box's server
(``box/server.py``). Where that is not certain the connection is refused. "Listed" is: listed for that goal. A
connection ends when its box holds another goal than when it began.

Host values (environment; none has a default, and while one is empty or malformed nothing is forwarded):
  RELAY_HOST    the code host's name, for example code.example
  RELAY_KEY     the key: 20 to 255 of A-Z a-z 0-9 _ -
  RELAY_CANARY  the port of a process of the server itself, used by the checks
Two more may be empty (malformed, they too stop everything):
  RELAY_API_HOST  the name of the code host's REST API, for example api.code.example; empty: no pull requests
  RELAY_NO_MERGE  repositories, separated by commas, where no pull request is opened or merged, in any spelling;
                  empty: none

What it answers, for ``/<owner>/<name>`` or ``/<owner>/<name>.git``:
  GET info/refs?service=git-upload-pack   listed: forwarded; not listed: a redirect to the same path of the code host
  POST git-upload-pack                    listed: forwarded
  GET info/refs?service=git-receive-pack  listed: forwarded
  POST git-receive-pack                   listed: forwarded when every change creates a branch under nous-box/ or
                                          updates one, also by force, under nous-box/<goal>/ of the box's goal; a
                                          name whose second part reads as a goal's key (g12, G7) must be the box's
                                          goal's own
and, for ``/_relay/<owner>/<name>`` of a repository the goal may merge in (its "merge" list), a POST with a JSON body
of at most 8 KB sent with Content-Length, a GET with none:
  POST pulls                {"head": "nous-box/<goal>/...", "title": "...", "body": "..."}: opens a pull request of
                            that branch to the repository's default branch; 201 {"number", "head_sha", "base", "state"}
  POST pulls/<n>/merge      {"sha": "<head sha>"}: squash-merges it, only when its branch is under nous-box/<goal>/ in
                            the same repository, its base is the default branch, it is open, its head is that sha and
                            the host says it is ready ("clean"); 200 {"merged": true, "sha"}
  GET pulls/<n>/checks      of such a pull request (open or not): 200 {"head_sha", "mergeable_state", "checks": [at
                            most 50 of {"name", "status", "conclusion"}]}, from its head's check runs and then its
                            commit statuses; a name is outside text
  anything else                           refused
A repository on the goal's "made" list is made first, on the first of these calls for it, while it does not exist: with
POST /user/repos under the key's account, private, with a README on its main branch and the description
"nous made <nonce>", and written into the record. One that exists and is not in the record for that goal is refused
(made_taken), whatever it is, from then on: the relay never takes over a repository it did not make. The list it
decides by is the one the call was let through with. No call deletes, renames or changes the settings of a repository.
The redirect needs the host's name and a good list only: it is also given while the checks have not passed or the key
is missing.
Forwarded answers hold the host's body alone; every header and every error text is the relay's own. A redirect of the
code host is neither followed nor passed on. Of a REST answer only the fields named above are passed on, and when the
host declines a merge or a new pull request, its message, at most 300 printable ASCII characters, as "outside_text"
(a check's name: at most 100, in "name").
A refusal is text; merge_sha, merge_not_ready and host_declined are JSON with the detail.

List file (RELAY_LIST, read again for every request and every second):
  {"v": 2, "goals": {"g12": ["owner/name"]}, "written": "2026-01-01T00:00:00+00:00"}
  {"v": 3, "goals": {...}, "merge": {"g12": ["owner/name"]}, "written": ...}: a goal's "merge" rows are of its
  "goals" rows, spelled the same.
  {"v": 4, "goals": {...}, "merge": {...}, "made": {"g12": ["owner/name"]}, "written": ...}: the repositories the goal's
  team reserved, also of its "goals" rows.
  A goal's "goals" rows never name one repository in two spellings.
  Exactly these keys. Missing, broken or older than ten minutes: all is refused. An empty list is a good list; a goal
  that is not there gets nothing (``no_goal``).

Status file (RELAY_STATUS, replaced whole, at the start and at least once a minute):
  {"v": 1, "written", "started", "checked": time or null, "ok": bool, "opened": bool, "why": code or null,
   "list": "ok|old|missing|broken", "goals": n, "checks": {name: result}, "connections": n, "api": "on|off",
   "login": the key's account or null}
  "ok" is the result of the last round of checks and "checked" its end; a reader treats a "checked" older than ten
  minutes as failed. "why" is the code that everything but the redirect is refused with now. "login" is read once
  (GET /user) after a round of checks passed, while the API host is set.

Record (made.json beside the status file, replaced whole): {"v": 1, "made": {"owner/name": "g12"}, "pending":
{"owner/name": {"goal": "g12", "nonce": "<32 hex>"}}, "taken": {...}}, each name in lower case to its goal. "made": the
repositories this relay made. "pending": written with a new random nonce after the host said a name does not exist and
before it is made with that nonce in its description, and kept while the answer is not known (lost, or failing its
check); the next call of that goal makes it again while it does not exist, records it as made when it exists, private,
of the key's account, with the description "nous made <its nonce>" exactly, and as taken otherwise. "taken": names
found existing, refused for every goal. No file: none. A file it cannot read refuses every made repository
(made_record) and is not written again; one that cannot be written before a make refuses it (made_record).

Log (RELAY_LOG, one JSON line per connection, two files of at most 8 MB):
  {"t", "box", "goal", "op", "repo", "branches", "pr", "sha", "out", "in", "s", "verdict"}
  "op" of a REST call is pr_open, pr_merge or pr_checks, "pr" its number (else 0) and "sha" the head it was to merge
  or whose checks were read (else empty). "repo" and "branches" are names that passed their pattern, else empty. "ok"
  means that the host answered the request, not that it accepted every branch of a push. A repository it made has a
  line of its own, op repo_new.

Every refusal carries its code in the ``X-Relay`` header: not_configured, starting, checks, list, busy, bad_request,
not_git, not_listed, no_place, no_goal, too_large, push_encoded, push_list, push_capability, push_branch, push_delete,
push_update, no_name, private, connect, tls, host_refused, not_found, moved, host_answer, api_off, bad_json, pr_head,
pr_base, pr_fork, pr_closed, merge_not_listed, merge_never, merge_sha, merge_not_ready, host_declined,
host_rate_limited, made_account, made_taken, made_record, goal_rate_limited (429: a goal opened 10 pull requests, merged
10, read checks 120 times or tried 3 times to make a repository, each existence check counted, in the last hour).

Memory: bodies pass in both directions in pieces of 64 KB and are never held whole. A connection holds at most a 16 KB
request head, a 64 KB list of changes, a 32 KB head of the host's answer, one piece per direction and the buffers of
one TLS connection: under 1 MB, for at most 32 connections. A REST call holds its 8 KB body and one answer of the
host of at most 1 MB.
"""

import base64
import concurrent.futures
import http.client
import io
import ipaddress
import json
import os
import re
import signal
import socket
import socketserver
import ssl
import stat
import struct
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex

PORT = 8080
CONNECTIONS = 32
OF_ONE_BOX = 16
HEAD_S = 15
CONNECT_S = 10
IDLE_S = 300
TOTAL_S = 3600
PUSH_LIST_S = 60  # for the list of changes of a push
STALE_S = 600  # a list or a round of checks older than this counts as failed
CLOCK_SKEW_S = 60
CHECK_EVERY_S = 180
CHECK_RETRY_S = 10  # after a round that failed
# Longer than the kernel needs to report that nobody on the link has the address (about 3 s), so that only a dropped
# packet ends in a timeout.
CHECK_TIMEOUT_S = 5
HEAD_BYTES = 16 * 1024
ANSWER_HEAD_BYTES = 32 * 1024
BODY_BYTES = 200 * 1024 * 1024
PIECE = 64 * 1024
PUSH_LIST_BYTES = 64 * 1024
PUSH_REFS = 32
LIST_BYTES = 1024 * 1024
LIST_ROWS = 200  # of one goal
GOALS_MAX = 1000
PLACE_MAX_BYTES = 4096
SO_BINDTODEVICE = 25
LOG_FILE_BYTES = 8 * 1024 * 1024
API_BODY_BYTES = 8 * 1024
API_ANSWER_BYTES = 1024 * 1024
OUTSIDE_TEXT = 300
CHECKS = 50  # told of one pull request
CHECK_NAME = 100
RATE_S = 3600
RATES = {"pr_open": 10, "pr_merge": 10, "pr_checks": 120, "repo_new": 3}  # a goal's calls of each in a rolling hour
RECORD = ("made", "pending", "taken")

_NAME = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[A-Za-z0-9_.-]{1,100}"
_REPOSITORY = re.compile(_NAME)
_REQUEST = re.compile(r"(GET|POST) (/[!-~]{1,1000}) HTTP/1\.1")
_TARGET = re.compile(
    rf"/({_NAME}?)(\.git)?/(?:info/refs\?service=(git-upload-pack|git-receive-pack)|(git-upload-pack|git-receive-pack))"
)
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
_KEY = re.compile(r"[A-Za-z0-9_-]{20,255}")
_DIGITS = re.compile(r"[0-9]{1,5}")
_GOAL = re.compile(r"g[1-9][0-9]{0,3}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_INTERFACE = re.compile(r"[0-9.]{7,15}/[0-9]{1,2}")
_LENGTH = re.compile(r"[0-9]{1,12}")
_CHUNK = re.compile(rb"([0-9a-fA-F]{1,8})\r\n")
_PROTOCOL = re.compile(r"version=[0-2]")
_PKT_LENGTH = re.compile(rb"[0-9a-f]{4}")
_SHALLOW = re.compile(rb"shallow (?:[0-9a-f]{40}|[0-9a-f]{64})\n?")
_CHANGE = re.compile(
    rb"([0-9a-f]{40}|[0-9a-f]{64}) ([0-9a-f]{40}|[0-9a-f]{64}) ([!-~]{1,1000})(?:\x00([ -~]{0,4000}))?\n?"
)
_API = re.compile(rf"/_relay/({_NAME})/pulls(?:/([1-9][0-9]{{0,9}})/(merge|checks))?")
_SHA = re.compile(r"[0-9a-f]{40}")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_WORD = re.compile(r"[a-z_]{1,20}")
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")  # an account of the code host
_GOAL_LIKE = re.compile(r"g[0-9]+", re.IGNORECASE)  # a part of a branch name that reads as some goal's key
_BRANCH = re.compile(r"refs/heads/(nous-box/(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*[A-Za-z0-9_][A-Za-z0-9._-]*)")
_CAPABILITY = re.compile(
    r"report-status|report-status-v2|side-band-64k|quiet|atomic|ofs-delta|"
    r"object-format=(?:sha1|sha256)|agent=[!-~]+|session-id=[!-~]+"
)
_OPS = {
    ("GET", "git-upload-pack"): "refs",
    ("POST", "git-upload-pack"): "read",
    ("GET", "git-receive-pack"): "push_refs",
    ("POST", "git-receive-pack"): "push",
}


class Refused(Exception):
    """A request the relay does not carry; ``code`` goes to the client and into the log."""

    def __init__(self, code: str, status: int = 403, data: dict | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.data = data  # a JSON answer's detail


class Ended(Exception):
    """A transfer that stopped after the answer had begun."""


@dataclass(frozen=True)
class Config:
    """The host values. ``parse`` raises ValueError for anything empty or malformed."""

    host: str
    key: str = field(repr=False)
    canary: int
    api_host: str = ""  # empty: no REST calls
    no_merge: frozenset[str] = frozenset()  # lower case

    @classmethod
    def parse(cls, host: str, key: str, canary: str, api_host: str = "", no_merge: str = "") -> "Config":
        if not is_host(host) or not _KEY.fullmatch(key):
            raise ValueError("host value")
        if not _DIGITS.fullmatch(canary) or not 1 <= int(canary) <= 65535:
            raise ValueError("port")
        if api_host and not is_host(api_host):
            raise ValueError("api host")
        never = [name.strip() for name in no_merge.split(",") if name.strip()]
        if not all(is_repository(name) for name in never):
            raise ValueError("no merge")
        return cls(host, key, int(canary), api_host, frozenset(name.lower() for name in never))

    @property
    def authorization(self) -> str:
        return "Basic " + base64.b64encode(f"x-access-token:{self.key}".encode()).decode()


@dataclass(frozen=True)
class Listed:
    """What the last reading of the list file gave. Only ``ok`` has goals with their repositories."""

    state: str
    goals: dict[str, frozenset[str]] = field(default_factory=dict)
    merge: dict[str, frozenset[str]] = field(default_factory=dict)
    made: dict[str, frozenset[str]] = field(default_factory=dict)


def is_host(name: str) -> bool:
    return len(name) <= 253 and _HOST.fullmatch(name) is not None


def is_repository(name: str) -> bool:
    if not _REPOSITORY.fullmatch(name):
        return False
    last = name.partition("/")[2]
    return last not in (".", "..") and not last.endswith(".git")


def unique_keys(pairs: list) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("a key twice")
    return data


def parse_list(raw: bytes, now: float) -> Listed:
    """Raises ValueError or TypeError for anything but the exact format."""
    if len(raw) > LIST_BYTES:
        raise ValueError("size")
    data = json.loads(raw, object_pairs_hook=unique_keys)
    base = {"v", "goals", "written"}
    if type(data) is not dict or not base <= set(data) or set(data) - base not in (set(), {"merge"}, {"merge", "made"}):
        raise ValueError("keys")
    if type(data["v"]) is not int or data["v"] != 2 + len(set(data) - base):  # 2, 3 with merge, 4 with made too
        raise ValueError("version")
    goals = data["goals"]
    if type(goals) is not dict or len(goals) > GOALS_MAX or not all(_GOAL.fullmatch(g) for g in goals):
        raise ValueError("goals")
    for rows in goals.values():
        if type(rows) is not list or len(rows) > LIST_ROWS:
            raise ValueError("repositories")
        if any(type(r) is not str or not is_repository(r) for r in rows):
            raise ValueError("repositories")
        if len({r.lower() for r in rows}) != len(set(rows)):  # one repository in two spellings
            raise ValueError("repositories")
    merge = data.get("merge", {})
    if type(merge) is not dict or not all(goal in goals for goal in merge):
        raise ValueError("merge")
    for goal, rows in merge.items():
        if (
            type(rows) is not list
            or len(rows) > LIST_ROWS
            or not all(type(r) is str and r in goals[goal] for r in rows)
        ):
            raise ValueError("merge")
    made = data.get("made", {})
    if type(made) is not dict or not all(goal in goals for goal in made):
        raise ValueError("made")
    for goal, rows in made.items():
        if (
            type(rows) is not list
            or len(rows) > LIST_ROWS
            or not all(type(r) is str and r in goals[goal] for r in rows)
        ):
            raise ValueError("made")
    written = datetime.fromisoformat(data["written"])
    if written.tzinfo is None or written.timestamp() > now + CLOCK_SKEW_S:
        raise ValueError("written")
    if now - written.timestamp() > STALE_S:
        return Listed("old")
    return Listed(
        "ok",
        {goal: frozenset(rows) for goal, rows in goals.items()},
        {goal: frozenset(rows) for goal, rows in merge.items()},
        {goal: frozenset(rows) for goal, rows in made.items()},
    )


def read_list(path: Path, now: float) -> Listed:
    try:
        with open(path, "rb") as f:
            raw = f.read(LIST_BYTES + 1)
    except OSError:
        return Listed("missing")
    try:
        return parse_list(raw, now)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return Listed("broken")


def read_made(path: Path) -> dict | None:
    """The record of the repositories this relay made, is making and found taken (RECORD): each name, in lower case, to
    its goal. No file: none. None for a file that cannot be read or is not exactly the format, which refuses every made
    repository."""
    try:
        with open(path, "rb") as f:
            raw = f.read(LIST_BYTES + 1)
    except FileNotFoundError:
        return {"v": 1, **{kind: {} for kind in RECORD}}
    except OSError:
        return None
    try:
        data = json.loads(raw, object_pairs_hook=unique_keys) if len(raw) <= LIST_BYTES else None
    except (ValueError, RecursionError):
        return None
    if type(data) is not dict or set(data) != {"v", *RECORD} or data["v"] != 1:
        return None
    ok = all(
        type(data[kind]) is dict
        and all(is_repository(r) and r == r.lower() and record_entry(kind, v) for r, v in data[kind].items())
        for kind in RECORD
    )
    return data if ok else None


def record_entry(kind: str, value: object) -> bool:
    """Whether ``value`` is a goal, or for ``pending`` {"goal", "nonce"}."""
    if kind == "pending":
        if type(value) is not dict or set(value) != {"goal", "nonce"}:
            return False
        nonce, value = value["nonce"], value["goal"]
        if type(nonce) is not str or not _NONCE.fullmatch(nonce):
            return False
    return type(value) is str and bool(_GOAL.fullmatch(value))


# -- which box a connection came from, and which goal it holds --


@dataclass(frozen=True)
class Place:
    """What a box's server says of itself (``place.json``)."""

    box: int
    address: ipaddress.IPv4Interface
    goal: str | None


def read_place(path: Path, box: int) -> Place | None:
    """None for a file that is not exactly one, or that has no address."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with open(fd, "rb") as f:
            raw = f.read(PLACE_MAX_BYTES + 1) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        if not 0 < len(raw) <= PLACE_MAX_BYTES:
            return None
        told = json.loads(raw, object_pairs_hook=unique_keys)
        if set(told) != {"v", "box", "time", "address", "goal", "running"}:
            return None
        if (told["v"], told["box"]) != (1, box) or type(told["v"]) is not int or type(told["box"]) is not int:
            return None
        if told["goal"] is not None and not _GOAL.fullmatch(told["goal"]):
            return None
        return Place(box, ipaddress.IPv4Interface(_INTERFACE.fullmatch(told["address"])[0]), told["goal"])
    except (OSError, ValueError, TypeError, RecursionError):
        return None


def read_places(folder: Path) -> list[Place]:
    found = (read_place(folder / str(n) / "place.json", n) for n in range(1, 10))
    return [place for place in found if place is not None]


def place_of(folder: Path, network: ipaddress.IPv4Network, peer: str) -> Place:
    """The box that has the address ``peer`` on ``network``, the network of the listener. Refused when it is not
    certain."""
    address = ipaddress.IPv4Address(peer)
    found = [p for p in read_places(folder) if p.address.network == network and p.address.ip == address]
    if address not in network or len(found) != 1:
        raise Refused("no_place")
    return found[0]


# -- the body of a request, and the list of changes at the front of a push --


class Body:
    """A request body in pieces. Framing that is not exactly one of the two known forms is refused."""

    def __init__(self, rfile: io.BufferedReader, headers: http.client.HTTPMessage) -> None:
        self.rfile = rfile
        self.held = b""  # read by ``take`` in excess, given out first by ``rest``
        lengths = headers.get_all("Content-Length", [])
        encodings = headers.get_all("Transfer-Encoding", [])
        if len(lengths) + len(encodings) > 1:
            raise Refused("bad_request", 400)
        self.chunked = bool(encodings)
        self.left = 0  # of the body, or of the chunk
        self.total = 0
        self.done = not lengths and not encodings
        if self.chunked and encodings[0].strip().lower() != "chunked":
            raise Refused("bad_request", 400)
        if lengths:
            if not _LENGTH.fullmatch(lengths[0].strip()):
                raise Refused("bad_request", 400)
            self.expect(int(lengths[0]))
            self.done = self.left == 0

    def expect(self, n: int) -> None:
        self.left = n
        self.total += n
        if self.total > BODY_BYTES:
            raise Refused("too_large", 413)

    @property
    def length(self) -> int | None:
        return None if self.chunked else self.total

    def piece(self) -> bytes:
        """The next bytes of the body; empty at its end."""
        if self.done:
            return b""
        try:
            return self._piece()
        except OSError as e:
            raise Refused("bad_request", 400) from e

    def _piece(self) -> bytes:
        if self.chunked and self.left == 0:
            m = _CHUNK.fullmatch(self.rfile.readline(20))
            if not m:
                raise Refused("bad_request", 400)
            self.expect(int(m[1], 16))
            if self.left == 0:
                if self.rfile.read(2) != b"\r\n":
                    raise Refused("bad_request", 400)
                self.done = True
                return b""
        data = self.rfile.read1(min(PIECE, self.left))
        if not data:
            raise Refused("bad_request", 400)
        self.left -= len(data)
        if self.left == 0:
            if not self.chunked:
                self.done = True
            elif self.rfile.read(2) != b"\r\n":
                raise Refused("bad_request", 400)
        return data

    def take(self, n: int) -> bytes:
        while len(self.held) < n:
            data = self.piece()
            if not data:
                raise Refused("push_list")
            self.held += data
        data, self.held = self.held[:n], self.held[n:]
        return data

    def rest(self) -> Iterator[bytes]:
        if self.held:
            data, self.held = self.held, b""
            yield data
        while data := self.piece():
            yield data


def box_branch(ref: str) -> str | None:
    """The branch of ``ref`` when it is one under refs/heads/nous-box/ that git takes, else None."""
    branch = _BRANCH.fullmatch(ref)
    if not branch or len(ref) > 200 or ".." in ref:
        return None
    if any(part.endswith((".", ".lock")) for part in ref.split("/")):
        return None
    return branch[1]


def goal_branch(name: str, goal: str | None) -> bool:
    """Whether ``name`` is a branch of ours under the goal's own prefix, nous-box/<goal>/."""
    return goal is not None and box_branch(f"refs/heads/{name}") is not None and name.startswith(f"nous-box/{goal}/")


def check_change(line: bytes, first: bool, goal: str | None = None) -> tuple[str, int]:
    """(branch, length of its ids) of one change; Refused unless it creates a branch of ours, not under another
    goal's prefix, or updates one of ``goal``'s own. Whether an update is a fast-forward is not known here: on the
    goal's own branches a force is taken."""
    m = _CHANGE.fullmatch(line)
    if not m or len(m[1]) != len(m[2]) or (m[4] is not None) != first:
        raise Refused("push_list")
    old, new, ref = m[1], m[2], m[3].decode("ascii")
    if first:
        capabilities = m[4].decode("ascii").split()
        if not all(_CAPABILITY.fullmatch(c) for c in capabilities):
            raise Refused("push_capability")
        formats = [c for c in capabilities if c.startswith("object-format=")]
        if formats not in ([], ["object-format=sha1"], ["object-format=sha256"]):
            raise Refused("push_capability")
        if (formats == ["object-format=sha256"]) != (len(old) == 64):
            raise Refused("push_list")
    if set(new) == {0x30}:
        raise Refused("push_delete")
    branch = box_branch(ref)
    if branch is None:
        raise Refused("push_branch")
    if set(old) != {0x30} and not goal_branch(branch, goal):
        raise Refused("push_update")
    # Another goal's prefix, in any spelling, is that goal's to make: else it could merge what this box wrote. A bare
    # nous-box/g12 would block every nous-box/g12/... branch.
    if _GOAL_LIKE.fullmatch(branch.split("/")[1]) and not goal_branch(branch, goal):
        raise Refused("push_branch")
    return branch, len(old)


def read_push(body: Body, goal: str | None = None) -> tuple[bytes, list[str]]:
    """The list of changes as sent, and its branches. No branch: the empty request with which git tries the way."""
    sent = b""
    branches: list[str] = []
    sizes: set[int] = set()
    while True:
        prefix = body.take(4)
        if not _PKT_LENGTH.fullmatch(prefix):
            raise Refused("push_list")
        size = int(prefix, 16)
        sent += prefix
        if size == 0:
            break
        if size < 5 or len(sent) + size > PUSH_LIST_BYTES or len(branches) >= PUSH_REFS:
            raise Refused("push_list")
        line = body.take(size - 4)
        sent += line
        if not branches and _SHALLOW.fullmatch(line):
            continue
        branch, ids = check_change(line, first=not branches, goal=goal)
        sizes.add(ids)
        if branch in branches or len(sizes) > 1:
            raise Refused("push_list")
        branches.append(branch)
    if not branches:
        if sent != b"0000" or body.held or body.piece():
            raise Refused("push_list")
        return sent, []
    magic = body.take(4)  # of the pack: nothing else may follow the list
    if magic != b"PACK":
        raise Refused("push_list")
    return sent + magic, branches


# -- the answer --


class AnswerHead:
    """The reading side of a host's answer up to the end of its head."""

    def __init__(self, fp: io.BufferedIOBase) -> None:
        self.fp = fp
        self.left = ANSWER_HEAD_BYTES

    def readline(self, limit: int) -> bytes:
        line = self.fp.readline(min(limit, self.left + 1))
        self.left -= len(line)
        if self.left < 0:
            raise http.client.HTTPException("head")
        return line

    def close(self) -> None:
        self.fp.close()


class Answer(http.client.HTTPResponse):
    """An answer whose head is bounded as a whole, not only by line and number of lines."""

    def begin(self) -> None:
        fp = self.fp
        self.fp = AnswerHead(fp)
        try:
            super().begin()
        finally:
            if self.fp is not None:  # None: closed over a line that is not http
                self.fp = fp


class KeyScan:
    """Passes bytes on and raises Ended when one of ``secrets`` is among them, also across two pieces."""

    def __init__(self, secrets: list[bytes]) -> None:
        self.secrets = secrets
        self.keep = max(len(s) for s in secrets) - 1
        self.held = b""

    def feed(self, data: bytes) -> bytes:
        data = self.held + data
        if any(s in data for s in self.secrets):
            raise Ended("key")
        cut = max(len(data) - self.keep, 0)
        self.held = data[cut:]
        return data[:cut]

    def end(self) -> bytes:
        return self.held


# -- the code host's REST API --


def host_json(status: int, remaining: str | None, raw: bytes, secrets: list[bytes], declinable: bool) -> dict:
    """The JSON object of a 2xx answer of the REST API; Refused with the relay's code for any other. ``remaining``:
    its X-RateLimit-Remaining. ``declinable``: a merge or a new pull request, which the host may decline."""
    if any(secret in raw for secret in secrets):
        raw = b""  # an answer that holds the key gives nothing of itself
    if status == 429 or (status == 403 and remaining == "0"):
        raise Refused("host_rate_limited", 429)
    if status in (401, 403):
        raise Refused("host_refused")
    if status == 404:
        raise Refused("not_found", 404)
    if 300 <= status < 400:
        raise Refused("moved", 502)
    try:
        data = json.loads(raw, object_pairs_hook=unique_keys) if len(raw) <= API_ANSWER_BYTES else None
    except (ValueError, RecursionError):
        data = None
    if data is not None and any(secret in json.dumps(data).encode() for secret in secrets):
        data = None  # the key spelled in escapes
    if declinable and status in (405, 409, 422):
        raise Refused("host_declined", 409, {"outside_text": outside_text(data)})
    if not 200 <= status < 300 or type(data) is not dict:
        raise Refused("host_answer", 502)
    return data


def outside_text(data: object) -> str:
    """The host's own words of why: its message and those of its errors, clipped, printable ASCII."""
    if type(data) is not dict:
        return ""
    errors = data.get("errors") if type(data.get("errors")) is list else []
    said = [data.get("message")] + [e.get("message") for e in errors if type(e) is dict]
    return clipped(" ".join(part for part in said if type(part) is str), OUTSIDE_TEXT)


def clipped(text: str, most: int) -> str:
    """``text`` as at most ``most`` printable ASCII characters."""
    return "".join(ch if " " <= ch <= "~" else "?" for ch in text[:most])


def keys_own(repository: dict, repo: str, login: str) -> bool:
    """Whether the host's answer is of ``repo``, private, of the key's account ``login``."""
    owner = repository.get("owner")
    return (
        repository.get("private") is True
        and str(repository.get("full_name")).lower() == repo.lower()
        and type(owner) is dict
        and str(owner.get("login")).lower() == login.lower()
    )


def default_branch(repository: dict, repo: str) -> str:
    """The default branch the host names for ``repo``; ``moved`` when it names the repository otherwise."""
    name, branch = repository.get("full_name"), repository.get("default_branch")
    if type(name) is not str or type(branch) is not str or not _REF.fullmatch(branch) or ".." in branch:
        raise Refused("host_answer", 502)
    if name.lower() != repo.lower():
        raise Refused("moved", 502)
    return branch


def opened(pull: dict) -> dict:
    """What the member is told of a pull request the host made."""
    try:
        number, sha, base, state = pull["number"], pull["head"]["sha"], pull["base"]["ref"], pull["state"]
    except (KeyError, TypeError):
        raise Refused("host_answer", 502) from None
    if type(number) is not int or not 1 <= number < 10**10 or not all(type(x) is str for x in (sha, base, state)):
        raise Refused("host_answer", 502)
    if not _SHA.fullmatch(sha) or not _REF.fullmatch(base) or not _WORD.fullmatch(state):
        raise Refused("host_answer", 502)
    return {"number": number, "head_sha": sha, "base": base, "state": state}


def read_pull(pull: dict, repo: str, goal: str | None) -> tuple[str, str, str, bool, str | None]:
    """(branch, head sha, state, merged, mergeable_state) of a pull request of the goal's own branch in ``repo`` to
    its default branch; Refused with the reason otherwise."""
    try:
        head, base = pull["head"], pull["base"]
        ref, at, head_repo = head["ref"], head["sha"], head["repo"]
        base_ref, base_name, default = base["ref"], base["repo"]["full_name"], base["repo"]["default_branch"]
        state, merged, ready = pull["state"], pull["merged"], pull["mergeable_state"]
    except (KeyError, TypeError):
        raise Refused("host_answer", 502) from None
    if not all(type(x) is str for x in (ref, at, base_ref, base_name, default, state)) or type(merged) is not bool:
        raise Refused("host_answer", 502)
    if not _SHA.fullmatch(at) or (ready is not None and type(ready) is not str):
        raise Refused("host_answer", 502)
    if not goal_branch(ref, goal):
        raise Refused("pr_head")
    name = head_repo.get("full_name") if type(head_repo) is dict else None  # null: the fork is gone
    if type(name) is not str or not name.lower() == base_name.lower() == repo.lower():
        raise Refused("pr_fork")
    if base_ref != default:
        raise Refused("pr_base")
    return ref, at, state, merged, ready


def state_word(ready: str | None) -> str:
    """The host's mergeable_state as a word of ours; null and anything odd: unknown."""
    return ready if ready is not None and _WORD.fullmatch(ready) else "unknown"


def check_pull(pull: dict, repo: str, goal: str | None, sha: str) -> str:
    """The branch of a pull request that may be merged as it is now; Refused with the reason otherwise."""
    ref, at, state, merged, ready = read_pull(pull, repo, goal)
    if state != "open" or merged:
        raise Refused("pr_closed")
    if at != sha:
        raise Refused("merge_sha", 409, {"head_sha": at})
    if ready != "clean":  # null and unknown: the host has not worked it out yet
        raise Refused("merge_not_ready", 409, {"mergeable_state": state_word(ready)})
    return ref


def checks_of(runs: dict, statuses: dict | None) -> list[dict]:
    """At most CHECKS of {"name", "status", "conclusion"}: the check runs, then the commit statuses."""
    try:
        found = [(r["name"], r["status"], r["conclusion"]) for r in runs["check_runs"]]
        if statuses is not None:  # a commit status is done unless pending, and its state is how it ended
            found += [
                (
                    x["context"],
                    "pending" if x["state"] == "pending" else "completed",
                    None if x["state"] == "pending" else x["state"],
                )
                for x in statuses["statuses"]
            ]
    except (KeyError, TypeError):
        raise Refused("host_answer", 502) from None
    for name, status, end in found:
        if type(name) is not str or type(status) is not str or not _WORD.fullmatch(status):
            raise Refused("host_answer", 502)
        if end is not None and (type(end) is not str or not _WORD.fullmatch(end)):
            raise Refused("host_answer", 502)
    return [{"name": clipped(n, CHECK_NAME), "status": st, "conclusion": e} for n, st, e in found[:CHECKS]]


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


class RequestLog:
    """Bounded JSON lines. Every text is a code of this file or a name that has passed its pattern."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def write(
        self,
        place: Place | None,
        *,
        op: str,
        repo: str,
        branches: list[str],
        out: int,
        in_: int,
        seconds: float,
        verdict: str,
        pr: int = 0,
        sha: str = "",
    ) -> None:
        row = {
            "t": stamp(time.time()),
            "box": place.box if place else 0,
            "goal": place.goal or "" if place else "",
            "op": op,
            "repo": repo,
            "branches": branches,
            "pr": pr,
            "sha": sha,
            "out": out,
            "in": in_,
            "s": round(seconds, 1),
            "verdict": verdict,
        }
        line = json.dumps(row).encode("ascii") + b"\n"
        try:
            with self.lock:
                if self.path.exists() and self.path.stat().st_size + len(line) > LOG_FILE_BYTES:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                with open(self.path, "ab") as f:
                    f.write(line)
        except OSError as e:
            report("log", e)


def report(what: str, e: BaseException) -> None:
    print(f"{what}: {type(e).__name__}", file=sys.stderr, flush=True)


def resolve_ipv4(host: str) -> list[str]:
    info = socket.getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in info))


def dial_ipv4(ip: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((str(ipaddress.IPv4Address(ip)), port), timeout)


def ordinary_public(a: ipaddress.IPv4Address) -> bool:
    return a.is_global and not a.is_multicast


@dataclass(eq=False)
class Connection:
    client: socket.socket
    started: float
    deadline: float
    place: Place | None = None
    op: str = ""
    repo: str = ""
    forwarding: bool = False
    branches: list[str] = field(default_factory=list)
    pr: int = 0
    sha: str = ""
    out: int = 0
    in_: int = 0
    verdict: str = ""  # set by whoever ends the connection first
    upstream: socket.socket | None = None

    def end(self, verdict: str) -> None:
        self.verdict = self.verdict or verdict
        for s in (self.client, self.upstream):
            if s is not None:
                try:
                    socket.socket.shutdown(s, socket.SHUT_RDWR)  # wakes the thread that waits on it
                except OSError:
                    pass


class Relay:
    """The state of one relay: its list, its checks and its connections."""

    def __init__(
        self, host: str | None, config: Config | None, list_path: Path, status: Path, log: RequestLog, places: Path
    ) -> None:
        self.host = host  # known without the other host values too: the redirect needs it alone
        self.config = config
        self.list_path = list_path
        self.status_path = status
        self.log = log
        self.places = places
        self.tls = ssl.create_default_context()
        self.lock = threading.Lock()
        self.connections: set[Connection] = set()
        self.opened = False  # the first round of checks has passed
        self.ok = False  # the last round of checks passed
        self.checked: float | None = None  # monotonic, at its end
        self.checked_at: float | None = None  # the same, wall time
        self.results: dict[str, str] = {}
        self.started_at = time.time()
        # shortcut: counted in memory, so a restart of the relay forgets them; keep a file if restarts get common
        self.spent: dict[tuple[str, str], deque[float]] = {}
        self.login: str | None = None  # the account of the key, read from the REST API once the checks passed
        # The repositories this relay made, kept beside the status: it never takes one it did not make.
        self.made_path = status.with_name("made.json")
        self.record = read_made(self.made_path)
        self.made_lock = threading.Lock()  # one check, make and record at a time; a known name needs none

    # -- decisions --

    def spend(self, goal: str, op: str) -> None:
        """Counts one REST call of ``goal``; Refused when it has made RATES[op] of them in the last hour."""
        now = time.monotonic()
        with self.lock:
            times = self.spent.setdefault((goal, op), deque())
            while times and now - times[0] >= RATE_S:
                times.popleft()
            if len(times) >= RATES[op]:
                raise Refused("goal_rate_limited", 429)
            times.append(now)

    def why_closed(self, listed: Listed) -> str | None:
        """The code everything but the redirect is refused with now; None when the relay is open."""
        if self.config is None:
            return "not_configured"
        if not self.opened:
            return "starting"
        if not self.ok or self.checked is None or time.monotonic() - self.checked > STALE_S:
            return "checks"
        return None if listed.state == "ok" else "list"

    def open_listed(self, place: Place) -> Listed:
        """The list, read once; Refused while the relay is closed, or when the place's goal is not in it."""
        listed = read_list(self.list_path, time.time())
        if why := self.why_closed(listed):
            raise Refused(why)
        if place.goal not in listed.goals:
            raise Refused("no_goal")
        return listed

    def open_list(self, place: Place, merge: bool = False) -> frozenset[str]:
        """The repositories of the place's goal, or with ``merge`` those it may merge in; Refused while the relay is
        closed, or when it has none."""
        listed = self.open_listed(place)
        return listed.merge.get(place.goal, frozenset()) if merge else listed.goals[place.goal]

    def sweep(self) -> None:
        """End every connection that is over its time or that would be refused now."""
        listed = read_list(self.list_path, time.time())
        why = self.why_closed(listed)
        now = time.monotonic()
        places = {place.box: place for place in read_places(self.places)}
        for c in list(self.connections):
            if now > c.deadline:
                c.end("ended:time")
            elif c.place and places.get(c.place.box) != c.place:
                c.end("ended:goal")
            elif c.forwarding and (why or c.repo not in listed.goals.get(c.place.goal, ())):
                c.end("ended:" + (why or "not_listed"))

    # -- the code host --

    def connect(self, c: Connection, host: str) -> http.client.HTTPSConnection:
        try:
            ips = resolve_ipv4(host)
        except (OSError, UnicodeError) as e:
            raise Refused("no_name", 502) from e
        if not ips:
            raise Refused("no_name", 502)
        if not all(ordinary_public(ipaddress.IPv4Address(ip)) for ip in ips):
            raise Refused("private", 502)
        try:
            plain = dial_ipv4(ips[0], 443, CONNECT_S)
        except OSError as e:
            raise Refused("connect", 502) from e
        try:
            c.upstream = self.tls.wrap_socket(plain, server_hostname=host)
        except OSError as e:
            plain.close()
            raise Refused("tls", 502) from e
        if c.verdict:  # ended while it was connecting
            raise Ended("time")
        c.upstream.settimeout(IDLE_S)
        conn = http.client.HTTPSConnection(host, context=self.tls)
        conn.sock = c.upstream
        conn.response_class = Answer
        return conn

    # -- checks --

    def run_checks(self) -> None:
        """One round: every target must end in a timeout; anything else, or no target, is a failure."""
        try:
            targets = check_targets(self.config)
        except (OSError, ValueError):
            targets = {}
        with concurrent.futures.ThreadPoolExecutor(max(len(targets), 1)) as pool:
            results = list(pool.map(lambda t: check(*t), targets.values()))
        self.results = dict(zip(targets, results, strict=True))
        self.ok = bool(results) and all(x == "timeout" for x in results)
        self.checked, self.checked_at = time.monotonic(), time.time()
        self.opened = self.opened or self.ok
        self.write_status()
        if self.ok and self.login is None and self.config.api_host:
            self.read_login()

    def read_login(self) -> None:
        """The account of the key (GET /user), into the status. Never raises: it is asked again after the next round."""
        now = time.monotonic()
        try:
            login = api_call(self, Connection(None, now, now), "GET", "/user").get("login")
        except Exception as e:
            report("login", e)
            return
        if type(login) is str and _LOGIN.fullmatch(login):
            self.login = login
            self.write_status()

    def remember(self, repo: str, value: str | dict, kind: str | None) -> bool:
        """Moves ``repo`` out of pending, into ``kind`` (one of RECORD) as ``value`` (its goal, or for pending
        {"goal", "nonce"}) unless None, and writes the record: False when it could not be written. In memory first;
        called under made_lock."""
        self.record["pending"].pop(repo.lower(), None)
        if kind:
            self.record[kind][repo.lower()] = value
        tmp = self.made_path.with_name(self.made_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(self.record), encoding="ascii")
            os.replace(tmp, self.made_path)
        except OSError as e:
            report("made", e)
            return False
        return True

    def write_status(self) -> None:
        listed = read_list(self.list_path, time.time())
        data = {
            "v": 1,
            "written": stamp(time.time()),
            "started": stamp(self.started_at),
            "checked": stamp(self.checked_at) if self.checked_at else None,
            "ok": self.ok,
            "opened": self.opened,
            "why": self.why_closed(listed),
            "list": listed.state,
            "goals": len(listed.goals),
            "checks": self.results,
            "connections": len(self.connections),
            "api": "on" if self.config and self.config.api_host else "off",
            "login": self.login,
        }
        tmp = self.status_path.with_name(self.status_path.name + ".tmp")
        try:
            with self.lock:
                tmp.write_text(json.dumps(data), encoding="ascii")
                os.replace(tmp, self.status_path)
        except OSError as e:
            report("status", e)

    # -- running --

    def checks_forever(self) -> None:
        while True:
            self.run_checks()
            time.sleep(CHECK_EVERY_S if self.ok else CHECK_RETRY_S)

    def sweep_forever(self) -> None:
        while True:
            time.sleep(1)
            self.sweep()

    def status_forever(self) -> None:
        while True:
            time.sleep(60)
            self.write_status()

    def serve(self, sockets: list[tuple[socket.socket, ipaddress.IPv4Network]]) -> None:
        """Runs until something fails; the program then ends and comes back closed."""
        servers = [Server(s, network, self) for s, network in sockets]
        works = [self.checks_forever, self.sweep_forever, self.status_forever]
        for work in works + [server.serve_forever for server in servers[1:]]:
            threading.Thread(target=or_exit, args=(work,), daemon=True).start()
        print("listening", *(server.server_address[1] for server in servers), flush=True)
        servers[0].serve_forever()


def or_exit(work) -> None:
    try:
        work()
    except BaseException as e:
        report(work.__name__, e)
    os._exit(1)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, s: socket.socket, network: ipaddress.IPv4Network, relay: Relay) -> None:
        self.relay = relay
        self.network = network
        super().__init__(s.getsockname(), Handler, bind_and_activate=False)
        self.socket.close()
        self.socket = s

    def process_request(self, request: socket.socket, client_address) -> None:
        now = time.monotonic()
        c = Connection(request, now, now + HEAD_S)
        try:
            c.place = place_of(self.relay.places, self.network, client_address[0])
        except (Refused, ValueError):
            pass
        same = [o for o in list(self.relay.connections) if c.place and o.place and o.place.box == c.place.box]
        if len(self.relay.connections) >= CONNECTIONS or len(same) >= OF_ONE_BOX:
            try:
                request.settimeout(1)
                request.sendall(refusal(Refused("busy", 503)))
            except OSError:
                pass
            self.relay.log.write(c.place, op="", repo="", branches=[], out=0, in_=0, seconds=0, verdict="busy")
            self.shutdown_request(request)
            return
        self.relay.connections.add(c)
        try:
            super().process_request(request, c)
        except BaseException:  # no thread for it
            self.relay.connections.discard(c)
            raise

    def process_request_thread(self, request: socket.socket, client_address: Connection) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.relay.connections.discard(client_address)

    def handle_error(self, request, client_address) -> None:
        report("request", sys.exception())


def refusal(e: Refused) -> bytes:
    if e.data is not None:
        return reply(e.status, e.code, "application/json", json.dumps({"error": e.code, **e.data}))
    return reply(e.status, e.code, "text/plain", f"relay: {e.code}\n")


def reply(status: int, code: str, kind: str, text: str) -> bytes:
    return (
        f"HTTP/1.1 {status} relay\r\nX-Relay: {code}\r\nContent-Type: {kind}\r\n"
        f"Content-Length: {len(text)}\r\nConnection: close\r\n\r\n{text}"
    ).encode("ascii")


def api_call(relay: Relay, c: Connection, method: str, path: str, body: dict | None = None) -> dict:
    """One call to the REST API over a connection of its own, closed before this returns."""
    config = relay.config
    conn = relay.connect(c, config.api_host)
    data = json.dumps(body).encode("ascii") if body is not None else b""
    try:
        conn.putrequest(method, path)  # adds Host and Accept-Encoding: identity
        conn.putheader("Authorization", f"Bearer {config.key}")
        conn.putheader("Accept", "application/vnd.github+json")
        conn.putheader("X-GitHub-Api-Version", "2022-11-28")
        conn.putheader("User-Agent", "nous-relay")
        conn.putheader("Connection", "close")
        if method != "GET":
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(data)))
        conn.endheaders(data or None)
        c.out += len(data)
        r = conn.getresponse()
        raw = r.read(API_ANSWER_BYTES + 1)
        c.in_ += len(raw)
    except (OSError, http.client.HTTPException) as e:
        raise Refused("host_answer", 502) from e
    finally:
        upstream, c.upstream = c.upstream, None
        if upstream is not None:
            try:
                socket.socket.shutdown(upstream, socket.SHUT_RDWR)  # the answer's file still holds the socket
            except OSError:
                pass
            upstream.close()
    secrets = [config.key.encode(), config.authorization.partition(" ")[2].encode()]
    return host_json(r.status, r.getheader("X-RateLimit-Remaining"), raw, secrets, method != "GET")


class Handler(socketserver.StreamRequestHandler):
    """One connection, one request. ``client_address`` is its Connection."""

    def handle(self) -> None:
        c: Connection = self.client_address
        relay: Relay = self.server.relay
        self.connection.settimeout(IDLE_S)
        try:
            self.carry(c, relay)
            c.verdict = c.verdict or "ok"
        except Refused as e:
            c.verdict = c.verdict or e.code
            self.refuse(e)
        except Ended as e:
            c.verdict = c.verdict or f"ended:{e}"
        except (OSError, ValueError, http.client.HTTPException):
            c.verdict = c.verdict or "ended:error"
        finally:
            if c.upstream is not None:
                try:
                    socket.socket.shutdown(c.upstream, socket.SHUT_RDWR)
                except OSError:
                    pass
                c.upstream.close()
            relay.log.write(
                c.place,
                op=c.op,
                repo=c.repo,
                branches=c.branches,
                out=c.out,
                in_=c.in_,
                seconds=time.monotonic() - c.started,
                verdict=c.verdict or "ended:error",
                pr=c.pr,
                sha=c.sha,
            )

    def finish(self) -> None:
        try:
            super().finish()
        except OSError:
            pass

    def refuse(self, e: Refused) -> None:
        """Answer, then read on for a moment: unread bytes would turn the close into a reset of the answer."""
        try:
            self.connection.settimeout(1)
            self.connection.sendall(refusal(e))
            self.connection.shutdown(socket.SHUT_WR)
            until = time.monotonic() + 1
            while time.monotonic() < until and self.connection.recv(PIECE):
                pass
        except OSError:
            pass

    def read_head(self) -> tuple[str, str, http.client.HTTPMessage]:
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.rfile.readline(HEAD_BYTES - len(head))
            head += line
            if not line.endswith(b"\r\n"):
                raise Refused("bad_request", 400)
        first, _, rest = head.partition(b"\r\n")
        m = _REQUEST.fullmatch(first.decode("latin1"))
        if not m or re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r[^\n]|\n[ \t]", rest):
            raise Refused("bad_request", 400)
        try:
            return m[1], m[2], http.client.parse_headers(io.BytesIO(rest))
        except http.client.HTTPException as e:
            raise Refused("bad_request", 400) from e

    def carry(self, c: Connection, relay: Relay) -> None:
        method, target, headers = self.read_head()
        if c.place is None:
            raise Refused("no_place")
        c.deadline = c.started + TOTAL_S
        if target.startswith("/_relay/"):
            return self.rest(c, relay, method, target, headers)
        m = _TARGET.fullmatch(target)
        service = m and (m[3] if method == "GET" else m[4])
        if not service or not is_repository(m[1]):
            relay.open_list(c.place)
            raise Refused("not_git")
        c.op, c.repo = _OPS[method, service], m[1]
        if c.op == "refs" and relay.host is not None:
            listed = read_list(relay.list_path, time.time())
            if listed.state == "ok" and c.place.goal in listed.goals and c.repo not in listed.goals[c.place.goal]:
                return self.redirect(c, f"https://{relay.host}{target}")
        listed = relay.open_listed(c.place)
        if c.repo not in listed.goals[c.place.goal]:
            raise Refused("not_listed")
        self.made_ready(c, relay, c.repo, listed)
        body = Body(self.rfile, headers)
        first = b""
        if method == "GET":
            if not body.done:
                raise Refused("bad_request", 400)
            path = f"/{c.repo}.git/info/refs?service={service}"
        else:
            if headers.get_all("Content-Type") != [f"application/x-{service}-request"]:
                raise Refused("not_git")
            path = f"/{c.repo}.git/{service}"
        encodings = headers.get_all("Content-Encoding", [])
        if c.op == "push" and encodings:
            raise Refused("push_encoded")
        if encodings not in ([], ["gzip"]):
            raise Refused("bad_request", 400)
        if c.op == "push":
            c.deadline = min(c.deadline, time.monotonic() + PUSH_LIST_S)
            first, c.branches = read_push(body, c.place.goal)
            c.deadline = c.started + TOTAL_S
            if not c.branches:
                return self.answer_empty(service)
            if c.repo not in relay.open_list(c.place):  # the list of changes may have taken a while
                raise Refused("not_listed")
        c.forwarding = True
        self.forward(c, relay, method, path, service, headers, first, body)

    def rest(self, c: Connection, relay: Relay, method: str, target: str, headers) -> None:
        """A pull request opened or merged through the code host's REST API."""
        m = _API.fullmatch(target)
        if not m or method != ("GET" if m[3] == "checks" else "POST") or not is_repository(m[1]):
            relay.open_list(c.place)
            raise Refused("not_git")
        c.op, c.repo, c.pr = {"merge": "pr_merge", "checks": "pr_checks"}.get(m[3], "pr_open"), m[1], int(m[2] or 0)
        listed = relay.open_listed(c.place)
        if not relay.config.api_host:
            raise Refused("api_off")
        if c.repo.lower() in relay.config.no_merge:
            raise Refused("merge_never")
        if c.repo not in listed.goals[c.place.goal]:
            raise Refused("not_listed")
        if c.repo not in listed.merge.get(c.place.goal, ()):
            raise Refused("merge_not_listed")
        self.made_ready(c, relay, c.repo, listed)
        if c.op == "pr_checks":
            return self.checks(c, relay, headers)
        given = self.read_json(headers)
        if c.pr:
            return self.merge(c, relay, given)
        if not {"head", "title"} <= set(given) <= {"head", "title", "body"}:
            raise Refused("bad_json", 400)
        head, title, text = given["head"], given["title"], given.get("body", "")
        if not all(type(x) is str for x in (head, title, text)) or not 1 <= len(title) <= 200 or len(text) > 4000:
            raise Refused("bad_json", 400)
        if not goal_branch(head, c.place.goal):
            raise Refused("pr_head")
        c.branches = [head]
        relay.spend(c.place.goal, c.op)
        base = default_branch(self.api(c, relay, "GET", f"/repos/{c.repo}"), c.repo)
        made = {"title": title, "body": text, "head": head, "base": base, "draft": False}
        pull = opened(self.api(c, relay, "POST", f"/repos/{c.repo}/pulls", made))
        c.pr = pull["number"]
        self.wfile.write(reply(201, "ok", "application/json", json.dumps(pull)))

    def merge(self, c: Connection, relay: Relay, given: dict) -> None:
        if set(given) != {"sha"} or type(given["sha"]) is not str or not _SHA.fullmatch(given["sha"]):
            raise Refused("bad_json", 400)
        c.sha = given["sha"]
        relay.spend(c.place.goal, c.op)
        pull = self.api(c, relay, "GET", f"/repos/{c.repo}/pulls/{c.pr}")
        c.branches = [check_pull(pull, c.repo, c.place.goal, c.sha)]
        if c.repo not in relay.open_list(c.place, merge=True):  # the host's answer may have taken a while
            raise Refused("merge_not_listed")
        # The host refuses it when the head moved since it was read: no admin or bypass field, ever.
        done = self.api(
            c, relay, "PUT", f"/repos/{c.repo}/pulls/{c.pr}/merge", {"sha": c.sha, "merge_method": "squash"}
        )
        if done.get("merged") is not True or type(done.get("sha")) is not str or not _SHA.fullmatch(done["sha"]):
            raise Refused("host_answer", 502)
        self.wfile.write(reply(200, "ok", "application/json", json.dumps({"merged": True, "sha": done["sha"]})))

    def checks(self, c: Connection, relay: Relay, headers) -> None:
        """The checks of a pull request's head, and whether the host would merge it."""
        if headers.get_all("Transfer-Encoding") or headers.get_all("Content-Length", ["0"]) != ["0"]:
            raise Refused("bad_request", 400)
        relay.spend(c.place.goal, c.op)
        ref, c.sha, _, _, ready = read_pull(
            self.api(c, relay, "GET", f"/repos/{c.repo}/pulls/{c.pr}"), c.repo, c.place.goal
        )
        c.branches = [ref]
        runs = self.api(c, relay, "GET", f"/repos/{c.repo}/commits/{c.sha}/check-runs?per_page={CHECKS}")
        small = type(runs.get("check_runs")) is list and len(runs["check_runs"]) < CHECKS
        statuses = (
            self.api(c, relay, "GET", f"/repos/{c.repo}/commits/{c.sha}/status?per_page={CHECKS}") if small else None
        )
        told = {"head_sha": c.sha, "mergeable_state": state_word(ready), "checks": checks_of(runs, statuses)}
        self.wfile.write(reply(200, "ok", "application/json", json.dumps(told)))

    def read_json(self, headers) -> dict:
        """The JSON object of a REST request: Content-Length alone, at most 8 KB."""
        lengths = headers.get_all("Content-Length", [])
        if headers.get_all("Transfer-Encoding") or headers.get_all("Content-Encoding") or len(lengths) != 1:
            raise Refused("bad_request", 400)
        if not _LENGTH.fullmatch(lengths[0].strip()):
            raise Refused("bad_request", 400)
        if int(lengths[0]) > API_BODY_BYTES:
            raise Refused("too_large", 413)
        if headers.get_all("Content-Type") != ["application/json"]:
            raise Refused("bad_json", 400)
        raw = self.rfile.read(int(lengths[0]))
        if len(raw) != int(lengths[0]):
            raise Refused("bad_request", 400)
        try:
            given = json.loads(raw, object_pairs_hook=unique_keys)
        except (ValueError, RecursionError):
            raise Refused("bad_json", 400) from None
        if type(given) is not dict:
            raise Refused("bad_json", 400)
        return given

    def api(self, c: Connection, relay: Relay, method: str, path: str, body: dict | None = None) -> dict:
        return api_call(relay, c, method, path, body)

    def made_ready(self, c: Connection, relay: Relay, repo: str, listed: Listed) -> None:
        """Makes ``repo`` when ``listed``, the list the call was let through with, says the box's goal may make it and
        it does not exist: private, with a main branch. Refused for one that exists and this relay did not make for that
        goal: it never takes one over."""
        goal, key, record = c.place.goal, repo.lower(), relay.record
        if repo not in listed.made.get(goal, ()):
            return
        if record is None:
            raise Refused("made_record")
        if record["made"].get(key) == goal:  # made and taken are only ever added to: no lock to decide by them
            return
        if key in record["made"] or key in record["taken"]:
            raise Refused("made_taken")
        with relay.made_lock:
            if record["made"].get(key) == goal:  # made by another call meanwhile
                return
            pending = record["pending"].get(key)
            if key in record["made"] or key in record["taken"] or (pending and pending["goal"] != goal):
                raise Refused("made_taken")
            if relay.login is None:
                raise Refused("starting")
            owner, _, name = repo.partition("/")
            if owner.lower() != relay.login.lower():
                raise Refused("made_account")
            if not relay.config.api_host:
                raise Refused("api_off")
            relay.spend(goal, "repo_new")
            try:
                told = self.api(c, relay, "GET", f"/repos/{repo}")
            except Refused as e:
                if e.code != "not_found":
                    raise
                told = None
            if told is not None:  # it exists: this relay's only when a make of this goal had its answer lost
                mark = pending and f"nous made {pending['nonce']}"  # anyone else's has another description
                if not mark or not keys_own(told, repo, relay.login) or told.get("description") != mark:
                    relay.remember(repo, goal, "taken")
                    raise Refused("made_taken")
            else:
                nonce = token_hex(16)
                if not relay.remember(repo, {"goal": goal, "nonce": nonce}, "pending"):  # on disk before the make
                    record["pending"].pop(key)
                    raise Refused("made_record")
                made = {
                    "name": name,
                    "private": True,
                    "auto_init": True,
                    "has_wiki": False,
                    "description": f"nous made {nonce}",
                }
                try:
                    told = self.api(c, relay, "POST", "/user/repos", made)
                except Ended:  # only while connecting: nothing was sent
                    relay.remember(repo, goal, None)
                    raise
                except Refused as e:
                    if e.code != "host_answer":  # the host surely did not make it: nothing of it to take later
                        relay.remember(repo, goal, None)
                    raise
                if not keys_own(told, repo, relay.login):
                    raise Refused("host_answer", 502)
            relay.remember(repo, goal, "made")
        relay.log.write(c.place, op="repo_new", repo=repo, branches=[], out=0, in_=0, seconds=0, verdict="ok")

    def redirect(self, c: Connection, url: str) -> None:
        c.verdict = "redirect"
        self.wfile.write(
            f"HTTP/1.1 302 relay\r\nLocation: {url}\r\nCache-Control: no-store\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii")
        )

    def answer_empty(self, service: str) -> None:
        self.wfile.write(
            f"HTTP/1.1 200 relay\r\nContent-Type: application/x-{service}-result\r\nCache-Control: no-store\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii")
        )

    def forward(self, c, relay, method: str, path: str, service: str, headers, first: bytes, body: Body) -> None:
        conn = relay.connect(c, relay.config.host)
        config = relay.config
        conn.putrequest(method, path)  # adds Host and Accept-Encoding: identity
        conn.putheader("Authorization", config.authorization)
        conn.putheader("User-Agent", "git/2 (relay)")
        conn.putheader("Accept", "*/*")
        conn.putheader("Connection", "close")
        protocol = headers.get_all("Git-Protocol", [])
        if len(protocol) == 1 and _PROTOCOL.fullmatch(protocol[0]):
            conn.putheader("Git-Protocol", protocol[0])
        if method == "POST":
            encoding = headers.get("Content-Encoding")
            conn.putheader("Content-Type", f"application/x-{service}-request")
            if encoding:
                conn.putheader("Content-Encoding", encoding)
            if body.chunked:
                conn.putheader("Transfer-Encoding", "chunked")
            else:
                conn.putheader("Content-Length", str(body.length))
        try:
            conn.endheaders()
            self.send_body(c, conn, first, body)
            r = conn.getresponse()
        except (OSError, http.client.HTTPException) as e:
            raise Refused("host_answer", 502) from e
        self.answer(c, relay, r, service, "advertisement" if method == "GET" else "result")

    def send_body(self, c: Connection, conn: http.client.HTTPSConnection, first: bytes, body: Body) -> None:
        def send(data: bytes) -> None:
            conn.send(b"%x\r\n%b\r\n" % (len(data), data) if body.chunked else data)
            c.out += len(data)

        pieces = body.rest()
        data = first or next(pieces, b"")
        try:
            while data:
                send(data)
                data = next(pieces, b"")
            if body.chunked:
                conn.send(b"0\r\n\r\n")
        except OSError:  # the host stopped reading: its answer may say why
            pass

    def answer(self, c: Connection, relay: Relay, r: http.client.HTTPResponse, service: str, kind: str) -> None:
        if r.status in (401, 403):
            raise Refused("host_refused")
        if r.status == 404:
            raise Refused("not_found", 404)
        if 300 <= r.status < 400:
            raise Refused("moved", 502)
        content_type = f"application/x-{service}-{kind}"
        if r.status != 200 or r.headers.get_all("Content-Type") != [content_type]:
            raise Refused("host_answer", 502)
        if r.getheader("Content-Encoding", "identity") != "identity":
            raise Refused("host_answer", 502)
        if r.length is None and not r.chunked:  # its end could not be told from a cut
            raise Refused("host_answer", 502)
        config = relay.config
        scan = KeyScan([config.key.encode(), config.authorization.partition(" ")[2].encode()])
        self.wfile.write(
            f"HTTP/1.1 200 relay\r\nContent-Type: {content_type}\r\nCache-Control: no-store\r\n"
            "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        left = r.length  # None: chunked
        try:
            while left != 0 and (data := r.read1(PIECE if left is None else min(PIECE, left))):
                if left is not None:
                    left -= len(data)
                c.in_ += len(data)
                self.pass_on(scan.feed(data))
        except (OSError, http.client.HTTPException) as e:
            raise Ended("cut") from e
        if left:
            raise Ended("cut")
        self.pass_on(scan.end())
        self.wfile.write(b"0\r\n\r\n")

    def pass_on(self, data: bytes) -> None:
        if data:
            self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))


# -- the networks, read from the kernel's table --


def parse_routes(text: str) -> tuple[str, str, dict[str, ipaddress.IPv4Network]]:
    """(outward interface, its gateway, the subnet of every interface) from /proc/net/route."""
    outward = gateway = ""
    subnets: dict[str, ipaddress.IPv4Network] = {}
    for line in text.splitlines()[1:]:
        iface, dest, gw, *_, mask = line.split()[:8]
        dest_a, gw_a, mask_a = (socket.inet_ntoa(struct.pack("<L", int(x, 16))) for x in (dest, gw, mask))
        if mask_a == "0.0.0.0":
            outward, gateway = iface, gw_a
        elif gw_a == "0.0.0.0":
            subnets[iface] = ipaddress.IPv4Network(f"{dest_a}/{mask_a}")
    if not outward or outward not in subnets or len(subnets) < 2:
        raise ValueError("the relay needs one outward network, and an internal one for each box")
    return outward, gateway, subnets


def check_targets(config: Config | None, routes: str | None = None) -> dict[str, tuple[str, int]]:
    """What the checks connect to: the server on every bridge, on the canary port."""
    if config is None:
        return {}
    text = Path("/proc/net/route").read_text(encoding="ascii") if routes is None else routes
    targets = {"outward_gateway": (parse_routes(text)[1], config.canary)}
    for n, network in enumerate(sorted(inner_networks(text).values()), 1):
        targets[f"inner_gateway_{n}"] = (str(network[1]), config.canary)
    return targets


def check(ip: str, port: int) -> str:
    try:
        dial_ipv4(ip, port, CHECK_TIMEOUT_S).close()
    except TimeoutError:
        return "timeout"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return "unreachable"
    return "connected"


def inner_networks(routes: str) -> dict[str, ipaddress.IPv4Network]:
    """The internal networks by their device."""
    outward, _, subnets = parse_routes(routes)
    return {device: network for device, network in subnets.items() if device != outward}


def address_of(device: str) -> str:
    import fcntl

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        got = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", device.encode()))  # SIOCGIFADDR
    return socket.inet_ntoa(got[20:24])


def listener(device: str, address: str, port: int) -> socket.socket:
    """A socket that takes connections on this device's address, and only what came in over the device."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, device.encode() + b"\0")
        s.bind((address, port))
        s.listen(64)
    except OSError:
        s.close()
        raise
    return s


def listeners(port: int) -> list[tuple[socket.socket, ipaddress.IPv4Network]]:
    """One for each internal network."""
    out = []
    for device, network in inner_networks(Path("/proc/net/route").read_text(encoding="ascii")).items():
        address = address_of(device)
        if ipaddress.IPv4Address(address) not in network:
            raise ValueError("an address outside its network")
        out.append((listener(device, address, port), network))
    return out


def main() -> None:
    env = os.environ
    try:
        config = Config.parse(
            env.get("RELAY_HOST", ""),
            env.pop("RELAY_KEY", ""),
            env.get("RELAY_CANARY", ""),
            env.get("RELAY_API_HOST", ""),
            env.get("RELAY_NO_MERGE", ""),
        )
    except ValueError:
        config = None
    host = env.get("RELAY_HOST", "")
    relay = Relay(
        host if is_host(host) else None,
        config,
        Path(env.get("RELAY_LIST", "/conf/relay.json")),
        Path(env.get("RELAY_STATUS", "/status/relay.json")),
        RequestLog(Path(env.get("RELAY_LOG", "/status/relay.log"))),
        Path(env.get("RELAY_BOXES", "/boxes")),
    )
    relay.write_status()  # says "not opened" before anything else, also over the file of an earlier run
    while True:
        try:
            sockets = listeners(PORT)
            break
        except (OSError, ValueError):
            time.sleep(1)
    relay.serve(sockets)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    main()
