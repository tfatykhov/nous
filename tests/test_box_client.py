"""F125: the app's client of the separate box, its frames, and what the package may not hold."""

import ast
import asyncio
import json
import os
import shutil
import struct
import sys
import tempfile
from pathlib import Path

import pytest

from nous.box import client as box_client
from nous.box import protocol
from nous.box.client import BoxClient, BoxDown, BoxLost, BoxRefused
from tests.box_server_runner import load

ROOT = Path(__file__).resolve().parents[1]
linux = pytest.mark.skipif(sys.platform != "linux", reason="a unix socket")
GOAL, ID = "g12", "3f0c2f4e-0000-4000-8000-000000000001"
STREAM = {"head": "", "tail": "", "dropped": 0}
RAN = {"v": 2, "exit": 0, "ended": None, "out": {"head": "hi\n", "tail": "", "dropped": 0}, "err": STREAM}


def framed(obj) -> bytes:
    return protocol.frame(obj if isinstance(obj, bytes) else json.dumps(obj).encode())


# ---- what the package may not hold ------------------------------------------------------------------------------

ALLOWED_IMPORTS = set(
    (
        "__future__ asyncio collections.abc dataclasses hashlib json nous nous.box nous.box.client re "
        "struct time typing"
    ).split()
)
ALLOWED_ASYNCIO = set(
    (
        "FIRST_COMPLETED IncompleteReadError Lock StreamReader create_task ensure_future gather open_unix_connection "
        "sleep timeout wait wait_for"
    ).split()
)


def imports_of(tree: ast.AST) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            found.add("." * node.level + (node.module or ""))
    return found


def test_nothing_in_the_package_can_start_a_process():
    files = sorted((ROOT / "nous" / "box").rglob("*.py"))
    assert [f.name for f in files] == ["__init__.py", "client.py", "places.py", "protocol.py"]
    for file in files:
        tree = ast.parse(file.read_text(encoding="utf-8"))
        assert imports_of(tree) <= ALLOWED_IMPORTS, file.name
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "asyncio":
                assert node.attr in ALLOWED_ASYNCIO, file.name
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"__import__", "eval", "exec", "compile", "open", "getattr"}, file.name


def test_only_the_tools_import_the_box_and_services_use_only_http_validation():
    validators = {
        "command_relay.py": {"relay_content_type", "relay_get_path"},
        "service_credentials.py": {"relay_http_method"},
    }
    for file in sorted((ROOT / "nous").rglob("*.py")):
        if file.parent != ROOT / "nous" / "box" and file != ROOT / "nous" / "api" / "box_tools.py":
            tree = ast.parse(file.read_text("utf-8"))
            if file.parent == ROOT / "nous" / "integrations" and file.name in validators:
                imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "nous.box.protocol"]
                assert len(imports) == 1 and {a.name for a in imports[0].names} == validators[file.name]
                tree.body.remove(imports[0])
            assert not any("box" in name.split(".") for name in imports_of(tree)), file


def test_the_server_stands_alone():
    tree = ast.parse((ROOT / "box" / "server.py").read_text(encoding="utf-8"))
    names = {name.split(".")[0] for name in imports_of(tree)}
    assert names <= set(sys.stdlib_module_names)


# ---- both sides say the same ------------------------------------------------------------------------------------


def server():
    return load() if sys.platform == "linux" else pytest.skip("the server loads on Linux only")


def test_the_two_sides_have_the_same_numbers():
    s = server()
    for name in (
        "VERSION", "MAX_REQUEST", "MAX_COMMAND", "MAX_KEEP", "MAX_SERVICE", "KEEP_PIECE", "MAX_SECONDS", "MAX_COMMANDS",
    ):
        assert getattr(s, name) == getattr(protocol, name), name
    assert protocol.STREAM_MAX == s.HEAD + s.TAIL
    text = (ROOT / "box" / "server.py").read_text(encoding="utf-8")
    for word in protocol.REFUSALS | protocol.ENDED:
        assert f'"{word}"' in text, word


def test_the_server_reads_the_clients_requests():
    s = server()
    limits = protocol.Limits(commands=2, floor_mb=3, work_floor_mb=4)
    run = protocol.run_request(goal=GOAL, task=1, command="echo é", cwd=".", timeout=5, limits=limits)
    assert s.parse(run[4:])["limits"] == {"commands": 2, "floor_mb": 3, "work_floor_mb": 4}
    assert s.parse(protocol.keep_request(goal=GOAL, task=1, path="a")[4:])["op"] == "keep"
    assert s.parse(protocol.health_request()[4:])["op"] == "health"
    assert s.parse(protocol.hold_request(goal=GOAL, goal_id=ID)[4:])["id"] == ID


def test_the_largest_answer_of_a_command_fits_its_frame():
    s = server()
    kept = s.Kept()
    kept.add(b"\x01" * 200_000)
    answer = s.frame({"v": 2, "exit": 0, "ended": None, "out": kept.out(), "err": kept.out()})
    assert len(answer) - 4 <= protocol.MAX_ANSWER
    assert protocol.read_run(answer[4:]).out.dropped == 100_000


@pytest.mark.parametrize(
    "command", ["x" * 131_072, chr(0xE9) * 65_536, chr(0xD800)], ids=["bytes", "characters", "half"]
)
def test_a_command_that_cannot_run_is_not_sent(command):
    told = {"goal": GOAL, "task": 1, "cwd": ".", "timeout": 5, "limits": protocol.Limits()}
    with pytest.raises(ValueError):
        protocol.run_request(command=command, **told)
    with pytest.raises(ValueError):
        protocol.run_request(command="true", **{**told, "cwd": chr(0xD800)})
    with pytest.raises(ValueError):
        protocol.keep_request(goal=GOAL, task=1, path=chr(0xD800))


def test_the_longest_command_fits_its_frame():
    s = server()
    for command in ("x" * 131_071, chr(1) * 131_071, chr(0xE9) * 65_535, chr(0x10000) * 32_767):
        sent = protocol.run_request(goal=GOAL, task=1, command=command, cwd=".", timeout=5, limits=protocol.Limits())
        assert s.parse(sent[4:])["command"] == command


# ---- an answer is data ------------------------------------------------------------------------------------------

WRONG = [
    b"not json",
    b"[]",
    b"\xff\xfe",
    b"[" * 100_000,
    json.dumps({**RAN, "more": 1}).encode(),
    json.dumps({**RAN, "v": 1}).encode(),
    json.dumps({**RAN, "exit": "0"}).encode(),
    json.dumps({**RAN, "exit": True}).encode(),
    json.dumps({**RAN, "exit": None}).encode(),
    json.dumps({**RAN, "ended": "timeout"}).encode(),
    json.dumps({**RAN, "exit": None, "ended": "done"}).encode(),
    json.dumps({**RAN, "out": {"head": "x", "tail": ""}}).encode(),
    json.dumps({**RAN, "out": {**STREAM, "head": ["x"]}}).encode(),
    json.dumps({**RAN, "out": {**STREAM, "head": "x" * 100_001}}).encode(),
    json.dumps({**RAN, "out": {**STREAM, "dropped": -1}}).encode(),
    json.dumps({"v": 2, "refused": "other"}).encode(),
    json.dumps({"v": 2, "refused": ["busy"]}).encode(),
    json.dumps({"v": 2, "refused": "busy", "exit": 0}).encode(),
    json.dumps({"v": 2, "refused": "closed", "why": "x"}).encode(),
    json.dumps({"v": 2, "refused": "closed", "why": ["x"] * 17}).encode(),
]


@pytest.mark.parametrize("data", WRONG, ids=lambda d: d[:50].decode("latin1"))
def test_an_answer_with_anything_else_in_it_is_no_answer(data):
    with pytest.raises(protocol.ProtocolError):
        protocol.read_run(data)


def test_answers_are_read():
    r = protocol.read_run(json.dumps(RAN).encode())
    assert (r.exit, r.ended, r.out.head) == (0, None, "hi\n")
    assert protocol.read_run(json.dumps({**RAN, "exit": None, "ended": "timeout"}).encode()).ended == "timeout"
    assert protocol.read_run(b'{"v": 2, "refused": "closed", "why": ["gate"]}') == protocol.Refused("closed", ("gate",))
    health = protocol.read_health(b'{"v": 2, "open": false, "why": ["work"], "goal": "", "commands": 2, "idle": 7}')
    assert (health.commands, health.idle) == (2, 7)
    assert protocol.read_hold(b'{"v": 2, "goal": "g12"}', "g12") is None
    assert protocol.read_hold(b'{"v": 2, "refused": "taken"}', "g12") == protocol.Refused("taken")
    for other in (b'{"v": 2, "goal": "g13"}', b'{"v": 2}', b'{"v": 2, "goal": "g12", "x": 1}'):
        with pytest.raises(protocol.ProtocolError):
            protocol.read_hold(other, "g12")
    with pytest.raises(protocol.ProtocolError):
        protocol.read_health(b'{"v": 2, "open": 1, "why": [], "goal": "", "commands": 2, "idle": 7}')
    for size in (-1, protocol.MAX_KEEP + 1):
        with pytest.raises(protocol.ProtocolError):
            protocol.read_keep(json.dumps({"v": 2, "size": size}).encode())


def test_a_lone_surrogate_does_not_come_through():
    r = protocol.read_run(json.dumps({**RAN, "out": {**STREAM, "head": "a\ud800b"}}).encode())
    r.out.head.encode("utf-8")


# ---- the client -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["PUT", "PATCH", "OPTIONS", "PROPFIND", "X-READ2"])
def test_explicit_relay_frames_keep_method_size_and_media(method):
    content_type = 'application/octet-stream; profile="sample data"'
    frame = b"M" + json.dumps(dict(v=2, path="/a?q=v", method=method, size=2, content_type=content_type)).encode()
    for methods in [(method,), ("*",)]:
        assert protocol.read_relay_request(frame, methods=methods) == ("/a?q=v", 2, method, content_type)
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(frame)


@pytest.mark.parametrize(("methods", "fields"), [
    (["PATCH"], {"method": "POST"}), (["*"], {"method": "CONNECT"}), (["*"], {"method": "TRACK"}),
    (["*"], {"method": "TRACE"}), (["*"], {"method": "get"}), (["*"], {"method": "X READ"}),
    (["*"], {"size": protocol.MAX_REQUEST + 1}), (["*"], {"method": "GET", "size": 1}),
    (["*"], {"method": "HEAD", "size": 1}), (["*"], {"path": "//other.example/"}),
    (["*"], {"content_type": "text/plain\r\nX-Api-Key: invalid"}), (["*"], {"content_type": "x/" + "z" * 255}),
    (["*"], {"content_type": "bad type"}), (["*"], {"headers": {"X-Api-Key": "invalid"}}),
])
def test_method_aware_frame_rejects_malformed_metadata_and_ungranted_operations(methods, fields):
    metadata = {"v": 2, "method": "PUT", "path": "/data", "size": 0, "content_type": None, **fields}
    frame = b"M" + json.dumps(metadata).encode()
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(frame, methods=methods)


@pytest.mark.parametrize("marker", [b"G", b"R"])
def test_method_aware_relay_rejects_legacy_frames(marker):
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(marker + b'{"v":2,"path":"/a","size":2}', methods=("*",))


@pytest.mark.parametrize("methods", [["*","GET"], ["CONNECT"], ["get"], ["PUT","PUT"], [1], "GET", []])
def test_box_rejects_invalid_method_grant_lists(methods):
    s = server()
    request = protocol.run_request(
        goal=GOAL, task=1, command="true", cwd=".", timeout=2, limits=protocol.Limits(),
        relay={"id": ID, "key_env": "SDK_API_KEY", "base_env": "SDK_BASE_URL", "auth_header": "X-Api-Key",
               "methods": methods},
    )
    with pytest.raises(s.BadRequest):
        s.parse(request[4:])


@pytest.mark.parametrize(
    "path", ["https://other.com/a", "//other", "/a/../b", "/foo%2fbar", "/v1#frag", "/test?\r\na=b", "/a\\b", "/./a"]
)
def test_untrusted_relay_frame_cannot_select_another_destination(path):
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(b"R" + json.dumps({"v": 2, "size": 2, "path": path}).encode())


@pytest.mark.parametrize(
    "path",
    [
        "https://other",
        "//other",
        "/%2fother",
        "/x/..%2fy",
        "/%2e%2e/x",
        "/x#f",
        "/x?z=%0a",
        "/x?z=%5c",
        "/x\\y",
        "/x%zz",
        "/x\r\n",
        "/x\u200b",
    ],
)
def test_get_frame_origin_checked_on_both_sides(path):
    assert not server().relay_get_path(path)
    assert not protocol.relay_get_path(path)
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(b"G" + json.dumps({"v": 2, "size": 0, "path": path}).encode(), allow_get=True)


def test_get_frame_requires_opt_in_and_empty_body():
    target = "/v1/operation%20name?id=a%2Fb%3D&fields=status"

    def frame(size):
        return b"G" + json.dumps({"v": 2, "size": size, "path": target}).encode()

    assert protocol.relay_get_path(target) and server().relay_get_path(target)
    assert protocol.read_relay_request(frame(0), allow_get=True) == (target, 0)
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(frame(0))
    with pytest.raises(protocol.ProtocolError):
        protocol.read_relay_request(frame(1), allow_get=True)


@pytest.mark.parametrize(
    "args",
    [
        (301, "application/json", b"redirect"),
        (200, "text/plain\r\nx:y", b""),
        (200, "application/json", b"a" * (protocol.MAX_SERVICE + 1)),
    ],
    ids=["redirect", "headers", "size"],
)
def test_untrusted_relay_reply_bounds_and_headers(args):
    with pytest.raises(protocol.ProtocolError):
        protocol.relay_reply(*args)


class Fake:
    """A server on a unix socket that answers a connection with ``reply`` and then closes, or waits."""

    def __init__(self, reply: bytes = b"", wait: bool = False):
        self.dir = tempfile.mkdtemp(prefix="box", dir="/tmp")
        self.path = os.path.join(self.dir, "s")
        self.reply, self.wait = reply, wait
        self.requests: list[bytes] = []
        self.closed = asyncio.Event()

    async def __aenter__(self):
        self.server = await asyncio.start_unix_server(self._one, self.path)
        return self

    async def _one(self, reader, writer):
        size = struct.unpack(">I", await reader.readexactly(4))[0]
        self.requests.append(await reader.readexactly(size))
        writer.write(self.reply)
        try:
            await writer.drain()
            if self.wait:
                await reader.read(1)
        except OSError:
            pass
        self.closed.set()
        writer.close()

    async def __aexit__(self, *exc):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


async def run(path, **kw):
    return await BoxClient(path).run("echo hi", goal=GOAL, task=1, **{"timeout": 5, **kw})


@linux
async def test_a_result_comes_back():
    async with Fake(framed(RAN)) as fake:
        assert (await run(fake.path)).out.head == "hi\n"
    sent = json.loads(fake.requests[0])
    assert sent["command"] == "echo hi" and sent["limits"]["floor_mb"] == protocol.Limits().floor_mb


async def test_a_request_that_cannot_be_sent_is_a_refusal():
    for command in ("x" * 131_072, chr(0xD800)):
        with pytest.raises(BoxRefused) as caught:
            await BoxClient("/nonexistent").run(command, goal=GOAL, task=1, timeout=5)
        assert caught.value.code == "bad_request"
    with pytest.raises(BoxRefused):
        await BoxClient("/nonexistent").keep(chr(0xD800), goal=GOAL, task=1)


@linux
async def test_no_server_means_nothing_was_run(tmp_path):
    with pytest.raises(BoxDown):
        await run(str(tmp_path / "none"))
    with pytest.raises(BoxDown):
        await BoxClient(str(tmp_path / "none")).keep("a", goal=GOAL, task=1)


@linux
async def test_a_refusal_means_nothing_was_run():
    async with Fake(framed({"v": 2, "refused": "closed", "why": ["canary"]})) as fake:
        with pytest.raises(BoxRefused) as caught:
            await run(fake.path)
    assert (caught.value.code, caught.value.why) == ("closed", ("canary",))


@linux
async def test_a_busy_server_is_asked_again_for_a_moment(monkeypatch):
    monkeypatch.setattr(box_client, "BUSY_SECONDS", 0.01)
    async with Fake(framed({"v": 2, "refused": "busy"})) as fake:
        with pytest.raises(BoxRefused) as caught:
            await run(fake.path)
        assert caught.value.code == "busy" and len(fake.requests) == box_client.BUSY_TRIES + 1
    async with Fake(framed({"v": 2, "refused": "busy"})) as fake:
        call = asyncio.create_task(run(fake.path))
        while not fake.requests:
            await asyncio.sleep(0.001)
        fake.reply = framed(RAN)
        assert (await call).exit == 0
    async with Fake(framed({"v": 2, "refused": "disk"})) as fake:
        with pytest.raises(BoxRefused):
            await run(fake.path)
        assert len(fake.requests) == 1


@linux
@pytest.mark.parametrize(
    "reply",
    [
        b"",
        b"\0\0",
        framed(RAN)[:-3],
        framed(b"{}"),
        struct.pack(">I", protocol.MAX_ANSWER + 1) + b"x" * 1000,
        framed({"v": 2, "refused": "lost"}),
    ],
    ids=["nothing", "half a length", "half a frame", "other keys", "too large", "lost"],
)
async def test_anything_but_a_whole_answer_means_the_outcome_is_not_known(reply):
    async with Fake(reply) as fake:
        with pytest.raises(BoxLost):
            await run(fake.path)


@linux
async def test_a_server_that_says_nothing_is_not_waited_for_for_ever(monkeypatch):
    monkeypatch.setattr(box_client, "GRACE_SECONDS", 0.1)
    async with Fake(wait=True) as fake:
        with pytest.raises(BoxLost) as caught:
            await asyncio.wait_for(run(fake.path, timeout=0), 10)
        await asyncio.wait_for(fake.closed.wait(), 5)
        assert caught.tb is not None  # held until here, so the call's own close is what ended the connection


@linux
async def test_a_cancelled_call_closes_its_connection():
    async with Fake(wait=True) as fake:
        call = asyncio.create_task(run(fake.path))
        while not fake.requests:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert not fake.closed.is_set()  # the sending side stays open: closing it would end the command
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await asyncio.wait_for(fake.closed.wait(), 5)


@linux
async def test_a_kept_file_comes_in_pieces(tmp_path):
    data = os.urandom(16_800_000)
    pieces = b"".join(framed(data[i : i + protocol.KEEP_PIECE]) for i in range(0, len(data), protocol.KEEP_PIECE))
    async with Fake(framed({"v": 2, "size": len(data)}) + pieces) as fake:
        with (tmp_path / "media").open("wb") as sink:
            assert await BoxClient(fake.path).keep("a", goal=GOAL, task=1, sink=sink) == len(data)
        assert (tmp_path / "media").read_bytes() == data


@linux
@pytest.mark.parametrize(
    "reply",
    [
        framed({"v": 2, "size": protocol.MAX_KEEP + 1}),
        framed({"v": 2, "size": 4}) + framed(b"ab"),
        framed({"v": 2, "size": 4}) + framed(b"abcde"),
        framed({"v": 2, "size": 4}) + framed(b""),
    ],
    ids=["too large", "short", "long", "empty piece"],
)
async def test_a_kept_file_of_another_size_is_not_taken(reply):
    async with Fake(reply) as fake:
        with pytest.raises(BoxLost):
            await BoxClient(fake.path).keep("a", goal=GOAL, task=1)


@linux
async def test_the_client_and_the_server_together():
    from tests.test_box_server import Box

    root, work = tempfile.mkdtemp(prefix="box", dir="/tmp"), tempfile.mkdtemp(prefix="box", dir="/dev/shm")
    box = Box(root, work)
    try:
        await asyncio.to_thread(box.start)
        client = BoxClient(box.sock)
        limits = protocol.Limits(commands=2, floor_mb=0, work_floor_mb=0)
        r = await client.run("echo kept > f; echo done; exit 4", goal=GOAL, task=2, timeout=10, limits=limits)
        assert (r.exit, r.out.head) == (4, "done\n")
        assert await client.keep("f", goal=GOAL, task=2) == b"kept\n"
        assert (await client.health()).goal == GOAL
        with pytest.raises(BoxRefused) as caught:
            await client.run("true", goal=GOAL, task=2, timeout=10, limits=protocol.Limits(floor_mb=1 << 24))
        assert caught.value.code == "disk"
        with pytest.raises(BoxRefused) as caught:
            await client.run("true", goal="g13", task=2, timeout=10, limits=limits)
        assert caught.value.code == "wrong_goal"
        call = asyncio.create_task(client.run("sleep 60", goal=GOAL, task=2, timeout=60, limits=limits))
        await asyncio.sleep(1)
        await asyncio.to_thread(box.end)  # the box went away while the command ran
        with pytest.raises(BoxLost):
            await asyncio.wait_for(call, 10)
        with pytest.raises(BoxDown):
            await client.health()
    finally:
        box.end()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)
