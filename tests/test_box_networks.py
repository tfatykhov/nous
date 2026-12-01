"""F125: the gate and the relay on two networks, each with a box on it: who a connection is taken for.

The programs are the real ones, in network namespaces that are joined by veth pairs, with none of docker's rules and the
kernel's defaults. That needs root (and the rights to make namespaces): elsewhere these tests are skipped.
"""

import fcntl
import json
import os
import socket
import struct
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLONE_NEWNET = 0x40000000
G12, G13 = 20012, 20013
# Network: the address of gate and relay, and the box's.
NET1, NET2 = ("198.51.100.2", "198.51.100.3"), ("198.51.100.130", "198.51.100.131")
MASK = "255.255.255.128"


def _allowed() -> bool:
    if sys.platform != "linux" or os.geteuid() != 0:
        return False
    return (
        subprocess.run([sys.executable, "-c", f"import os; os.unshare({CLONE_NEWNET})"], capture_output=True).returncode
        == 0
    )


pytestmark = pytest.mark.skipif(not _allowed(), reason="needs root and network namespaces")


# ---- networks, with nothing but the kernel ----------------------------------------------------------------------


def _attribute(kind: int, data: bytes) -> bytes:
    raw = struct.pack("HH", 4 + len(data), kind) + data
    return raw + b"\0" * (-len(raw) % 4)


def veth(name: str, peer: str, pid: int) -> None:
    """A pair in this namespace, its other end in the namespace of ``pid``."""
    info = struct.pack("BxHiII", 0, 0, 0, 0, 0)
    other = info + _attribute(3, peer.encode() + b"\0") + _attribute(19, struct.pack("I", pid))  # IFNAME, NET_NS_PID
    kind = _attribute(1, b"veth") + _attribute(2, _attribute(1, other))  # KIND, DATA (PEER)
    body = info + _attribute(3, name.encode() + b"\0") + _attribute(18, kind)  # LINKINFO
    head = struct.pack("IHHII", 16 + len(body), 16, 0x1 | 0x4 | 0x200 | 0x400, 1, 0)  # NEWLINK; REQUEST ACK EXCL CREATE
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as s:
        s.bind((0, 0))
        s.send(head + body)
        assert struct.unpack("i", s.recv(4096)[16:20])[0] == 0


def address(device: str, text: str, mask: str) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        name = device.encode()
        for call, value in ((0x8916, text), (0x891C, mask)):  # SIOCSIFADDR, SIOCSIFNETMASK
            fcntl.ioctl(s, call, struct.pack("16sH2x4s8x", name, socket.AF_INET, socket.inet_aton(value)))
        fcntl.ioctl(s, 0x8914, struct.pack("16sH", name, 0x41))  # SIOCSIFFLAGS: up, running


def default_route(gateway: str) -> None:
    def part(text):
        return struct.pack("H2x4s8x", socket.AF_INET, socket.inet_aton(text))

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:  # SIOCADDRT: a route that is up, with a gateway
        route = struct.pack("L", 0) + part("0.0.0.0") + part(gateway) + part("0.0.0.0") + struct.pack("H", 3)
        fcntl.ioctl(s, 0x890B, route + b"\0" * 64)


class Namespace:
    """A network namespace, held by a process that sleeps."""

    def __init__(self):
        code = f"import os, time; os.unshare({CLONE_NEWNET}); print(1, flush=True); time.sleep(600)"
        self.proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.proc.stdout.readline()

    def python(self, code: str, *args, user: int | None = None, **kw) -> subprocess.Popen:
        enter = f"import os; os.setns(os.open('/proc/{self.proc.pid}/ns/net', 0), {CLONE_NEWNET})\n"
        drop = f"os.setgroups([]); os.setresgid({user}, {user}, {user}); os.setresuid({user}, {user}, {user})\n"
        text = enter + (drop if user else "") + code
        return subprocess.Popen(
            [sys.executable, "-c", text, *args],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **kw,
        )

    def do(self, code: str, *args, user: int | None = None) -> str:
        done = self.python(code, *args, user=user)
        out, err = done.communicate(timeout=60)
        assert done.returncode == 0, err
        return out.strip()


MINE = "import sys; sys.path.insert(0, 'tests'); import test_box_networks as t\n"
GATE = """
import asyncio, importlib.util, sys
spec = importlib.util.spec_from_file_location("gate", "box/gate.py")
gate = sys.modules["gate"] = importlib.util.module_from_spec(spec); spec.loader.exec_module(gate)
async def run_checks(self):
    self.ok = self.opened = True; self.checked = self.clock(); self.write_status()
gate.Gate.run_checks = run_checks
asyncio.run(gate.main())
"""
RELAY = """
import sys; sys.path.insert(0, "tests")
from box_relay_runner import load
relay = load()
def run_checks(self):
    import time
    self.ok = self.opened = True; self.checked = time.monotonic(); self.write_status()
relay.Relay.run_checks = run_checks
relay.main()
"""
ASK = """
import socket, sys
how, target, port, source = sys.argv[1:5]
s = socket.socket(); s.settimeout(4)
try:
    if how == "device": s.setsockopt(socket.SOL_SOCKET, 25, b"box0\\0")
    if how == "freebind": s.setsockopt(0, 15, 1); s.bind((source, 0))
    s.connect((target, int(port)))
    if port == "3128": s.sendall(b"CONNECT 203.0.113.7:80 HTTP/1.1\\r\\n\\r\\n")
    else: s.sendall(b"GET /o/mine/info/refs?service=git-upload-pack HTTP/1.1\\r\\nHost: relay\\r\\n\\r\\n")
    said = s.recv(1000).decode()
    print(next((line.split(": ")[1] for line in said.splitlines() if line.startswith("X-")), said.split()[1]))
except OSError as e:
    print("no connection")
"""


@pytest.fixture(scope="module")
def net(tmp_path_factory):
    """box 1 (g12) and box 2 (g13), each on a network with the gate and the relay, which run as nobody."""
    folder = tmp_path_factory.mktemp("net")
    os.chmod(folder, 0o755)
    for parent in folder.parents:
        if parent != Path("/tmp"):
            os.chmod(parent, 0o755) if parent.owner() == "root" and str(parent).startswith("/tmp/") else None
    (folder / "status").mkdir(mode=0o777)
    os.chmod(folder / "status", 0o777)
    for box, goal, own in ((1, "g12", NET1[1]), (2, "g13", NET2[1])):
        (folder / "boxes" / str(box)).mkdir(parents=True)
        told = {"v": 1, "box": box, "time": 5, "address": f"{own}/25", "goal": goal, "running": 0}
        (folder / "boxes" / str(box) / "place.json").write_text(json.dumps(told))
    now = datetime.now(UTC).isoformat()
    settings = {"v": 2, "on": True, "home_open": True, "goals": {"g12": {"home_open": True}}, "blocked": []}
    (folder / "gate.json").write_text(json.dumps({**settings, "out_mb_hour": 100, "written": now}))
    (folder / "relay.json").write_text(json.dumps({"v": 2, "goals": {"g12": ["o/mine"], "g13": []}, "written": now}))
    inner, box1, box2, out = (Namespace() for _ in range(4))
    for device, peer, other in (("in1", "box0", box1), ("in2", "box0", box2), ("out", "box0", out)):
        inner.do(MINE + f"t.veth({device!r}, {peer!r}, {other.proc.pid})")
    for device, own in (("in1", NET1[0]), ("in2", NET2[0]), ("out", "203.0.113.2")):
        inner.do(MINE + f"t.address({device!r}, {own!r}, t.MASK)")
    inner.do(MINE + "t.default_route('203.0.113.3')")
    box1.do(MINE + f"t.address('box0', {NET1[1]!r}, t.MASK)")
    box2.do(MINE + f"t.address('box0', {NET2[1]!r}, t.MASK)")
    common = {"PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
    gate = inner.python(
        GATE, user=65534, env={
            **common, "GATE_HOME": "192.0.2.0/24", "GATE_SERVER": "192.0.2.2", "GATE_CANARY": "22",
            "GATE_CONF": str(folder / "gate.json"), "GATE_BOXES": str(folder / "boxes"),
            "GATE_STATUS": str(folder / "status" / "gate.json"), "GATE_LOG": str(folder / "status" / "gate.log"),
        },
    )  # fmt: skip
    relay = inner.python(
        RELAY, user=65534, env={
            **common, "RELAY_HOST": "code.example", "RELAY_CANARY": "22",
            "RELAY_LIST": str(folder / "relay.json"), "RELAY_BOXES": str(folder / "boxes"),
            "RELAY_STATUS": str(folder / "status" / "relay.json"), "RELAY_LOG": str(folder / "status" / "relay.log"),
        },
    )  # fmt: skip

    def ask(box, how, target, port, source="0.0.0.0"):
        return (box1 if box == 1 else box2).do(ASK, how, target, str(port), source, user=G12 if box == 1 else G13)

    try:
        end = time.monotonic() + 30
        while ask(1, "plain", NET1[0], 3128) == "no connection" or ask(1, "plain", NET1[0], 8080) == "no connection":
            assert time.monotonic() < end and gate.poll() is None and relay.poll() is None, (gate.poll(), relay.poll())
            time.sleep(0.2)
        yield ask
    finally:
        for proc in (gate, relay, *(n.proc for n in (inner, box1, box2, out))):
            proc.kill()
            proc.communicate()


# What each says to the box of g12 and to the box of g13: the gate knows no goal g13, the relay no repository for it.
OWN = {3128: ("private", "no_goal"), 8080: ("not_configured", "302")}


@pytest.mark.parametrize("port", OWN)
def test_each_box_is_known_by_its_network(net, port):
    assert net(1, "plain", NET1[0], port) == OWN[port][0]
    assert net(2, "plain", NET2[0], port) == OWN[port][1]
    assert net(2, "device", NET2[0], port) == OWN[port][1]


@pytest.mark.parametrize("port", OWN)
@pytest.mark.parametrize("how", ["plain", "device"])
def test_the_address_on_the_other_network_takes_no_connection(net, port, how):
    """Also when the socket is bound to its device, for which the kernel takes any address to be on the link."""
    assert net(2, how, NET1[0], port) == "no connection"
    assert net(1, how, NET2[0], port) == "no connection"


@pytest.mark.parametrize("port", OWN)
def test_the_other_boxs_address_as_source_gets_no_answer(net, port):
    for target in (NET2[0], NET1[0]):
        assert net(2, "freebind", target, port, NET1[1]) == "no connection"
