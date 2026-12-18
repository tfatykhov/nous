"""The gate: the web proxy of the work sandbox. One file, standard library only.

It takes CONNECT and absolute-URI ``http://`` requests on the internal networks, looks the name up itself (IPv4 only),
checks every answer, and connects to the address it checked. It starts closed and opens when its first checks pass.

Each box has an internal network of its own. The gate has a listener for each, bound to its device, and knows the box
by the network and the address a connection came from, and the box's goal from the ``place.json`` of that box's server
(``box/server.py``). Where that is not certain the connection is refused. A connection ends when its box holds another
goal than when it began.

Host values (environment; none has a default, and while one of the first three is empty or malformed everything is
refused):
  GATE_HOME    the home subnet, for example 192.0.2.0/24
  GATE_SERVER  the server's own IPv4 addresses, separated by commas; at least one lies in GATE_HOME
  GATE_CANARY  the port of a process of the server itself, used by the checks
and one that may be empty:
  GATE_NEVER   addresses that are always refused, separated by commas; with an entry that is not an address the home
               subnet is closed and the other entries hold

Settings file (GATE_CONF, read again for every connection and every second):
  {"v": 2, "on": true, "home_open": true, "goals": {"g12": {"home_open": true}},
   "blocked": ["192.0.2.9", "192.0.2.10:8080"], "out_mb_hour": 2000, "written": "2026-01-01T00:00:00+00:00"}
  Version 3 includes "net" ("open", "allowlist" or "off") and "allow" (DNS names, optionally starting with "*.")
  on each goal. Version 2 is open. The client host must pass the name check before lookup.
  "goals": those whose commands have a network; the home subnet is open to one while both "home_open" say so.
  Missing, broken or older than ten minutes: the home subnet is closed, and "on", "goals", "blocked" and "out_mb_hour"
  keep their last good values. Never read since the start: everything is refused. "on": false: everything is refused.

Status file (GATE_STATUS, replaced whole, at the start and at least once a minute):
  {"v": 1, "written", "started", "checked": time or null, "ok": bool, "opened": bool, "home": word,
   "home_since": time, "why": code or null, "settings": "ok|old|missing|broken", "checks": {name: result},
   "never": n, "connections": n, "out_bytes_hour": n}
  "ok" is the result of the last round of checks and "checked" its end; a reader treats a "checked" older than ten
  minutes as failed. "home" is open, closed_by_owner, closed_by_check, closed_by_settings (the file is missing,
  broken or old), closed_by_host (GATE_NEVER has an entry that is not an address) or closed (the whole gate is),
  "why" the code that a home address would be refused with now, and "home_since" the time from which that has been
  so. "never" is the number of addresses in GATE_NEVER.

Log (GATE_LOG, one JSON line per connection, two files of at most 8 MB):
  {"t", "box", "goal", "label", "host", "name", "ip", "port", "out", "in", "s", "verdict"}
  "box" and "goal" are those of the connection's place, 0 and "" when it had none. "label" is the proxy user name the
  client sent.

Every refusal carries its code in the ``X-Gate`` header: not_configured, starting, settings, off, out_limit, busy,
bad_request, no_place, no_goal, no_name, special, server, never, never_list, blocked, home_edge,
home_closed, checks, private, connect, not_allowed, offline. ``no_goal`` comes after ``server``: an empty box
can still ask whether the server is refused.
"""

import asyncio
import base64
import concurrent.futures
import functools
import ipaddress
import json
import os
import re
import signal
import socket
import stat
import struct
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

PORT = 3128
STALE_S = 600  # a settings file or a round of checks older than this counts as failed
CLOCK_SKEW_S = 60
# Longer than the kernel needs to report that nobody on the link has the address (about 3 s), so that only a dropped
# packet ends in a timeout.
CHECK_TIMEOUT_S = 5
SETTINGS_MAX_BYTES = 54 * 1024 * 1024  # up to 1000 goals with 200 DNS names each
BLOCKED_MAX = 1000
LOG_FILE_BYTES = 8 * 1024 * 1024
PLACE_MAX_BYTES = 4096
GOALS_MAX = 1000
SO_BINDTODEVICE = 25
_GOAL = re.compile(r"g[1-9][0-9]{0,3}")
_INTERFACE = re.compile(r"[0-9.]{7,15}/[0-9]{1,2}")
_HOST = re.compile(r"[A-Za-z0-9.:_-]{1,253}")
_LABEL = re.compile(r"[A-Za-z0-9_-]{1,32}")
_METHOD = re.compile(r"[A-Z]{1,20}")
_DIGITS = re.compile(r"[0-9]{1,5}")

# Bridge subnets docker hands out by itself. A home subnet that holds one of them is refused; the guard script has the
# same list.
DOCKER_RANGES = [
    ipaddress.IPv4Network(n)
    for n in (
        *(f"172.{i}.0.0/16" for i in range(17, 32)),
        *(f"192.168.{i}.0/20" for i in range(0, 256, 16)),
    )
]
# Link-local, and the first subnets of docker's pool for overlay networks: a home subnet may not overlap them.
NOT_HOME = [ipaddress.IPv4Network("169.254.0.0/16"), ipaddress.IPv4Network("10.0.0.0/16")]
HOME_MIN_PREFIX = 16
# The status file's word for the code that a home address alone is refused with.
HOME_WORDS = {
    None: "open",
    "home_closed": "closed_by_owner",
    "checks": "closed_by_check",
    "settings": "closed_by_settings",
    "never_list": "closed_by_host",
}


class Refused(Exception):
    """A request the gate does not carry; ``code`` goes to the client and into the log."""

    def __init__(self, code: str, status: int = 403) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Limits:
    connections: int = 64
    of_one_box: int = 32
    head_s: float = 15
    connect_s: float = 10
    idle_s: float = 600
    total_s: float = 3600


@dataclass(frozen=True)
class Periods:
    check_s: float = 180
    retry_s: float = 10  # after a round that failed
    sweep_s: float = 1
    status_s: float = 60


@dataclass(frozen=True)
class Host:
    """The host values. ``parse`` raises ValueError for anything empty or malformed."""

    home: ipaddress.IPv4Network
    server: tuple[ipaddress.IPv4Address, ...]
    canary: int
    never: frozenset[ipaddress.IPv4Address] = frozenset()
    never_ok: bool = True  # every entry of the list is an address

    @classmethod
    def parse(cls, home: str, server: str, canary: str, never: str = "") -> "Host":
        net = ipaddress.IPv4Network(home)
        if (
            net.prefixlen < HOME_MIN_PREFIX
            or any(r.overlaps(net) for r in NOT_HOME)
            or any(r.subnet_of(net) for r in DOCKER_RANGES)
        ):
            raise ValueError("home subnet refused")
        if net.prefixlen > 30:
            raise ValueError("home subnet is not a subnet")
        addresses = tuple(ipaddress.IPv4Address(a.strip()) for a in server.split(","))
        if not any(a in net for a in addresses) or len(addresses) > 16:
            raise ValueError("server addresses")
        listed, never_ok = set(), True
        for entry in never.replace(",", " ").split():
            try:
                listed.add(ipaddress.IPv4Address(entry))
            except ValueError:
                never_ok = False
        return cls(net, addresses, parse_port(canary), frozenset(listed), never_ok)


def parse_port(text: str) -> int:
    if not _DIGITS.fullmatch(text) or not 1 <= int(text) <= 65535:
        raise ValueError("port")
    return int(text)


_DNS_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def dns_name(name: str) -> bool:
    if len(name) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in name.split(".")):
        return False
    # Reject numeric address forms, including shortened, octal and hexadecimal spellings.
    return not all(re.fullmatch(r"(?:[0-9]+|0[xX][a-fA-F0-9]+)", label) for label in name.split("."))


@dataclass(frozen=True)
class Settings:
    on: bool
    home_open: bool
    goals: dict[str, bool]  # those that have a network, and whether the home subnet is open to them
    blocked: frozenset[tuple[ipaddress.IPv4Address, int | None]]
    out_bytes_hour: int
    written: float
    policies: dict[str, tuple[str, tuple[str, ...]]]

    @classmethod
    def parse(cls, raw: bytes, now: float) -> "Settings":
        """Raises ValueError for anything but the exact format."""
        data = json.loads(raw, object_pairs_hook=unique_keys)
        if type(data) is not dict or data.get("v") not in (2, 3) or type(data["v"]) is not int:
            raise ValueError("version")
        on, home_open, rows, out_mb = (data.get(k) for k in ("on", "home_open", "blocked", "out_mb_hour"))
        if type(on) is not bool or type(home_open) is not bool:
            raise ValueError("switch")
        goals = data.get("goals")
        if type(goals) is not dict or len(goals) > GOALS_MAX or not all(_GOAL.fullmatch(g) for g in goals):
            raise ValueError("goals")
        if set(data) != {"v", "on", "home_open", "goals", "blocked", "out_mb_hour", "written"}:
            raise ValueError("settings")
        keys = {"home_open"} if data["v"] == 2 else {"home_open", "net", "allow"}
        policies = {}
        for goal, row in goals.items():
            if type(row) is not dict or set(row) != keys or type(row["home_open"]) is not bool:
                raise ValueError("goals")
            mode, names = row.get("net", "open"), row.get("allow", [])
            if mode not in ("open", "allowlist", "off") or type(names) is not list or len(names) > 200:
                raise ValueError("policy")
            if any(type(n) is not str or not dns_name(n.removeprefix("*.").removesuffix(".")) for n in names):
                raise ValueError("allow")
            policies[goal] = (mode, tuple(n.lower().removesuffix(".") for n in names))
        home = {goal: row["home_open"] for goal, row in goals.items()}
        if type(out_mb) is not int or not 0 <= out_mb <= 10_000_000:
            raise ValueError("out_mb_hour")
        if type(rows) is not list or len(rows) > BLOCKED_MAX or any(type(r) is not str for r in rows):
            raise ValueError("blocked")
        blocked = set()
        for row in rows:
            address, colon, port = row.partition(":")
            blocked.add((ipaddress.IPv4Address(address), parse_port(port) if colon else None))
        written = datetime.fromisoformat(data["written"])
        if written.tzinfo is None or written.timestamp() > now + CLOCK_SKEW_S:
            raise ValueError("written")
        return cls(on, home_open, home, frozenset(blocked), out_mb * 1_000_000, written.timestamp(), policies)


def unique_keys(pairs: list) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("a key twice")
    return data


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


class OutMeter:
    """Bytes sent out by all connections within the last hour, counted in whole minutes."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.minutes: deque[list[int]] = deque()

    def total(self) -> int:
        now = int(self.clock() // 60)
        while self.minutes and self.minutes[0][0] <= now - 60:
            self.minutes.popleft()
        return sum(n for _, n in self.minutes)

    def add(self, n: int) -> None:
        now = int(self.clock() // 60)
        if not self.minutes or self.minutes[-1][0] != now:
            self.minutes.append([now, 0])
        self.minutes[-1][1] += n


class ConnectionLog:
    """Bounded JSON lines: every text field is charset-checked and cut before it is written."""

    def __init__(self, path: Path, max_bytes: int = LOG_FILE_BYTES) -> None:
        self.path = path
        self.max_bytes = max_bytes

    def write(
        self,
        *,
        place: Place | None,
        label: str,
        host: str,
        ip: str,
        port: int,
        out: int,
        in_: int,
        s: float,
        verdict: str,
    ) -> None:
        row = {
            "t": stamp(time.time()),
            "box": place.box if place else 0,
            "goal": place.goal or "" if place else "",
            "label": label if _LABEL.fullmatch(label) else "invalid" if label else "",
            "host": host if _HOST.fullmatch(host) else "invalid" if host else "",
            "ip": ip,
            "port": port,
            "out": out,
            "in": in_,
            "s": round(s, 1),
            "verdict": verdict,
        }
        row["name"] = row["host"]
        line = json.dumps(row).encode("ascii") + b"\n"
        try:
            if self.path.exists() and self.path.stat().st_size + len(line) > self.max_bytes:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            with open(self.path, "ab") as f:
                f.write(line)
        except OSError as e:
            print("log:", type(e).__name__, file=sys.stderr, flush=True)


def stamp(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


@dataclass(eq=False)
class Connection:
    started: float
    last: float
    task: asyncio.Task
    place: Place | None = None
    label: str = ""
    host: str = ""
    ip: str = ""
    port: int = 0
    out: int = 0
    in_: int = 0
    mode: str | None = None
    verdict: str = ""  # set by whoever ends the connection first
    writers: list[asyncio.StreamWriter] = field(default_factory=list)

    def end(self, verdict: str) -> None:
        self.verdict = self.verdict or verdict
        for w in self.writers:
            w.transport.abort()
        self.task.cancel()


async def resolve_ipv4(host: str, port: int) -> list[str]:
    info = await asyncio.get_running_loop().getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in info))


async def dial_ipv4(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(ip, port, family=socket.AF_INET)


def ordinary_public(a: ipaddress.IPv4Address) -> bool:
    return a.is_global


class Gate:
    """One gate. ``is_public``, ``resolve``, ``dial``, ``targets`` and the clocks are parameters for the tests."""

    def __init__(
        self,
        host: Host | None,
        conf: Path,
        status: Path,
        log: ConnectionLog,
        *,
        limits: Limits = Limits(),
        periods: Periods = Periods(),
        is_public=ordinary_public,
        resolve=resolve_ipv4,
        dial=dial_ipv4,
        places: Path = Path("/boxes"),
        targets=None,
        check_timeout: float = CHECK_TIMEOUT_S,
        wall=time.time,
        clock=time.monotonic,
    ) -> None:
        self.host = host
        self.conf = conf
        self.status_path = status
        self.log = log
        self.limits = limits
        self.periods = periods
        self.places = places
        self.is_public = is_public
        self.resolve = resolve
        self.dial = dial
        self.targets = targets or (lambda: check_targets(host))
        self.check_timeout = check_timeout
        self.wall = wall
        self.clock = clock
        self.meter = OutMeter(clock)
        self.connections: set[Connection] = set()
        self.turned_away = 0  # connections over the limit that are being answered
        self.settings: Settings | None = None  # the last good one
        self.settings_state = "missing"
        self.opened = False  # the first round of checks has passed
        self.ok = False  # the last round of checks passed
        self.checked: float | None = None  # clock at its end
        self.checked_at: float | None = None  # the same, wall time
        self.results: dict[str, str] = {}
        self.started_at = wall()
        self.home = "closed"
        self.why: str | None = "starting"
        self.home_since = self.started_at

    # -- settings --

    def load_settings(self) -> None:
        now = self.wall()
        try:
            with open(self.conf, "rb") as f:
                raw = f.read(SETTINGS_MAX_BYTES + 1)
                if len(raw) > SETTINGS_MAX_BYTES:
                    raise ValueError("settings size")
            self.settings = Settings.parse(raw, now)
            self.settings_state = "old" if now - self.settings.written > STALE_S else "ok"
        except OSError:
            self.settings_state = "missing"
        except (ValueError, TypeError, KeyError, RecursionError):
            self.settings_state = "broken"

    # -- decisions --

    def closed(self) -> str | None:
        """The code every request is refused with now, whatever its address; None when the gate carries traffic."""
        self.load_settings()
        if self.host is None:
            return "not_configured"
        if not self.opened:
            return "starting"
        if self.settings is None:
            return "settings"
        return None if self.settings.on else "off"

    def home_closed(self) -> str | None:
        if not self.ok or self.checked is None or self.clock() - self.checked > STALE_S:
            return "checks"
        if not self.host.never_ok:
            return "never_list"
        if self.settings_state != "ok":
            return "settings"
        return None if self.settings.home_open else "home_closed"

    def note_home(self) -> bool:
        """Keep the word and the code for a home address and the time of their last change; True when they changed."""
        closed = self.closed()
        why = closed or self.home_closed()
        home = "closed" if closed else HOME_WORDS[why]
        if (home, why) == (self.home, self.why):
            return False
        self.home, self.why, self.home_since = home, why, self.wall()
        return True

    def has_goal(self, c: Connection) -> bool:
        """Whether the connection's box holds a goal that has a network."""
        return c.place is not None and c.place.goal in self.settings.goals

    def name_refusal(self, c: Connection) -> str | None:
        if not self.has_goal(c):
            return None  # preserve the existing no_goal and server checks
        mode, names = self.settings.policies[c.place.goal]
        if mode == "off":
            return "offline"
        if mode == "allowlist":
            host = c.host.lower().removesuffix(".")
            if not dns_name(host) or not any(
                host.endswith(n[1:]) if n.startswith("*.") else host == n for n in names
            ):
                return "not_allowed"
        if c.mode is not None and c.mode != mode:
            return "not_allowed"
        c.mode = mode
        return None

    def verdict(self, c: Connection, ip: str, port: int) -> str | None:
        """None when the gate may connect there now, else the code of the refusal. Call after ``closed``."""
        if why := self.name_refusal(c):
            return why
        a = ipaddress.IPv4Address(ip)
        if a.is_link_local or a.is_loopback or a.is_multicast or a.is_unspecified or a.is_reserved:
            return "special"
        if a in self.host.server:
            return "server"
        if not self.has_goal(c):
            return "no_goal"
        if a in self.host.never:
            return "never"
        if (a, None) in self.settings.blocked or (a, port) in self.settings.blocked:
            return "blocked"
        if a in self.host.home:
            if a in (self.host.home.network_address, self.host.home.broadcast_address):
                return "home_edge"
            return self.home_closed() or (None if self.settings.goals[c.place.goal] else "home_closed")
        return None if self.is_public(a) else "private"

    def out_full(self, n: int = 1) -> bool:
        return self.meter.total() + n > self.settings.out_bytes_hour

    def sweep(self) -> None:
        """End every connection that is over a time limit or that would be refused now."""
        if self.note_home():
            self.write_status()
        now = self.clock()
        closed = self.closed()
        places = {place.box: place for place in read_places(self.places)}
        for c in list(self.connections):
            if now - c.started > self.limits.total_s:
                c.end("ended:total")
            elif now - c.last > self.limits.idle_s:
                c.end("ended:idle")
            elif c.place and places.get(c.place.box) != c.place:
                c.end("ended:goal")
            elif c.ip and (why := closed or self.verdict(c, c.ip, c.port)):
                c.end("ended:" + why)

    # -- one connection --

    def place_of(self, network: ipaddress.IPv4Network, w: asyncio.StreamWriter) -> Place | None:
        try:
            return place_of(self.places, network, w.get_extra_info("peername")[0])
        except (Refused, TypeError, ValueError):
            return None

    async def handle(self, network: ipaddress.IPv4Network, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        now = self.clock()
        c = Connection(now, now, asyncio.current_task(), writers=[w])
        c.place = self.place_of(network, w)
        same = sum(1 for other in self.connections if c.place and other.place and other.place.box == c.place.box)
        if len(self.connections) >= self.limits.connections or same >= self.limits.of_one_box:
            self.turned_away += 1
            try:
                await self.refuse(c, r, w, Refused("busy", 503), drain=self.turned_away <= self.limits.connections)
            finally:
                self.turned_away -= 1
                self.record(c)
            return
        self.connections.add(c)
        try:
            await self.carry(c, r, w)
            c.verdict = c.verdict or "ok"
        except Refused as e:
            await self.refuse(c, r, w, e)
        except asyncio.CancelledError:
            c.verdict = c.verdict or "ended:stop"
        except Exception:
            c.verdict = c.verdict or "ended:error"
        finally:
            self.connections.discard(c)
            for x in c.writers:
                x.close()
            self.record(c)

    def record(self, c: Connection) -> None:
        self.log.write(
            place=c.place,
            label=c.label,
            host=c.host,
            ip=c.ip,
            port=c.port,
            out=c.out,
            in_=c.in_,
            s=self.clock() - c.started,
            verdict=c.verdict,
        )

    async def refuse(self, c: Connection, r, w, e: Refused, *, drain: bool = True) -> None:
        c.verdict = e.code
        answer = (
            f"HTTP/1.1 {e.status} gate: {e.code}\r\nX-Gate: {e.code}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )
        try:
            w.write(answer.encode("ascii"))
            w.write_eof()
            if drain:  # unread bytes would turn the close into a reset that can overtake the answer
                async with asyncio.timeout(1):
                    while await r.read(65536):
                        pass
        except (OSError, RuntimeError, TimeoutError):
            pass
        finally:
            w.close()

    async def carry(self, c: Connection, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(self.limits.head_s):
                head = await r.readuntil(b"\r\n\r\n")
        except (TimeoutError, asyncio.LimitOverrunError, asyncio.IncompleteReadError) as e:
            raise Refused("bad_request", 400) from e
        method, forward = self.parse_head(c, head)
        if c.place is None:
            raise Refused("no_place")
        if why := self.closed():  # before the lookup, so that a closed gate asks no name server either
            raise Refused(why)
        if self.out_full():
            raise Refused("out_limit")
        try:
            async with asyncio.timeout(self.limits.connect_s):
                ur, uw = await self.connect(c)
        except (OSError, TimeoutError) as e:
            raise Refused("connect", 502) from e
        c.writers.append(uw)
        if why := self.closed() or self.verdict(c, c.ip, c.port):
            raise Refused(why)
        c.last = self.clock()
        if method == "CONNECT":
            w.write(b"HTTP/1.1 200 ok\r\n\r\n")
        else:
            if self.out_full(len(forward)):
                raise Refused("out_limit")
            self.count_out(c, len(forward))
            uw.write(forward)
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.pump(c, r, uw, out=True))
            tg.create_task(self.pump(c, ur, w, out=False))

    async def connect(self, c: Connection) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if why := self.name_refusal(c):
            raise Refused(why)
        if not self.has_goal(c) and not is_address(c.host):  # for such a box no name server is asked
            raise Refused("no_goal")
        try:
            ips = await self.resolve(c.host, c.port)
        except (OSError, UnicodeError) as e:
            raise Refused("no_name", 502) from e
        if not ips:
            raise Refused("no_name", 502)
        if why := self.closed():
            raise Refused(why)
        for ip in ips:
            if why := self.verdict(c, ip, c.port):
                c.ip = ip
                raise Refused(why)
        c.ip = ips[0]
        return await self.dial(c.ip, c.port)

    def count_out(self, c: Connection, n: int) -> None:
        self.meter.add(n)
        c.out += n

    async def pump(self, c: Connection, r: asyncio.StreamReader, w: asyncio.StreamWriter, *, out: bool) -> None:
        try:
            while data := await r.read(65536):
                c.last = self.clock()
                if out:
                    if self.out_full(len(data)):
                        c.end("ended:out_limit")
                        return
                    self.count_out(c, len(data))
                else:
                    c.in_ += len(data)
                w.write(data)
                await w.drain()
            w.write_eof()
        except (OSError, RuntimeError):
            for x in c.writers:
                x.transport.abort()

    def parse_head(self, c: Connection, head: bytes) -> tuple[str, bytes]:
        """Fill in label, host and port; return the method and the head to send on for a plain http request."""
        lines = head[:-4].decode("latin1").split("\r\n")
        if any(re.search(r"[\x00-\x08\x0a-\x1f\x7f]", line) for line in lines):
            raise Refused("bad_request", 400)
        if any(line[:1] in (" ", "\t") or ":" not in line for line in lines[1:]):
            raise Refused("bad_request", 400)
        headers = [(line.partition(":")[0].strip().lower(), line) for line in lines[1:]]
        c.label = next((label_of(line) for name, line in headers if name == "proxy-authorization"), "")
        parts = lines[0].split(" ")
        if len(parts) != 3 or not _METHOD.fullmatch(parts[0]) or parts[2] not in ("HTTP/1.0", "HTTP/1.1"):
            raise Refused("bad_request", 400)
        method, target, _ = parts
        if method == "CONNECT":
            netloc, default, path = target, 443, ""
        elif target[:7].lower() == "http://":
            netloc, path = re.fullmatch(r"([^/?]*)(.*)", target[7:]).groups()
            netloc, default, path = netloc.rpartition("@")[2], 80, path if path[:1] == "/" else "/" + path
        else:
            raise Refused("bad_request", 400)
        c.host, c.port = split_netloc(netloc, default)
        keep = [
            line
            for name, line in headers
            if not name.startswith("proxy-") and name not in ("connection", "keep-alive", "host")
        ]
        first = f"{method} {path} HTTP/1.1"
        forward = "\r\n".join([first, f"Host: {netloc}", *keep, "Connection: close", "", ""]).encode("latin1")
        return method, forward

    # -- checks --

    async def run_checks(self) -> None:
        """One round: every target must end in a timeout; anything else, or no target, is a failure."""
        try:
            targets = self.targets()
        except (OSError, ValueError):
            targets = {}
        results = await asyncio.gather(*(self.check(ip, port) for ip, port in targets.values()))
        self.results = dict(zip(targets, results, strict=True))
        self.ok = bool(results) and all(x == "timeout" for x in results)
        self.opened = self.opened or self.ok
        self.checked, self.checked_at = self.clock(), self.wall()
        self.write_status()

    async def check(self, ip: str, port: int) -> str:
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            async with asyncio.timeout(self.check_timeout):
                _, w = await self.dial(ip, port)
        except TimeoutError:
            # A timeout that came late says that this program stood still, not that the packet was dropped.
            return "stalled" if loop.time() - began > self.check_timeout + 1 else "timeout"
        except ConnectionRefusedError:
            return "refused"
        except OSError:
            return "unreachable"
        w.close()
        return "connected"

    def write_status(self) -> None:
        self.note_home()
        data = {
            "v": 1,
            "written": stamp(self.wall()),
            "started": stamp(self.started_at),
            "checked": stamp(self.checked_at) if self.checked_at else None,
            "ok": self.ok,
            "opened": self.opened,
            "home": self.home,
            "home_since": stamp(self.home_since),
            "why": self.why,
            "settings": self.settings_state,
            "checks": self.results,
            "never": len(self.host.never) if self.host else 0,
            "connections": len(self.connections),
            "out_bytes_hour": self.meter.total(),
        }
        tmp = self.status_path.with_name(self.status_path.name + ".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="ascii")
            os.replace(tmp, self.status_path)
        except OSError as e:
            print("status:", type(e).__name__, file=sys.stderr, flush=True)

    # -- running --

    async def checks_forever(self) -> None:
        while True:
            await self.run_checks()
            await asyncio.sleep(self.periods.check_s if self.ok else self.periods.retry_s)

    async def sweep_forever(self) -> None:
        while True:
            await asyncio.sleep(self.periods.sweep_s)
            self.sweep()

    async def status_forever(self) -> None:
        while True:
            await asyncio.sleep(self.periods.status_s)
            self.write_status()

    async def serve(self, sockets: list[tuple[socket.socket, ipaddress.IPv4Network]]) -> None:
        """Runs until something fails; the program then ends and comes back closed."""
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.checks_forever())
            tg.create_task(self.sweep_forever())
            tg.create_task(self.status_forever())
            for s, network in sockets:
                tg.create_task(self.listen(s, network))

    async def listen(self, s: socket.socket, network: ipaddress.IPv4Network) -> None:
        server = await asyncio.start_server(functools.partial(self.handle, network), sock=s, limit=32768)
        try:
            await asyncio.Event().wait()
        finally:
            server.close()
            for c in list(self.connections):
                c.end("ended:stop")


def is_address(host: str) -> bool:
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


def split_netloc(netloc: str, default: int) -> tuple[str, int]:
    if netloc.startswith("["):
        host, bracket, port = netloc[1:].partition("]")
        if not bracket or (port and not port.startswith(":")):
            raise Refused("bad_request", 400)
        colon, port = port[:1], port[1:]
    elif netloc.count(":") > 1:
        raise Refused("bad_request", 400)
    else:
        host, colon, port = netloc.partition(":")
    if not _HOST.fullmatch(host):
        raise Refused("bad_request", 400)
    try:
        return host, parse_port(port) if colon else default
    except ValueError as e:
        raise Refused("bad_request", 400) from e


def label_of(line: str) -> str:
    scheme, _, value = line.partition(":")[2].strip().partition(" ")
    if scheme.lower() != "basic":
        return ""
    try:
        return base64.b64decode(value, validate=True).decode("ascii").partition(":")[0]
    except ValueError:
        return "invalid"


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
        raise ValueError("the gate needs one outward network, and an internal one for each box")
    return outward, gateway, subnets


def check_targets(host: Host | None, routes: str | None = None) -> dict[str, tuple[str, int]]:
    """What the checks connect to: the server on every bridge and at its own addresses, always on the canary port."""
    if host is None:
        return {}
    text = Path("/proc/net/route").read_text(encoding="ascii") if routes is None else routes
    targets = {"outward_gateway": (parse_routes(text)[1], host.canary)}
    for n, network in enumerate(sorted(inner_networks(text).values()), 1):
        targets[f"inner_gateway_{n}"] = (str(network[1]), host.canary)
    for n, a in enumerate(host.server, 1):
        targets[f"server_{n}"] = (str(a), host.canary)
    return targets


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


async def main() -> None:
    env = os.environ
    try:
        host = Host.parse(*(env.get(k, "") for k in ("GATE_HOME", "GATE_SERVER", "GATE_CANARY", "GATE_NEVER")))
    except ValueError:
        host = None
    gate = Gate(
        host,
        Path(env.get("GATE_CONF", "/conf/gate.json")),
        Path(env.get("GATE_STATUS", "/status/gate.json")),
        ConnectionLog(Path(env.get("GATE_LOG", "/status/gate.log"))),
        places=Path(env.get("GATE_BOXES", "/boxes")),
    )
    asyncio.get_running_loop().set_default_executor(concurrent.futures.ThreadPoolExecutor(32))
    gate.write_status()  # says "not opened" before anything else, also over the file of an earlier run
    while True:
        try:
            sockets = listeners(PORT)
            break
        except (OSError, ValueError):
            await asyncio.sleep(1)
    await gate.serve(sockets)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    asyncio.run(main())
