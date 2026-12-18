"""The gate (box/gate.py): what it connects to, what it refuses, its limits, its checks, its log and its status file.

Names, addresses and connections are stand-ins: the resolver and the dialler are parameters of the gate, every address
is from a documentation range, and the bytes travel over loopback.
"""

import asyncio
import base64
import contextlib
import functools
import importlib.util
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE_PY = ROOT / "box" / "gate.py"


def _load():
    spec = importlib.util.spec_from_file_location("nous_box_gate", GATE_PY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gate = _load()
linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="runs the gate as a Linux process")

HOME = "192.0.2.0/24"
SERVER = "192.0.2.2"
DEVICE = "192.0.2.3"
PUBLIC = "203.0.113.7"
OTHER_PRIVATE = "198.51.100.5"  # stands for a private network that is not the home subnet
PUBLIC_NET = ipaddress.IPv4Network("203.0.113.0/24")
# Two boxes on two networks of the loopback: what the gate's listener of each has as its network, the gate's address
# there, and the box's.
NETS = {1: ("127.0.0.0/24", "127.0.0.1", "127.0.0.1"), 2: ("127.0.2.0/24", "127.0.2.1", "127.0.2.2")}
WAIT_S = 20  # how long a test waits for something that happens at once


class Clock:
    """Wall time and a steady clock that the test moves."""

    def __init__(self):
        self.wall = time.time()
        self.steady = 1_000_000.0

    def forward(self, seconds):
        self.wall += seconds
        self.steady += seconds


class World:
    """A gate with a stand-in network around it."""

    def __init__(self, tmp_path, **limits):
        self.clock = Clock()
        self.names = {"device.example": [DEVICE], "public.example": [PUBLIC], "server.example": [SERVER]}
        self.looked_up = []
        self.dialled = []
        self.silent = {("198.51.100.1", 22), ("198.51.100.129", 22), (SERVER, 22)}
        self.failing = {}
        self.upstream_port = None
        self.received = b""
        self.kept = []  # a writer that nobody holds closes its socket
        self.reply = b""
        self.conf = tmp_path / "conf.json"
        self.status_path = tmp_path / "status.json"
        self.log_path = tmp_path / "gate.log"
        self.boxes = tmp_path / "boxes"
        self.holds(1, "g12")
        self.holds(2, "g13")
        self.gate = gate.Gate(
            gate.Host.parse(HOME, SERVER, "22"),
            self.conf,
            self.status_path,
            gate.ConnectionLog(self.log_path),
            limits=gate.Limits(**limits),
            is_public=lambda a: a in PUBLIC_NET,
            resolve=self.resolve,
            dial=self.dial,
            places=self.boxes,
            targets=lambda: {
                "outward_gateway": ("198.51.100.1", 22),
                "inner_gateway": ("198.51.100.129", 22),
                "server_1": (SERVER, 22),
            },
            check_timeout=0.1,
            wall=lambda: self.clock.wall,
            clock=lambda: self.clock.steady,
        )
        self.settings()

    def settings(self, age=0, **changes):
        data = {"v": 2, "on": True, "home_open": True, "blocked": [], "out_mb_hour": 100}
        data["goals"] = {goal: {"home_open": True} for goal in ("g12", "g13")}
        data["written"] = datetime.fromtimestamp(self.clock.wall - age, UTC).isoformat()
        data.update(changes)
        self.conf.write_text(json.dumps(data), encoding="utf-8")

    def holds(self, box, goal, /, **changes):
        """What the box's server says: it holds ``goal``."""
        (self.boxes / str(box)).mkdir(parents=True, exist_ok=True)
        length = NETS[box][0].partition("/")[2]
        told = {"v": 1, "box": box, "time": 1790000000, "address": f"{NETS[box][2]}/{length}", "goal": goal}
        (self.boxes / str(box) / "place.json").write_text(json.dumps({**told, "running": 0, **changes}))

    async def resolve(self, host, port):
        self.looked_up.append(host)
        answer = self.names.get(host)
        if callable(answer):
            answer = answer()
        if answer is None:
            with contextlib.suppress(ValueError):
                answer = [str(ipaddress.IPv4Address(host))]
        if answer is None:
            raise OSError("no such name")
        return answer

    async def dial(self, ip, port):
        self.dialled.append((ip, port))
        if (ip, port) in self.silent:
            await asyncio.sleep(3600)
        if (ip, port) in self.failing:
            raise self.failing[(ip, port)]
        return await asyncio.open_connection("127.0.0.1", self.upstream_port)

    async def upstream(self, r, w):
        with contextlib.suppress(OSError):
            while data := await r.read(65536):
                self.received += data
                w.write(self.reply or data)
                await w.drain()
            w.close()

    async def ask(self, text, box=1):
        """Send a request head; return (status, X-Gate code, reader, writer)."""
        _, there, here = NETS[box]
        r, w = await asyncio.open_connection(there, self.port, local_addr=(here, 0))
        self.kept.append(w)
        w.write(text if isinstance(text, bytes) else text.encode("latin1"))
        head = (await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), WAIT_S)).decode("latin1")
        code = re.search(r"X-Gate: (\S+)", head)
        return int(head.split(" ")[1]), code and code[1], r, w

    async def connect(self, target, label=None, box=1):
        auth = ""
        if label is not None:
            auth = "Proxy-Authorization: Basic " + base64.b64encode(f"{label}:x".encode()).decode() + "\r\n"
        return await self.ask(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n", box)

    async def code(self, target, box=1):
        """The refusal code for a CONNECT, or "open"."""
        status, code, _, w = await self.connect(target, box=box)
        w.close()
        return "open" if status == 200 else code

    def log(self):
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text(encoding="ascii").splitlines()]

    async def logged(self, n):
        for _ in range(200):
            if len(self.log()) >= n:
                return self.log()
            await asyncio.sleep(0.02)
        raise AssertionError(f"{len(self.log())} log lines, expected {n}")

    def status(self):
        return json.loads(self.status_path.read_text(encoding="ascii"))


@contextlib.asynccontextmanager
async def world(tmp_path, *, checked=True, **limits):
    w = World(tmp_path, **limits)
    up = await asyncio.start_server(w.upstream, "127.0.0.1", 0)
    w.upstream_port = up.sockets[0].getsockname()[1]
    fronts = []
    for network, address, _ in NETS.values():
        handle = functools.partial(w.gate.handle, ipaddress.IPv4Network(network))
        port = fronts[0].sockets[0].getsockname()[1] if fronts else 0
        fronts.append(await asyncio.start_server(handle, address, port, limit=32768))
    w.port = fronts[0].sockets[0].getsockname()[1]
    if checked:
        await w.gate.run_checks()
        w.dialled.clear()
    try:
        yield w
    finally:
        for c in list(w.gate.connections):
            c.end("ended:test")
        await asyncio.sleep(0)
        for front in fronts:
            front.close()
        up.close()


# -- addresses --


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (f"{DEVICE}:8080", "open"),
        ("device.example:8080", "open"),
        (f"{PUBLIC}:443", "open"),
        ("public.example:443", "open"),
        (f"{SERVER}:22", "server"),
        ("server.example:8000", "server"),
        (f"{OTHER_PRIVATE}:80", "private"),
        ("192.0.2.0:80", "home_edge"),
        ("192.0.2.255:80", "home_edge"),
        ("127.0.0.1:3128", "special"),
        ("0.0.0.0:3128", "special"),
        ("169.254.0.1:80", "special"),
        ("224.0.0.1:80", "special"),
        ("240.0.0.1:80", "special"),
        ("255.255.255.255:80", "special"),
        ("nowhere.example:80", "no_name"),
    ],
)
async def test_each_address_is_carried_or_refused_with_its_code(tmp_path, target, expected):
    async with world(tmp_path) as w:
        assert await w.code(target) == expected
        assert len(w.dialled) == (1 if expected == "open" else 0)


def test_the_default_address_check_is_the_standard_librarys():
    for n in gate.DOCKER_RANGES:
        assert not gate.ordinary_public(n[1])
    for text in (DEVICE, OTHER_PRIVATE, PUBLIC):
        assert not gate.ordinary_public(ipaddress.IPv4Address(text))


async def test_a_name_with_one_refused_answer_is_refused_whole(tmp_path):
    async with world(tmp_path) as w:
        w.names["mixed.example"] = [DEVICE, SERVER]
        assert await w.code("mixed.example:8080") == "server"
        assert w.dialled == []


async def test_the_connection_goes_to_the_address_that_was_checked(tmp_path):
    async with world(tmp_path) as w:
        answers = iter([[DEVICE], [SERVER], [DEVICE], [SERVER]])
        w.names["changes.example"] = lambda: next(answers)
        assert await w.code("changes.example:8080") == "open"
        assert w.looked_up == ["changes.example"]
        assert w.dialled == [(DEVICE, 8080)]
        assert await w.code("changes.example:8080") == "server"
        assert w.dialled == [(DEVICE, 8080)]


@linux_only
@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        (str(int(ipaddress.IPv4Address(SERVER))), "server"),
        (hex(int(ipaddress.IPv4Address(SERVER))), "server"),
        ("0300.0.02.02", "server"),
        ("192.0.514", "server"),
        (f"[::ffff:{SERVER}]", "server no_name"),  # musl has no IPv4 answer for it
        ("[::ffff:c000:202]", "server no_name"),
        ("[2001:db8::1]", "no_name"),
        ("[64:ff9b::c000:202]", "no_name"),
    ],
)
async def test_other_spellings_of_an_address_are_checked_as_the_address(tmp_path, spelling, expected):
    async with world(tmp_path) as w:
        w.gate.resolve = gate.resolve_ipv4
        assert await w.code(f"{spelling}:80") in expected.split()
        assert w.dialled == []


# -- requests --


async def test_connect_carries_bytes_both_ways_and_counts_them(tmp_path):
    async with world(tmp_path) as w:
        status, _, r, wr = await w.connect("device.example:8080", label="t3")
        assert status == 200
        wr.write(b"hello")
        assert await asyncio.wait_for(r.readexactly(5), WAIT_S) == b"hello"
        wr.close()
        row = (await w.logged(1))[0]
        assert (row["label"], row["host"], row["ip"], row["port"]) == ("t3", "device.example", DEVICE, 8080)
        assert (row["out"], row["in"], row["verdict"]) == (5, 5, "ok")


async def test_a_plain_request_is_sent_on_with_its_body_and_without_proxy_headers(tmp_path):
    async with world(tmp_path) as w:
        w.reply = b"HTTP/1.1 200 fine\r\n\r\n"
        auth = base64.b64encode(b"t1:x").decode()
        status, _, _, wr = await w.ask(
            "POST http://user@device.example:8080/a?b=1 HTTP/1.1\r\nHost: other.example\r\nAccept: */*\r\n"
            f"Proxy-Authorization: Basic {auth}\r\nProxy-Connection: keep-alive\r\nConnection: keep-alive\r\n"
            "Content-Length: 4\r\n\r\nbody"
        )
        assert status == 200
        wr.close()
        await w.logged(1)
        assert w.received == (
            b"POST /a?b=1 HTTP/1.1\r\nHost: device.example:8080\r\nAccept: */*\r\nContent-Length: 4\r\n"
            b"Connection: close\r\n\r\nbody"
        )
        assert w.log()[0]["out"] == len(w.received)


@pytest.mark.parametrize(
    "text",
    [
        "GET / HTTP/1.1\r\n\r\n",
        "GET ftp://device.example/ HTTP/1.1\r\n\r\n",
        "CONNECT device.example:0 HTTP/1.1\r\n\r\n",
        "CONNECT device.example:65536 HTTP/1.1\r\n\r\n",
        "CONNECT device.example:+80 HTTP/1.1\r\n\r\n",
        "CONNECT device.example:8_0 HTTP/1.1\r\n\r\n",
        "CONNECT device.example: HTTP/1.1\r\n\r\n",
        "CONNECT a:b:80 HTTP/1.1\r\n\r\n",
        "CONNECT [192.0.2.3 HTTP/1.1\r\n\r\n",
        "CONNECT dev ice.example:80 HTTP/1.1\r\n\r\n",
        "CONNECT d\xe9vice.example:80 HTTP/1.1\r\n\r\n",
        "CONNECT " + "a" * 254 + ":80 HTTP/1.1\r\n\r\n",
        "GET http://device.example#x HTTP/1.1\r\n\r\n",
        "CONNECT device.example:80 HTTP/1.1\r\nA: b\nC: d\r\n\r\n",
        "CONNECT device.example:80 HTTP/1.1\r\nA: b\x00\r\n\r\n",
        "CONNECT device.example:80 HTTP/1.1\r\nProxy-X: a\r\n folded: b\r\n\r\n",
        "CONNECT device.example:80 HTTP/1.1\r\nX: " + "a" * 40000 + "\r\n\r\n",
    ],
    ids=range(17),
)
async def test_a_request_that_is_not_exact_is_refused_before_a_lookup(tmp_path, text):
    async with world(tmp_path) as w:
        status, code, _, wr = await w.ask(text)
        wr.close()
        assert (status, code) == (400, "bad_request")
        assert w.looked_up == []


@pytest.mark.parametrize(
    ("rest", "path"), [("", "/"), ("/", "/"), ("?x=1", "/?x=1"), ("/a?b@c/d", "/a?b@c/d"), ("?a/b@c", "/?a/b@c")]
)
async def test_the_path_of_a_plain_request_starts_at_the_first_slash_or_question_mark(tmp_path, rest, path):
    async with world(tmp_path) as w:
        w.reply = b"HTTP/1.1 200 fine\r\n\r\n"
        status, _, _, wr = await w.ask(f"GET http://device.example{rest} HTTP/1.1\r\n\r\n")
        wr.close()
        assert status == 200
        assert w.received.startswith(f"GET {path} HTTP/1.1\r\nHost: device.example\r\n".encode())


async def test_a_refusal_never_carries_text_of_the_request(tmp_path):
    async with world(tmp_path) as w:
        w.failing[(DEVICE, 81)] = OSError("text of\r\nan: error")
        r, wr = await asyncio.open_connection("127.0.0.1", w.port)
        wr.write(b"CONNECT device.example:81 HTTP/1.1\r\n\r\n")
        answer = await asyncio.wait_for(r.read(), WAIT_S)
        wr.close()
        assert answer == (
            b"HTTP/1.1 502 gate: connect\r\nX-Gate: connect\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        )


# -- limits --


def test_the_limits_are_the_agreed_ones():
    assert gate.Limits() == gate.Limits(connections=64, connect_s=10, idle_s=600, total_s=3600)
    assert gate.Periods() == gate.Periods(check_s=180, retry_s=10, sweep_s=1, status_s=60)
    assert (gate.STALE_S, gate.LOG_FILE_BYTES) == (600, 8 * 1024 * 1024)


async def test_a_connection_over_the_number_is_turned_away_from_accept_on(tmp_path):
    async with world(tmp_path, connections=3) as w:
        waiting = [await asyncio.open_connection("127.0.0.1", w.port) for _ in range(3)]  # they ask for nothing yet
        while len(w.gate.connections) < 3:
            await asyncio.sleep(0.01)
        status, code, _, wr = await w.connect("device.example:8080")
        assert (status, code) == (503, "busy")
        wr.close()
        waiting[0][1].close()
        while len(w.gate.connections) > 2:
            await asyncio.sleep(0.01)
        assert await w.code("device.example:8080") == "open"


async def test_only_as_many_refusals_as_connections_wait_for_the_client(tmp_path):
    async with world(tmp_path, connections=1) as w:
        await w.connect("device.example:8080")
        drains, refuse = [], w.gate.refuse

        async def noted(c, r, wr, e, *, drain=True):
            drains.append(drain)
            await refuse(c, r, wr, e, drain=drain)

        w.gate.refuse = noted
        for _ in range(3):  # the clients keep their end open
            assert (await w.connect("device.example:8080"))[1] == "busy"
        assert drains == [True, False, False]


async def test_a_slow_connect_a_slow_lookup_and_a_slow_head_end_at_their_limits(tmp_path):
    async with world(tmp_path, connect_s=0.2, head_s=0.2) as w:
        w.silent.add((DEVICE, 82))
        assert await w.code("device.example:82") == "connect"

        async def slow(host, port):
            await asyncio.sleep(3600)

        w.gate.resolve = slow
        assert await w.code("device.example:80") == "connect"
        assert (await w.ask("CONNECT device"))[:2] == (400, "bad_request")


@pytest.mark.parametrize(
    ("moves", "verdict"), [([590, 20], "ended:idle"), ([500, 500, 500, 500, 500, 500, 500, 200], "ended:total")]
)
async def test_an_idle_or_old_connection_is_ended(tmp_path, moves, verdict):
    async with world(tmp_path) as w:
        _, _, r, wr = await w.connect("device.example:8080")
        for n, move in enumerate(moves):
            w.gate.sweep()
            assert w.log() == []
            w.clock.forward(move)
            w.settings()
            w.gate.checked = w.clock.steady
            if verdict == "ended:total" and n < len(moves) - 1:
                wr.write(b"x")
                await asyncio.wait_for(r.readexactly(1), WAIT_S)
        w.gate.sweep()
        assert (await w.logged(1))[0]["verdict"] == verdict
        with contextlib.suppress(ConnectionError):
            assert await asyncio.wait_for(r.read(), WAIT_S) == b""


async def test_bytes_out_within_an_hour_are_limited_for_all_connections_together(tmp_path):
    async with world(tmp_path) as w:
        w.settings(out_mb_hour=1)
        for _ in range(2):
            _, _, r, wr = await w.connect("device.example:8080")
            wr.write(b"x" * 450_000)
            await asyncio.wait_for(r.readexactly(450_000), WAIT_S)
            wr.close()
        _, _, r, wr = await w.connect("device.example:8080")
        sent = len(w.received)
        wr.write(b"x" * 450_000)
        with contextlib.suppress(ConnectionError):
            await asyncio.wait_for(r.read(), WAIT_S)
        assert w.log()[-1]["verdict"] == "ended:out_limit"
        assert len(w.received) <= 1_000_000 and len(w.received) - sent < 450_000
        w.gate.meter.add(1_000_000)
        assert await w.code("device.example:8080") == "out_limit"
        assert w.status_path.exists() and w.gate.meter.total() >= 1_000_000
        w.clock.forward(3661)
        w.settings(out_mb_hour=1)
        w.gate.checked = w.clock.steady
        assert await w.code("device.example:8080") == "open"


async def test_the_head_of_a_plain_request_counts_as_bytes_out(tmp_path):
    async with world(tmp_path) as w:
        w.settings(out_mb_hour=1)
        w.gate.meter.add(1_000_000 - 100)
        status, code, _, wr = await w.ask("GET http://device.example/" + "a" * 200 + " HTTP/1.1\r\n\r\n")
        wr.close()
        assert (status, code) == (403, "out_limit")
        assert w.received == b""


# -- settings file --


async def test_the_block_list_closes_an_address_or_one_port_of_it(tmp_path):
    async with world(tmp_path) as w:
        w.settings(blocked=[DEVICE, f"{PUBLIC}:8443"])
        assert await w.code("device.example:8080") == "blocked"
        assert await w.code("public.example:8443") == "blocked"
        assert await w.code("public.example:443") == "open"
        w.settings()
        assert await w.code("device.example:8080") == "open"


async def test_on_false_refuses_everything_without_a_lookup_and_ends_what_is_open(tmp_path):
    async with world(tmp_path) as w:
        await w.connect("public.example:443")
        w.settings(on=False)
        w.looked_up.clear()
        for target in (f"{PUBLIC}:443", f"{DEVICE}:80", "public.example:443"):
            assert await w.code(target) == "off"
        assert w.looked_up == []
        w.gate.sweep()
        assert "ended:off" in [row["verdict"] for row in await w.logged(4)]


async def test_a_gate_that_is_turned_off_during_a_lookup_does_not_connect(tmp_path):
    async with world(tmp_path) as w:

        def answer():
            w.settings(on=False)
            return [PUBLIC]

        w.names["public.example"] = answer
        assert await w.code("public.example:443") == "off"
        assert w.dialled == []


async def test_home_closed_in_the_settings_closes_home_only_also_what_is_open(tmp_path):
    async with world(tmp_path) as w:
        await w.connect("device.example:8080")
        _, _, r, wr = await w.connect("public.example:443")
        w.settings(home_open=False)
        assert await w.code("device.example:8080") == "home_closed"
        assert await w.code("public.example:443") == "open"
        w.gate.sweep()
        assert "ended:home_closed" in [row["verdict"] for row in await w.logged(3)]
        wr.write(b"still")
        assert await asyncio.wait_for(r.readexactly(5), WAIT_S) == b"still"


BROKEN = {
    "home_open missing": {"home_open": None},
    "not json": b"{",
    "not utf-8": b"\xff\xfe\x00",
    "a list": b"[]",
    "no version": {"v": None},
    "another version": {"v": 1},
    "no goals": {"goals": None},
    "goals as a list": {"goals": ["g12"]},
    "another goal's form": {"goals": {"g012": {"home_open": True}}},
    "a goal without a switch": {"goals": {"g12": {}}},
    "a goal with a word": {"goals": {"g12": {"home_open": "true"}}},
    "a goal with a key more": {"goals": {"g12": {"home_open": True, "x": 1}}},
    "too many goals": {"goals": {f"g{n}": {"home_open": True} for n in range(1, 1002)}},
    "version true": {"v": True},
    "on as text": {"on": "false"},
    "on as number": {"on": 1},
    "home_open as text": {"home_open": "yes"},
    "blocked as text": {"blocked": DEVICE},
    "a blocked name": {"blocked": ["device.example"]},
    "a blocked subnet": {"blocked": [HOME]},
    "a blocked number": {"blocked": [1]},
    "a blocked port 0": {"blocked": [f"{DEVICE}:0"]},
    "an empty blocked port": {"blocked": [f"{DEVICE}:"]},
    "too many blocked": {"blocked": [DEVICE] * 1001},
    "out as text": {"out_mb_hour": "5"},
    "out true": {"out_mb_hour": True},
    "out negative": {"out_mb_hour": -1},
    "written missing": {"written": None},
    "written as number": {"written": 1},
    "written without zone": {"written": "2026-01-01T00:00:00"},
    "written in the future": {"written": "2999-01-01T00:00:00+00:00"},
    "too long": {"padding": "x" * 256 * 1024},
}


@pytest.mark.parametrize("case", BROKEN)
async def test_a_broken_settings_file_closes_home_and_keeps_the_last_good_rest(tmp_path, case):
    async with world(tmp_path) as w:
        w.settings(blocked=[f"{PUBLIC}:8443"])
        assert await w.code("device.example:8080") == "open"
        bad = BROKEN[case]
        if isinstance(bad, bytes):
            w.conf.write_bytes(bad)
        else:
            w.settings(**bad)
        assert await w.code("device.example:8080") == "settings"
        assert await w.code("public.example:443") == "open"
        assert await w.code("public.example:8443") == "blocked"
        assert w.gate.settings_state == "broken"


async def test_a_missing_or_old_settings_file_closes_home_and_keeps_the_last_good_rest(tmp_path):
    async with world(tmp_path) as w:
        w.settings(age=590, blocked=[f"{PUBLIC}:8443"])
        assert await w.code("device.example:8080") == "open"
        w.settings(age=610, blocked=[f"{PUBLIC}:8443"])
        assert await w.code("device.example:8080") == "settings"
        assert (await w.code("public.example:443"), await w.code("public.example:8443")) == ("open", "blocked")
        assert w.gate.settings_state == "old"
        w.conf.unlink()
        assert await w.code("device.example:8080") == "settings"
        assert (await w.code("public.example:443"), await w.code("public.example:8443")) == ("open", "blocked")
        assert w.gate.settings_state == "missing"
        w.settings()
        assert await w.code("device.example:8080") == "open"


async def test_off_stays_off_when_the_file_goes_missing(tmp_path):
    async with world(tmp_path) as w:
        w.settings(on=False)
        assert await w.code("public.example:443") == "off"
        w.conf.unlink()
        assert await w.code("public.example:443") == "off"


async def test_without_any_good_settings_since_the_start_everything_is_refused(tmp_path):
    async with world(tmp_path, checked=False) as w:
        w.conf.unlink()
        await w.gate.run_checks()
        assert await w.code("public.example:443") == "settings"
        assert await w.code("device.example:8080") == "settings"
        assert (w.status()["home"], w.status()["why"]) == ("closed", "settings")


# -- host values --


@pytest.mark.parametrize(
    ("home", "server", "canary"),
    [
        ("", SERVER, "22"),
        (HOME, "", "22"),
        (HOME, SERVER, ""),
        ("192.0.2.5/24", SERVER, "22"),
        ("192.0.2.2", SERVER, "22"),
        (HOME, "198.51.100.1", "22"),
        (HOME, SERVER, "0"),
        (HOME, SERVER, "ssh"),
        (HOME, "server.example", "22"),
        ("0.0.0.0/0", SERVER, "22"),
        (str(PUBLIC_NET.supernet(new_prefix=15)), PUBLIC, "22"),
        ("169.254.7.0/24", "169.254.7.2", "22"),
        *((str(n), str(n[2]), "22") for n in gate.NOT_HOME),
        *((str(s), str(s[2]), "22") for s in list(gate.NOT_HOME[1].subnets(new_prefix=24))[::85]),
        *((str(n.supernet(1)) if n.prefixlen > 16 else str(n), str(n[2]), "22") for n in gate.DOCKER_RANGES),
        *((str(n), str(n[2]), "22") for n in gate.DOCKER_RANGES),
    ],
)
def test_a_missing_malformed_or_too_wide_host_value_is_not_accepted(home, server, canary):
    with pytest.raises(ValueError):
        gate.Host.parse(home, server, canary)


def test_the_first_home_subnets_beside_dockers_ranges_are_accepted():
    for n in gate.DOCKER_RANGES:
        inside = next(n.subnets(new_prefix=n.prefixlen + 1))
        assert gate.Host.parse(str(inside), str(inside[2]), "22").home == inside


@pytest.mark.parametrize("bad", ["192.0.2", "192.0.2.4.", "device.example", HOME, "2001:db8::1"])
async def test_a_never_list_that_cannot_be_kept_closes_home_and_the_readable_part_holds(tmp_path, bad):
    async with world(tmp_path) as w:
        w.gate.host = gate.Host.parse(HOME, SERVER, "22", f"{DEVICE} {bad},{PUBLIC}")
        assert await w.code("device.example:8080") == "never"
        assert await w.code("public.example:443") == "never"
        assert await w.code("192.0.2.4:80") == "never_list"
        assert await w.code("203.0.113.8:443") == "open"
        w.gate.write_status()
        assert (w.status()["home"], w.status()["never"]) == ("closed_by_host", 2)


@pytest.mark.parametrize("never", ["", " ", ","])
async def test_an_empty_never_list_leaves_home_open(tmp_path, never):
    async with world(tmp_path) as w:
        w.gate.host = gate.Host.parse(HOME, SERVER, "22", never)
        assert await w.code("device.example:8080") == "open"
        w.gate.write_status()
        assert (w.status()["home"], w.status()["never"]) == ("open", 0)


async def test_an_address_of_the_never_list_is_always_refused_whatever_the_settings_say(tmp_path):
    async with world(tmp_path) as w:
        await w.connect("device.example:8080")
        w.gate.host = gate.Host.parse(HOME, SERVER, "22", f"{DEVICE},{PUBLIC} 198.51.100.9")
        for target in ("device.example:8080", f"{DEVICE}:22", "public.example:443"):
            assert await w.code(target) == "never"
        assert await w.code("192.0.2.4:80") == "open"
        w.names["mixed.example"] = ["192.0.2.4", DEVICE]
        assert await w.code("mixed.example:80") == "never"
        w.gate.sweep()
        assert "ended:never" in [row["verdict"] for row in await w.logged(6)]
        w.gate.write_status()
        assert (w.status()["home"], w.status()["never"]) == ("open", 3)


async def test_without_host_values_everything_is_refused(tmp_path):
    async with world(tmp_path) as w:
        w.gate.host = None
        assert await w.code("public.example:443") == "not_configured"
        assert await w.code("device.example:8080") == "not_configured"
        assert w.looked_up == []


# -- checks --


async def test_everything_is_refused_until_the_first_round_of_checks_has_passed(tmp_path):
    async with world(tmp_path, checked=False) as w:
        assert await w.code("public.example:443") == "starting"
        w.silent.discard((SERVER, 22))
        await w.gate.run_checks()
        assert await w.code("public.example:443") == "starting"
        assert await w.code("device.example:8080") == "starting"
        w.silent.add((SERVER, 22))
        await w.gate.run_checks()
        assert await w.code("public.example:443") == "open"
        assert await w.code("device.example:8080") == "open"


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (None, "connected"),
        (ConnectionRefusedError(111, "refused"), "refused"),
        (OSError(113, "no route to host"), "unreachable"),
        (OSError(101, "network is unreachable"), "unreachable"),
    ],
)
async def test_a_check_passes_only_on_a_timeout_and_a_failed_one_closes_home(tmp_path, error, result):
    async with world(tmp_path) as w:
        await w.connect("device.example:8080")
        w.silent.discard(("198.51.100.129", 22))
        if error:
            w.failing[("198.51.100.129", 22)] = error
        await w.gate.run_checks()
        status = w.status()
        assert status["checks"] == {"outward_gateway": "timeout", "inner_gateway": result, "server_1": "timeout"}
        assert (status["ok"], status["opened"], status["home"]) == (False, True, "closed_by_check")
        assert await w.code("device.example:8080") == "checks"
        assert await w.code("public.example:443") == "open"
        w.gate.sweep()
        assert "ended:checks" in [row["verdict"] for row in await w.logged(3)]


async def test_a_timeout_that_came_late_is_not_a_pass(tmp_path):
    async with world(tmp_path) as w:
        dial = w.dial

        async def stalls(ip, port):
            if ip == SERVER:
                time.sleep(1.3)
            return await dial(ip, port)

        w.gate.dial = stalls
        await w.gate.run_checks()
        assert w.status()["checks"]["server_1"] == "stalled"
        assert await w.code("device.example:8080") == "checks"


async def test_checks_that_cannot_run_count_as_failed(tmp_path):
    def broken():
        raise ValueError("no such network")

    async with world(tmp_path) as w:
        for targets in (dict, broken):
            w.gate.ok = True
            w.gate.targets = targets
            await w.gate.run_checks()
            assert w.gate.ok is False
            assert await w.code("device.example:8080") == "checks"


async def test_checks_older_than_ten_minutes_count_as_failed(tmp_path):
    async with world(tmp_path) as w:
        w.clock.forward(590)
        w.settings()
        assert await w.code("device.example:8080") == "open"
        w.clock.forward(20)
        w.settings()
        assert await w.code("device.example:8080") == "checks"


def _route(iface, dest, gateway, mask):
    def word(text):
        return ipaddress.IPv4Address(text).packed[::-1].hex().upper()

    return f"{iface}\t{word(dest)}\t{word(gateway)}\t0003\t0\t0\t0\t{word(mask)}\t0\t0\t0\n"


ROUTES = (
    "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
    + _route("eth1", "0.0.0.0", "198.51.100.1", "0.0.0.0")
    + _route("eth0", "198.51.100.128", "0.0.0.0", "255.255.255.128")
    + _route("eth1", "198.51.100.0", "0.0.0.0", "255.255.255.128")
)


SECOND = _route("eth2", "203.0.113.128", "0.0.0.0", "255.255.255.128")


def test_the_checks_go_to_the_server_on_every_bridge_and_at_its_own_addresses_only():
    host = gate.Host.parse(HOME, f"{SERVER}, 203.0.113.1", "2222")
    assert gate.check_targets(host, ROUTES + SECOND) == {
        "outward_gateway": ("198.51.100.1", 2222),
        "inner_gateway_1": ("198.51.100.129", 2222),
        "inner_gateway_2": ("203.0.113.129", 2222),
        "server_1": (SERVER, 2222),
        "server_2": ("203.0.113.1", 2222),
    }
    assert gate.check_targets(None, ROUTES) == {}


def test_the_gate_listens_on_every_device_without_the_default_route():
    assert gate.inner_networks(ROUTES) == {"eth0": ipaddress.IPv4Network("198.51.100.128/25")}
    assert set(gate.inner_networks(ROUTES + SECOND)) == {"eth0", "eth2"}
    swapped = ROUTES.replace("eth0", "x").replace("eth1", "eth0").replace("x", "eth1")
    assert set(gate.inner_networks(swapped)) == {"eth1"}


@pytest.mark.parametrize("keep", [0, 1, 2])
def test_a_routing_table_without_an_outward_and_an_internal_network_is_not_accepted(keep):
    with pytest.raises(ValueError):
        gate.parse_routes("".join(ROUTES.splitlines(keepends=True)[: 1 + keep]))


# -- which box, and which goal --


async def test_home_is_open_to_the_goals_that_have_it_and_only_while_it_is_open_at_all(tmp_path):
    async with world(tmp_path) as w:
        w.settings(goals={"g12": {"home_open": True}, "g13": {"home_open": False}})
        assert [await w.code(f"{DEVICE}:80", box) for box in (1, 2)] == ["open", "home_closed"]
        assert [await w.code(f"{PUBLIC}:80", box) for box in (1, 2)] == ["open", "open"]
        w.holds(1, "g13")
        w.holds(2, "g12")
        assert [await w.code(f"{DEVICE}:80", box) for box in (1, 2)] == ["home_closed", "open"]
        w.settings(home_open=False)
        assert [await w.code(f"{DEVICE}:80", box) for box in (1, 2)] == ["home_closed"] * 2
        rows = await w.logged(8)
        assert [(r["box"], r["goal"]) for r in rows[:2]] == [(1, "g12"), (2, "g13")]


async def test_a_box_without_a_goal_or_with_one_that_is_not_told_gets_nothing_and_asks_for_no_name(tmp_path):
    async with world(tmp_path) as w:
        w.settings(goals={"g13": {"home_open": True}})
        for goal in (None, "g12"):
            w.holds(1, goal)
            for target in (f"{PUBLIC}:80", f"{DEVICE}:80", "public.example:443", "192.0.2.255:80"):
                assert await w.code(target) == "no_goal"
            # What its own check asks for: with the master switch on, whatever a goal may.
            assert await w.code(f"{SERVER}:22") == "server"
        assert w.looked_up == [PUBLIC, DEVICE, "192.0.2.255", SERVER] * 2 and w.dialled == []
        w.settings(on=False, goals={})
        assert await w.code(f"{SERVER}:22") == "off"


async def test_what_a_command_calls_itself_decides_nothing(tmp_path):
    async with world(tmp_path) as w:
        w.settings(goals={"g12": {"home_open": True}})
        for label in ("g12", "1", "box1", "t3"):
            assert (await w.connect(f"{PUBLIC}:80", label, box=2))[1] == "no_goal"


BAD_PLACES = {
    "missing": None,
    "empty": b"",
    "not json": b"{",
    "an array": b"[]",
    "too long": b" " * 4097,
    "deep": b"[" * 4000,
}
OTHER_PLACES = {
    "another version": {"v": 2},
    "true as version": {"v": True},
    "another box's": {"box": 2},
    "no address": {"address": None},
    "a number as address": {"address": 5},
    "another address of the network": {"address": "127.0.0.9/24"},
    "the same address in another network": {"address": "127.0.0.1/8"},
    "another network": {"address": "127.0.3.2/24"},
    "no length": {"address": "127.0.0.1"},
    "a name": {"address": "gate/24"},
    "a key more": {"x": 1},
    "another goal's form": {"goal": "g012"},
    "a word as goal": {"goal": "g12 "},
    "a list as goal": {"goal": ["g12"]},
}


@pytest.mark.parametrize("what", [*BAD_PLACES, *OTHER_PLACES])
async def test_a_connection_whose_place_is_not_certain_is_refused(tmp_path, what):
    async with world(tmp_path) as w:
        if what in OTHER_PLACES:
            w.holds(1, "g12", **OTHER_PLACES[what])
        elif BAD_PLACES[what] is None:
            (w.boxes / "1" / "place.json").unlink()
        else:
            (w.boxes / "1" / "place.json").write_bytes(BAD_PLACES[what])
        assert [await w.code(target) for target in (f"{PUBLIC}:80", f"{SERVER}:22")] == ["no_place"] * 2
        assert await w.code(f"{PUBLIC}:80", 2) == "open"  # the other box is not concerned
        assert w.looked_up == [PUBLIC]


async def test_two_boxes_that_say_the_same_address_are_both_refused(tmp_path):
    async with world(tmp_path) as w:
        w.holds(2, "g13", address="127.0.0.1/24")
        assert [await w.code(f"{PUBLIC}:80", box) for box in (1, 2)] == ["no_place"] * 2


async def test_a_peer_is_taken_for_no_other_network_than_its_listeners(tmp_path):
    """The address of box 2, on the listener of box 1: neither is meant."""
    async with world(tmp_path) as w:
        r, wr = await asyncio.open_connection("127.0.0.1", w.port, local_addr=("127.0.2.2", 0))
        w.kept.append(wr)
        wr.write(f"CONNECT {PUBLIC}:80 HTTP/1.1\r\n\r\n".encode())
        assert b"X-Gate: no_place" in await asyncio.wait_for(r.read(500), WAIT_S)


async def test_a_connection_ends_when_its_box_holds_another_goal(tmp_path):
    async with world(tmp_path) as w:
        first = await w.connect(f"{PUBLIC}:80")
        second = await w.connect(f"{PUBLIC}:80", box=2)
        w.gate.sweep()
        assert len(w.gate.connections) == 2
        w.holds(1, "g13")  # which may do the same
        w.gate.sweep()
        rows = await w.logged(1)
        assert rows[0]["verdict"] == "ended:goal" and rows[0]["goal"] == "g12"
        assert len(w.gate.connections) == 1 and not second[3].is_closing()
        first[3].close()
        (w.boxes / "2" / "place.json").unlink()
        w.gate.sweep()
        assert (await w.logged(2))[1]["verdict"] == "ended:goal"


async def test_a_goal_that_is_no_longer_told_loses_its_connections(tmp_path):
    async with world(tmp_path) as w:
        await w.connect(f"{PUBLIC}:80")
        w.settings(goals={"g13": {"home_open": True}})
        w.gate.sweep()
        assert (await w.logged(1))[0]["verdict"] == "ended:no_goal"


async def test_one_box_takes_at_most_its_part_of_the_connections(tmp_path):
    async with world(tmp_path, connections=4, of_one_box=2) as w:
        held = [await w.connect(f"{PUBLIC}:80", box=2) for _ in range(2)]
        assert await w.code(f"{PUBLIC}:80", 2) == "busy"
        assert await w.code(f"{PUBLIC}:80", 1) == "open" and len(held) == 2


def test_the_goals_and_the_place_are_the_servers_own_patterns():
    server = (ROOT / "box" / "server.py").read_text(encoding="utf-8")
    relay = (ROOT / "box" / "relay.py").read_text(encoding="utf-8")
    line = f'_GOAL = re.compile(r"{gate._GOAL.pattern}")'
    assert line in server and line in relay


@linux_only
def test_a_listener_takes_only_what_came_in_over_its_device(monkeypatch):
    asked = []

    class Socket(socket.socket):
        def setsockopt(self, *a):
            asked.append(a)

        def bind(self, address):
            asked.append(("bind", address))
            super().bind(address)

    monkeypatch.setattr(gate.socket, "socket", Socket)
    gate.listener("eth7", "127.0.0.1", 0).close()
    device = (socket.SOL_SOCKET, 25, b"eth7\0")
    assert device in asked and asked.index(device) < asked.index(("bind", ("127.0.0.1", 0)))


@linux_only
def test_without_its_device_there_is_no_listener(monkeypatch):
    with pytest.raises(OSError):
        gate.listener("nodevice", "127.0.0.1", 0)
    monkeypatch.setattr(gate, "inner_networks", lambda text: {"lo": ipaddress.IPv4Network("198.51.100.0/24")})
    with pytest.raises(ValueError):  # the device's address is not of its network
        gate.listeners(0)


# -- log and status --


async def test_hostile_names_and_labels_reach_the_log_as_one_bounded_line(tmp_path):
    async with world(tmp_path) as w:
        for label in ('a"}\n{"x": 1', "<b>", "x" * 33, "é", "ok-label_1"):
            _, _, _, wr = await w.connect("device.example:8080", label=label)
            wr.close()
        for head in (
            b"CONNECT <script>:80 HTTP/1.1\r\n\r\n",
            b"CONNECT device.example:80 HTTP/1.1\r\nProxy-Authorization: Basic %%%\r\n\r\n",
        ):
            (await w.ask(head))[3].close()
        rows = await w.logged(7)
        assert sorted(r["label"] for r in rows) == ["", *["invalid"] * 5, "ok-label_1"]
        for line in w.log_path.read_bytes().splitlines():
            assert len(line) < 700
            assert set(json.loads(line)) == {
                "t",
                "box",
                "goal",
                "label",
                "host",
                "name",
                "ip",
                "port",
                "out",
                "in",
                "s",
                "verdict",
            }


@pytest.mark.parametrize("value", [b"\xe9\xff", b"w\xe9==", b"=", b"====", b"dDM6eA"])
async def test_a_label_that_cannot_be_decoded_is_logged_as_invalid_and_the_request_is_answered(tmp_path, value):
    async with world(tmp_path) as w:
        status, code, _, wr = await w.ask(
            b"CONNECT server.example:80 HTTP/1.1\r\nProxy-Authorization: Basic " + value + b"\r\n\r\n"
        )
        wr.close()
        assert (status, code) == (403, "server")
        row = (await w.logged(1))[0]
        assert row["verdict"] == "server" and row["label"] in ("invalid", "")


async def test_an_unexpected_error_ends_one_connection_with_a_verdict(tmp_path):
    async with world(tmp_path) as w:
        w.failing[(DEVICE, 83)] = ZeroDivisionError("text")
        r, wr = await asyncio.open_connection("127.0.0.1", w.port)
        wr.write(b"CONNECT device.example:83 HTTP/1.1\r\n\r\n")
        assert await asyncio.wait_for(r.read(), WAIT_S) == b""
        wr.close()
        assert (await w.logged(1))[0]["verdict"] == "ended:error"
        assert await w.code("device.example:8080") == "open"


def test_the_log_checks_every_text_field_itself_and_cuts_by_length(tmp_path):
    log = gate.ConnectionLog(tmp_path / "log")
    for host in ("a\nb", "a b", "é", "x" * 254, "fine.example"):
        log.write(place=None, label="l" * 33, host=host, ip="", port=0, out=0, in_=0, s=0, verdict="ok")
    rows = [json.loads(line) for line in (tmp_path / "log").read_bytes().splitlines()]
    assert [r["host"] for r in rows] == ["invalid"] * 4 + ["fine.example"]
    assert {r["label"] for r in rows} == {"invalid"}


def test_the_log_is_two_files_of_the_stated_size(tmp_path):
    log = gate.ConnectionLog(tmp_path / "log", max_bytes=2000)
    for n in range(100):
        log.write(place=None, label="t", host=f"h{n}.example", ip=PUBLIC, port=443, out=1, in_=2, s=0.5, verdict="ok")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["log", "log.1"]
    assert all(p.stat().st_size <= 2000 for p in tmp_path.iterdir())
    assert json.loads((tmp_path / "log").read_bytes().splitlines()[-1])["host"] == "h99.example"


async def test_every_connection_leaves_exactly_one_line(tmp_path):
    async with world(tmp_path, connections=1) as w:
        _, _, _, first = await w.connect("device.example:8080")
        assert await w.code("device.example:8080") == "busy"
        first.close()
        await w.logged(2)
        assert await w.code("server.example:80") == "server"
        assert sorted(r["verdict"] for r in await w.logged(3)) == ["busy", "ok", "server"]


async def test_the_status_file_says_what_is_in_force(tmp_path):
    async with world(tmp_path) as w:
        s = w.status()
        assert set(s) == {
            "v",
            "written",
            "started",
            "checked",
            "ok",
            "opened",
            "home",
            "home_since",
            "why",
            "settings",
            "checks",
            "never",
            "connections",
            "out_bytes_hour",
        }
        assert (s["v"], s["ok"], s["opened"], s["home"], s["why"]) == (1, True, True, "open", None)
        assert datetime.fromisoformat(s["checked"]).tzinfo is not None
        assert not re.search(r"\d+\.\d+\.\d+\.\d+", w.status_path.read_text())


async def test_the_status_file_tells_the_ways_home_can_be_closed_apart_with_the_time(tmp_path):
    async with world(tmp_path, checked=False) as w:

        def expect(home, why, since):
            s = w.status()
            assert (s["home"], s["why"], s["home_since"]) == (home, why, gate.stamp(since))

        async def step(seconds, home, why):
            w.clock.forward(seconds)
            w.gate.sweep()
            expect(home, why, w.clock.wall)
            changed = w.clock.wall
            w.clock.forward(7)
            w.gate.sweep()
            w.gate.write_status()
            expect(home, why, changed)  # later writes keep the time of the change

        w.gate.write_status()
        expect("closed", "starting", w.clock.wall)
        w.clock.forward(5)
        await w.gate.run_checks()
        expect("open", None, w.clock.wall)
        w.settings(home_open=False)
        await step(5, "closed_by_owner", "home_closed")
        w.settings()
        await step(5, "open", None)
        w.conf.write_bytes(b"{")
        await step(5, "closed_by_settings", "settings")
        w.settings(on=False)
        await step(5, "closed", "off")
        w.settings()
        await step(5, "open", None)
        w.silent.discard((SERVER, 22))
        w.clock.forward(5)
        await w.gate.run_checks()
        expect("closed_by_check", "checks", w.clock.wall)
        w.silent.add((SERVER, 22))
        await w.gate.run_checks()
        w.settings()
        w.clock.forward(590)
        w.settings()
        w.gate.sweep()
        assert w.status()["home"] == "open"
        await step(20, "closed_by_check", "checks")  # the last round is older than ten minutes
        w.gate.host = None
        await step(5, "closed", "not_configured")


# -- the program --


@contextlib.asynccontextmanager
async def running(w, **periods):
    """The whole program of a gate, with short periods."""
    w.gate.periods = gate.Periods(**{"check_s": 3600, "retry_s": 3600, "sweep_s": 3600, "status_s": 3600} | periods)
    with socket.create_server(("127.0.0.1", 0)) as s:
        w.port = s.getsockname()[1]
    sock = socket.create_server(("127.0.0.1", w.port))
    task = asyncio.create_task(w.gate.serve([(sock, ipaddress.IPv4Network(NETS[1][0]))]))
    try:
        await until(lambda: w.gate.checked is not None)
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, WAIT_S)


async def until(condition):
    async with asyncio.timeout(WAIT_S):
        while not condition():
            await asyncio.sleep(0.02)


async def test_the_program_ends_open_connections_by_itself(tmp_path):
    async with world(tmp_path, checked=False) as w, running(w, sweep_s=0.05):
        assert await w.code("device.example:8080") == "open"
        await w.connect("device.example:8080")
        w.settings(on=False)
        await until(lambda: "ended:off" in [row["verdict"] for row in w.log()])


def note_rounds(w):
    rounds, run_checks = [], w.gate.run_checks

    async def noted():
        await run_checks()
        rounds.append(w.gate.ok)

    w.gate.run_checks = noted
    return rounds


async def test_the_program_repeats_its_checks_after_a_round_that_passed(tmp_path):
    async with world(tmp_path, checked=False) as w:
        rounds = note_rounds(w)
        async with running(w, check_s=0.05):
            await until(lambda: len(rounds) >= 3)
            assert all(rounds)
            w.silent.discard((SERVER, 22))
            await until(lambda: not w.gate.ok)
            assert w.status()["home"] == "closed_by_check"


async def test_the_program_asks_sooner_after_a_round_that_failed_and_not_after_one_that_passed(tmp_path):
    async with world(tmp_path, checked=False) as w:
        rounds = note_rounds(w)
        w.silent.discard((SERVER, 22))
        async with running(w, retry_s=0.05):
            await until(lambda: len(rounds) >= 3)
            w.silent.add((SERVER, 22))
            await until(lambda: w.gate.ok)
            await asyncio.sleep(0.5)
            assert rounds.count(True) == 1 and rounds[-1] is True


async def test_the_program_renews_its_status_by_itself(tmp_path):
    async with world(tmp_path, checked=False) as w, running(w, status_s=0.05):
        before = w.status()["written"]
        w.clock.forward(100)
        await until(lambda: w.status()["written"] != before)


async def test_the_program_listens_on_the_address_it_is_given_only(tmp_path):
    async with world(tmp_path, checked=False) as w, running(w):
        assert await w.code("device.example:8080") == "open"
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.2", w.port)


async def test_the_program_ends_when_one_of_its_parts_fails_also_with_a_connection_open(tmp_path):
    async with world(tmp_path, checked=False) as w, running(w, sweep_s=0.2) as task:
        await w.connect("device.example:8080")

        def fails():
            raise ZeroDivisionError

        w.gate.sweep = fails
        with pytest.raises(ExceptionGroup):
            await asyncio.wait_for(task, WAIT_S)
        assert "ended:stop" in [row["verdict"] for row in await w.logged(1)]


@linux_only
@pytest.mark.parametrize("values", [{}, {"GATE_HOME": HOME, "GATE_SERVER": SERVER, "GATE_CANARY": "22"}])
def test_the_program_replaces_the_status_of_an_earlier_run_before_it_listens(tmp_path, values):
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"v": 1, "ok": True, "opened": True}))
    env = {
        "PATH": os.environ["PATH"],
        "GATE_STATUS": str(status),
        "GATE_LOG": str(tmp_path / "log"),
        "GATE_CONF": str(tmp_path / "none"),
        **values,
    }
    p = subprocess.Popen([sys.executable, "-I", str(GATE_PY)], env=env)
    try:
        end = time.monotonic() + 20
        while "why" not in (data := json.loads(status.read_text())) and time.monotonic() < end:
            time.sleep(0.05)
        assert (data["ok"], data["opened"]) == (False, False)
        # With no values there is nothing to ask, and where it can listen the first round is over at once.
        assert data["checked"] is None or not values
        assert data["why"] == ("starting" if values else "not_configured")
    finally:
        p.terminate()
        assert p.wait(10) == 0


# -- text --


def test_the_gate_uses_the_standard_library_only_and_names_no_address_of_a_host():
    text = GATE_PY.read_text(encoding="utf-8")
    modules = set(re.findall(r"^\s*(?:import|from) (\w+)", text, re.M))
    assert modules <= sys.stdlib_module_names
    documentation = [ipaddress.IPv4Network(n) for n in (HOME, "198.51.100.0/24", "203.0.113.0/24")]
    for found in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
        a = ipaddress.IPv4Address(found)
        assert found in ("0.0.0.0", "10.0.0.0", "169.254.0.0") or any(a in n for n in documentation), found


@pytest.mark.parametrize("bad", [
    {"net": "unknown"}, {"net": None}, {"allow": "pypi.org"}, {"allow": [1]}, {"extra": True},
    {"allow": ["a.test"] * 201}, {"allow": ["a.*.test"]}, {"allow": ["127.0.0.1"]},
    {"allow": ["-bad.test"]}, {"allow": ["a..test"]}, {"allow": ["a" * 64 + ".test"]},
])
def test_v3_rejects_invalid_policy(tmp_path, bad):
    w = World(tmp_path)
    w.settings(v=3, goals={"g12": {"home_open": False, "net": "allowlist", "allow": [], **bad}})
    with pytest.raises(ValueError):
        gate.Settings.parse(w.conf.read_bytes(), w.clock.wall)


async def test_name_rules_before_dns_and_address_rules_afterwards(tmp_path):
    async with world(tmp_path) as w:
        policy = {"home_open": False, "net": "allowlist", "allow": ["pypi.org", "*.hf.co", "server.example"]}
        w.settings(v=3, goals={"g12": policy})
        for host in ("evilpypi.org", "pypi.org.evil.com", "hf.co", "evilhf.co", PUBLIC, "127.1"):
            assert await w.code(host) == "not_allowed"
        assert (await w.ask("GET http://other.org/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n"))[1] == "not_allowed"
        assert not w.looked_up
        assert await w.code("server.example") == "server"
        for host in ("PyPI.org.", "cdn.hf.co"):
            w.names[host] = [PUBLIC]
            assert await w.code(host) == "open"
        w.settings(v=3, goals={"g12": {**policy, "net": "off"}})
        assert await w.code("pypi.org") == "offline"
        assert await w.code(SERVER) == "offline"
        assert any(r["name"] == "pypi.org" and r["verdict"] == "offline" for r in await w.logged(12))


async def test_policy_change_ends_established_tunnel(tmp_path):
    async with world(tmp_path) as w:
        status, _, r, _ = await w.connect("public.example")
        assert status == 200
        w.settings(v=3, goals={"g12": {"home_open": True, "net": "allowlist", "allow": ["public.example"]}})
        w.gate.sweep()
        assert await asyncio.wait_for(r.read(), WAIT_S) == b""
