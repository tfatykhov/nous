"""The relay (box/relay.py): what it forwards, what it refuses, its limits, its checks, its log and its status file.

The relay runs as a plain process (tests/box_relay_runner.py) between real git and a stand-in code host: TLS with a
throwaway certificate in front of ``git http-backend``. The key is made up. A small CONNECT proxy stands for the
sandbox's web proxy. Every address is from a documentation range, every name under ``example``.
"""

import ast
import base64
import http.client
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
RELAY_PY = ROOT / "box" / "relay.py"
sys.path.insert(0, str(ROOT / "tests"))
try:
    from box_relay_runner import load
finally:
    sys.path.pop(0)

relay = load()

KEY = "madeup_0123456789_abcdefghij_ABCDEFGHIJ"
BASIC = base64.b64encode(f"x-access-token:{KEY}".encode()).decode()
SECRETS = (KEY.encode(), BASIC.encode())
HOST = "code.example"
TOOLS = all(shutil.which(t) for t in ("git", "openssl"))
linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not TOOLS, reason="runs the relay as a Linux process, with git and openssl"
)

A, B, Z = "a" * 40, "b" * 40, "0" * 40
OURS = "refs/heads/nous-box/x"
CAPS = "\0 report-status-v2 side-band-64k object-format=sha1 agent=git/2.47.3"


def pkt(line: str | bytes) -> bytes:
    line = line.encode() if isinstance(line, str) else line
    return b"%04x" % (len(line) + 4) + line


def change(old=Z, new=B, ref=OURS, caps=CAPS) -> bytes:
    return pkt(f"{old} {new} {ref}{caps}")


def body_of(raw: bytes, *, chunked=False):
    headers = Message()
    if chunked:
        headers["Transfer-Encoding"] = "chunked"
    else:
        headers["Content-Length"] = str(len(raw))
    return relay.Body(io.BufferedReader(io.BytesIO(raw)), headers)


def push_code(raw: bytes) -> str | list[str]:
    try:
        return relay.read_push(body_of(raw))[1]
    except relay.Refused as e:
        return e.code


# -- the list of changes of a push --

PUSHES = {
    "creation": (change() + b"0000PACKx", ["nous-box/x"]),
    "creation without capabilities after the NUL": (change(caps="\0") + b"0000PACKx", ["nous-box/x"]),
    "two creations": (
        change() + change(ref=OURS + "2", caps="") + b"0000PACK",
        ["nous-box/x", "nous-box/x2"],
    ),
    "folders in the name": (change(ref=OURS + "/y/z_1.2-3") + b"0000PACK", ["nous-box/x/y/z_1.2-3"]),
    "shallow first": (pkt(f"shallow {A}") + pkt(f"shallow {B}\n") + change() + b"0000PACK", ["nous-box/x"]),
    "sha256": (
        change("0" * 64, "b" * 64, caps="\0 report-status object-format=sha256") + b"0000PACK",
        ["nous-box/x"],
    ),
    "sha256 shallow": (
        pkt("shallow " + "a" * 64) + change("0" * 64, "b" * 64, caps="\0 object-format=sha256") + b"0000PACK",
        ["nous-box/x"],
    ),
    "a line end": (change(caps=CAPS + "\n") + b"0000PACK", ["nous-box/x"]),
    "git's empty request": (b"0000", []),
    "update": (change(old=A) + b"0000PACK", "push_update"),
    "old id nearly zeros": (change(old="0" * 39 + "1") + b"0000PACK", "push_update"),
    "second one updates": (change() + change(old=A, ref=OURS + "2", caps="") + b"0000PACK", "push_update"),
    "deletion": (change(old=A, new=Z) + b"0000", "push_delete"),
    "zeros to zeros": (change(new=Z) + b"0000PACK", "push_delete"),
    "main": (change(ref="refs/heads/main") + b"0000PACK", "push_branch"),
    "second one is main": (change() + change(ref="refs/heads/main", caps="") + b"0000PACK", "push_branch"),
    "a tag": (change(ref="refs/tags/nous-box/x") + b"0000PACK", "push_branch"),
    "another prefix": (change(ref="refs/heads/nous-boxes/x") + b"0000PACK", "push_branch"),
    "upper case prefix": (change(ref="refs/heads/Nous-Box/x") + b"0000PACK", "push_branch"),
    "only the prefix": (change(ref="refs/heads/nous-box/") + b"0000PACK", "push_branch"),
    "the prefix without slash": (change(ref="refs/heads/nous-box") + b"0000PACK", "push_branch"),
    "dots": (change(ref="refs/heads/nous-box/../main") + b"0000PACK", "push_branch"),
    "dots inside": (change(ref=OURS + "..y") + b"0000PACK", "push_branch"),
    "ends in a dot": (change(ref=OURS + ".") + b"0000PACK", "push_branch"),
    "ends in .lock": (change(ref=OURS + ".lock") + b"0000PACK", "push_branch"),
    "a folder ends in .lock": (change(ref=OURS + ".lock/y") + b"0000PACK", "push_branch"),
    "a folder ends in a dot": (change(ref=OURS + "./y") + b"0000PACK", "push_branch"),
    "begins with a dot": (change(ref="refs/heads/nous-box/.x") + b"0000PACK", "push_branch"),
    "begins with a dash": (change(ref="refs/heads/nous-box/-x") + b"0000PACK", "push_branch"),
    "a folder begins with a dot": (change(ref=OURS + "/.y") + b"0000PACK", "push_branch"),
    "empty folder": (change(ref=OURS + "//y") + b"0000PACK", "push_branch"),
    "ends in a slash": (change(ref=OURS + "/") + b"0000PACK", "push_branch"),
    "at and brace": (change(ref=OURS + "@{1}") + b"0000PACK", "push_branch"),
    "colon": (change(ref=OURS + ":refs/heads/main") + b"0000PACK", "push_branch"),
    "longest name": (change(ref=OURS + "y" * (200 - len(OURS))) + b"0000PACK", ["nous-box/x" + "y" * 179]),
    "name too long": (change(ref=OURS + "y" * (201 - len(OURS))) + b"0000PACK", "push_branch"),
    "not ascii": (pkt(f"{Z} {B} {OURS}é{CAPS}".encode()) + b"0000PACK", "push_list"),
    "a space in the name": (change(ref=OURS + " y") + b"0000PACK", "push_list"),
    "a newline in the name": (change(ref=OURS + "\nrefs/heads/main", caps="") + b"0000PACK", "push_list"),
    "a newline in the capabilities": (change(caps="\0 atomic\nx") + b"0000PACK", "push_list"),
    "two line ends": (change(caps=CAPS + "\n\n") + b"0000PACK", "push_list"),
    "push options": (
        change(caps="\0 report-status push-options") + b"0000" + pkt("x=y") + b"0000PACK",
        "push_capability",
    ),
    "push options announced alone": (change(caps="\0 push-options") + b"0000PACK", "push_capability"),
    "unknown capability": (change(caps="\0 atomic newer-than-this") + b"0000PACK", "push_capability"),
    "a longer capability": (change(caps="\0 atomic=push-options") + b"0000PACK", "push_capability"),
    "certificate capability": (change(caps="\0 push-cert=1") + b"0000PACK", "push_capability"),
    "certificate": (pkt("push-cert\0 atomic") + pkt("certificate version 0.1") + b"0000PACK", "push_list"),
    "two formats": (change(caps="\0 object-format=sha1 object-format=sha256") + b"0000PACK", "push_capability"),
    "list without announced options after it": (change() + b"0000" + pkt("x=y") + b"0000PACK", "push_list"),
    "a second list": (change() + b"0000" + change(ref="refs/heads/main") + b"0000PACK", "push_list"),
    "no pack": (change() + b"0000", "push_list"),
    "a short pack": (change() + b"0000PAC", "push_list"),
    "no capabilities on the first": (change(caps="") + b"0000PACK", "push_list"),
    "capabilities on the second": (change() + change(ref=OURS + "2") + b"0000PACK", "push_list"),
    "the same branch twice": (change() + change(caps="") + b"0000PACK", "push_list"),
    "shallow after a change": (change() + pkt(f"shallow {A}") + b"0000PACK", "push_list"),
    "shallow alone": (pkt(f"shallow {A}") + b"0000", "push_list"),
    "shallow alone with a pack": (pkt(f"shallow {A}") + b"0000PACK", "push_list"),
    "shallow of another length": (pkt(f"shallow {A}a") + change() + b"0000PACK", "push_list"),
    "flush, then a list": (b"0000" + change(ref="refs/heads/main") + b"0000PACK", "push_list"),
    "flush, then a pack": (b"0000PACK", "push_list"),
    "long ids without the format": (change("0" * 64, "b" * 64) + b"0000PACK", "push_list"),
    "short ids with the long format": (change(caps="\0 object-format=sha256") + b"0000PACK", "push_list"),
    "mixed id lengths": (change(new="b" * 64) + b"0000PACK", "push_list"),
    "ids of another length on the second": (
        change() + change("0" * 64, "b" * 64, OURS + "2", "") + b"0000PACK",
        "push_list",
    ),
    "41 zeros": (change(old="0" * 41) + b"0000PACK", "push_list"),
    "upper case id": (change(new="B" * 40) + b"0000PACK", "push_list"),
    "two spaces": (pkt(f"{Z}  {B} {OURS}{CAPS}") + b"0000PACK", "push_list"),
    "no end": (change(), "push_list"),
    "cut": (change()[:-5], "push_list"),
    "cut length": (b"00", "push_list"),
    "empty": (b"", "push_list"),
    "length 1": (b"0001" + change() + b"0000PACK", "push_list"),
    "length 2": (b"0002" + change() + b"0000PACK", "push_list"),
    "length 3": (b"0003" + change() + b"0000PACK", "push_list"),
    "empty line": (b"0004" + change() + b"0000PACK", "push_list"),
    "plus sign": (b"+0" + change()[2:] + b"0000PACK", "push_list"),
    "underscore": (b"0_" + change()[2:] + b"0000PACK", "push_list"),
    "space": (b" 0" + change()[2:] + b"0000PACK", "push_list"),
    "0x": (b"0x7f" + b"q" * 200, "push_list"),
    "upper case length": (change(caps=CAPS + "x" * 64).replace(b"00", b"00", 1).upper()[:4] + b"q" * 300, "push_list"),
}


@pytest.mark.parametrize("name", PUSHES)
def test_the_list_of_changes(name):
    raw, expected = PUSHES[name]
    assert push_code(raw) == expected


@pytest.mark.parametrize("size", [1, 2, 3])
def test_a_length_below_four_is_refused_wherever_the_pieces_end(size):
    extra = 4 - size
    line = change()[4:]
    first, second = b"%04x" % size + line + b"0000"[:extra], b"0000"[extra:] + b"PACK"
    framed = b"".join(b"%x\r\n%b\r\n" % (len(x), x) for x in (first, second)) + b"0\r\n\r\n"
    with pytest.raises(relay.Refused, match="push_list"):
        relay.read_push(body_of(framed, chunked=True))


def test_a_length_is_lower_case_hex():
    line = f"{Z} {B} {OURS}\0 agent=" + "x" * 60
    good = pkt(line)
    assert re.search(rb"[a-f]", good[:4])
    assert push_code(good + b"0000PACK") == ["nous-box/x"]
    assert push_code(good[:4].upper() + good[4:] + b"0000PACK") == "push_list"


def test_at_most_32_changes_and_64_kb_of_them():
    def many(n):
        return b"".join(change(ref=f"{OURS}{i}", caps=CAPS if i == 0 else "") for i in range(n)) + b"0000PACK"

    assert len(push_code(many(32))) == 32
    assert push_code(many(33)) == "push_list"
    shallow = pkt(f"shallow {A}")
    assert push_code(shallow * 1200 + change() + b"0000PACK") == ["nous-box/x"]
    assert push_code(shallow * 1300 + change() + b"0000PACK") == "push_list"


@pytest.mark.parametrize("size", [1, 3, 7, 1000])
def test_the_list_is_read_the_same_in_chunks_of_any_size(size):
    raw = pkt(f"shallow {A}") + change() + change(ref=OURS + "2", caps="") + b"0000PACK" + b"p" * 3000
    framed = b"".join(b"%x\r\n%b\r\n" % (len(raw[i : i + size]), raw[i : i + size]) for i in range(0, len(raw), size))
    body = body_of(framed + b"0\r\n\r\n", chunked=True)
    sent, branches = relay.read_push(body)
    assert branches == ["nous-box/x", "nous-box/x2"]
    assert sent + b"".join(body.rest()) == raw  # what goes on is what came in


GOAL_PUSHES = {
    "an update of its own": (change(old=A, ref="refs/heads/nous-box/g12/x"), ["nous-box/g12/x"]),
    "an update deeper down": (change(old=A, ref="refs/heads/nous-box/g12/a/b"), ["nous-box/g12/a/b"]),
    "a creation of its own": (change(ref="refs/heads/nous-box/g12/x"), ["nous-box/g12/x"]),
    "a creation of another goal's": (change(ref="refs/heads/nous-box/g7/x"), "push_branch"),
    "a creation of its own in capitals": (change(ref="refs/heads/nous-box/G12/x"), "push_branch"),
    "a creation of its own with a zero": (change(ref="refs/heads/nous-box/g012/x"), "push_branch"),
    "a creation of a goal whose name it begins": (change(ref="refs/heads/nous-box/g1/x"), "push_branch"),
    "a creation of its goal's name alone": (change(ref="refs/heads/nous-box/g12"), "push_branch"),
    "a creation of another's name alone": (change(ref="refs/heads/nous-box/G7"), "push_branch"),
    "a creation that only looks like a goal": (change(ref="refs/heads/nous-box/g12x/y"), ["nous-box/g12x/y"]),
    "a creation deeper with a goal's name": (change(ref="refs/heads/nous-box/x/g7"), ["nous-box/x/g7"]),
    "an update of another goal's": (change(old=A, ref="refs/heads/nous-box/g7/x"), "push_update"),
    "an update of a goal whose name it begins": (change(old=A, ref="refs/heads/nous-box/g1/x"), "push_update"),
    "an update of a plain one": (change(old=A), "push_update"),
    "an update of the goal's name alone": (change(old=A, ref="refs/heads/nous-box/g12"), "push_update"),
    "a deletion of its own": (change(new=Z, old=A, ref="refs/heads/nous-box/g12/x"), "push_delete"),
}


@pytest.mark.parametrize("name", GOAL_PUSHES)
def test_a_box_updates_only_the_branches_of_its_own_goal(name):
    raw, expected = GOAL_PUSHES[name]
    try:
        got = relay.read_push(body_of(raw + b"0000PACK"), "g12")[1]
    except relay.Refused as e:
        got = e.code
    assert got == expected


def test_a_box_with_no_goal_updates_nothing():
    assert push_code(change(old=A, ref="refs/heads/nous-box/g12/x") + b"0000PACK") == "push_update"
    assert push_code(change(ref="refs/heads/nous-box/g12/x") + b"0000PACK") == "push_branch"
    assert push_code(change(ref="refs/heads/nous-box/x") + b"0000PACK") == ["nous-box/x"]


# -- the framing of a request body --


def read_all(raw: bytes, *headers: tuple[str, str]):
    h = Message()
    for k, v in headers:
        h[k] = v
    try:
        return b"".join(relay.Body(io.BufferedReader(io.BytesIO(raw)), h).rest())
    except relay.Refused as e:
        return e.code


CHUNKED = ("Transfer-Encoding", "chunked")


@pytest.mark.parametrize(
    ("raw", "headers", "expected"),
    [
        (b"hello", [("Content-Length", "5")], b"hello"),
        (b"hello+", [("Content-Length", "5")], b"hello"),
        (b"", [], b""),
        (b"3\r\nabc\r\nA\r\n0123456789\r\n0\r\n\r\n", [CHUNKED], b"abc0123456789"),
        (b"hell", [("Content-Length", "5")], "bad_request"),
        (b"hello", [("Content-Length", "+5")], "bad_request"),
        (b"hello", [("Content-Length", "-5")], "bad_request"),
        (b"hello", [("Content-Length", "5_0")], "bad_request"),
        (b"hello", [("Content-Length", "")], "bad_request"),
        (b"hello", [("Content-Length", "5"), ("Content-Length", "5")], "bad_request"),
        (b"5\r\nhello\r\n0\r\n\r\n", [("Content-Length", "5"), CHUNKED], "bad_request"),
        (b"5\r\nhello\r\n0\r\n\r\n", [CHUNKED, CHUNKED], "bad_request"),
        (b"5\r\nhello\r\n0\r\n\r\n", [("Transfer-Encoding", "gzip, chunked")], "bad_request"),
        (b"5\r\nhello\r\n0\r\n\r\n", [("Transfer-Encoding", "identity")], "bad_request"),
        (b"-5\r\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"+5\r\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b" 5\r\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"0x5\r\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"5;x=y\r\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"5\nhello\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"5\r\nhelloX\r\n0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"5\r\nhelloXX0\r\n\r\n", [CHUNKED], "bad_request"),
        (b"5\r\nhello\r\n", [CHUNKED], "bad_request"),
        (b"5\r\nhello\r\n0\r\n", [CHUNKED], "bad_request"),
        (b"0\r\nX-Trailer: y\r\n\r\n", [CHUNKED], "bad_request"),
        (b"\r\n", [CHUNKED], "bad_request"),
        (b"", [("Content-Length", str(200 * 2**20 + 1))], "too_large"),
        (b"%x\r\n" % (200 * 2**20 + 1), [CHUNKED], "too_large"),
        (b"1\r\nx\r\n%x\r\n" % (200 * 2**20), [CHUNKED], "too_large"),
    ],
)
def test_the_framing_of_a_body(raw, headers, expected):
    assert read_all(raw, *headers) == expected


# -- the list file --


def listing(**changes) -> dict:
    data = {"v": 2, "goals": {"g12": ["o/listed"], "g13": []}, "written": datetime.now(UTC).isoformat()}
    if "repositories" in changes:
        changes["goals"] = {"g12": changes.pop("repositories"), "g13": []}
    data.update(changes)
    return {k: v for k, v in data.items() if v is not ...}


def ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def row(**changes):
    return lambda: json.dumps(listing(**changes))


# Made when the test runs: they hold the time.
LISTS = {
    "one": (row(), "ok"),
    "empty": (row(repositories=[]), "ok"),
    "nearly ten minutes": (lambda: json.dumps(listing(written=ago(570))), "ok"),
    "over ten minutes": (lambda: json.dumps(listing(written=ago(630))), "old"),
    "slightly ahead": (lambda: json.dumps(listing(written=ago(-30))), "ok"),
    "ahead": (lambda: json.dumps(listing(written=ago(-120))), "broken"),
    "no zone": (row(written="2026-01-01T00:00:00"), "broken"),
    "a number as time": (row(written=5), "broken"),
    "a word as time": (row(written="soon"), "broken"),
    "another version": (row(v=1), "broken"),
    "true as version": (row(v=True), "broken"),
    "a float as version": (row(v=1.0), "broken"),
    "no version": (row(v=...), "broken"),
    "no goals": (row(goals=...), "broken"),
    "a list of goals": (row(goals=["g12"]), "broken"),
    "no goal": (row(goals={}), "ok"),
    "another goal's form": (row(goals={"g012": []}), "broken"),
    "1000 goals": (row(goals={f"g{n}": [] for n in range(1, 1001)}), "ok"),
    "1001 goals": (row(goals={f"g{n}": [] for n in range(1, 1002)}), "broken"),
    "no time": (row(written=...), "broken"),
    "one key more": (row(extra=1), "broken"),
    "a string": (row(repositories="o/listed"), "broken"),
    "an object": (row(repositories={"o/listed": 1}), "broken"),
    "a number": (row(repositories=[1]), "broken"),
    "one name is wrong": (row(repositories=["o/listed", "o"]), "broken"),
    "three parts": (row(repositories=["o/a/b"]), "broken"),
    "two dots": (row(repositories=["o/.."]), "broken"),
    "one dot": (row(repositories=["o/."]), "broken"),
    "dots first": (row(repositories=["../x"]), "broken"),
    "ends in .git": (row(repositories=["o/x.git"]), "broken"),
    "a space": (row(repositories=["o/x "]), "broken"),
    "a line end": (row(repositories=["o/x\n"]), "broken"),
    "a query": (row(repositories=["o/x?y"]), "broken"),
    "encoded": (row(repositories=["o/%2e%2e"]), "broken"),
    "200 rows": (row(repositories=[f"o/r{i}" for i in range(200)]), "ok"),
    "201 rows": (row(repositories=[f"o/r{i}" for i in range(201)]), "broken"),
    "two spellings of one repository": (row(repositories=["o/listed", "O/Listed"]), "broken"),
    "one repository twice": (row(repositories=["o/listed", "o/listed"]), "ok"),
    "an array": (lambda: json.dumps([listing()]), "broken"),
    "null": (lambda: "null", "broken"),
    "nothing": (lambda: "", "broken"),
    "cut": (lambda: "{", "broken"),
    "a key twice": (lambda: json.dumps(listing())[:-1] + ', "v": 2}', "broken"),
    "goals twice": (lambda: json.dumps(listing())[:-1] + ', "goals": {}}', "broken"),
    "a goal twice": (lambda: json.dumps(listing()).replace('"g13"', '"g12"'), "broken"),
    "too long": (lambda: json.dumps(listing()) + " " * (1 << 20), "broken"),
    "deep": (lambda: "[" * 60000, "broken"),
    "not utf-8": (lambda: "\xff\xfe", "broken"),
    "version 3": (row(v=3, merge={"g12": ["o/listed"]}), "ok"),
    "version 3, no goal may merge": (row(v=3, merge={}), "ok"),
    "version 3 without merge": (row(v=3), "broken"),
    "version 2 with merge": (row(merge={"g12": ["o/listed"]}), "broken"),
    "merge of a repository not listed": (row(v=3, merge={"g12": ["o/other"]}), "broken"),
    "merge spelled otherwise": (row(v=3, merge={"g12": ["O/listed"]}), "broken"),
    "merge of another goal's repository": (row(v=3, merge={"g13": ["o/listed"]}), "broken"),
    "merge of a goal not listed": (row(v=3, merge={"g14": []}), "broken"),
    "merge a string": (row(v=3, merge={"g12": "o/listed"}), "broken"),
    "merge a list": (row(v=3, merge=["g12"]), "broken"),
    "merge a number": (row(v=3, merge={"g12": [1]}), "broken"),
    "201 merge rows": (row(v=3, merge={"g12": ["o/listed"] * 201}), "broken"),
    "version 4": (row(v=4, merge={}, made={"g12": ["o/listed"]}), "ok"),
    "version 4, nothing made": (row(v=4, merge={}, made={}), "ok"),
    "version 4 without made": (row(v=4, merge={}), "broken"),
    "version 4 without merge": (row(v=4, made={"g12": ["o/listed"]}), "broken"),
    "version 3 with made": (row(v=3, merge={}, made={"g12": ["o/listed"]}), "broken"),
    "made of a repository not listed": (row(v=4, merge={}, made={"g12": ["o/other"]}), "broken"),
    "made spelled otherwise": (row(v=4, merge={}, made={"g12": ["O/listed"]}), "broken"),
    "made of a goal not listed": (row(v=4, merge={}, made={"g14": []}), "broken"),
    "made a string": (row(v=4, merge={}, made={"g12": "o/listed"}), "broken"),
}


@pytest.mark.parametrize("name", LISTS)
def test_the_list_file(tmp_path, name):
    make, state = LISTS[name]
    path = tmp_path / "list.json"
    path.write_bytes(make().encode("latin1"))
    got = relay.read_list(path, time.time())
    assert got.state == state
    assert bool(got.goals) <= (state == "ok")


def test_a_list_of_version_3_says_where_each_goal_may_merge(tmp_path):
    path = tmp_path / "list.json"
    path.write_text(json.dumps(listing(v=3, merge={"g12": ["o/listed"]})))
    got = relay.read_list(path, time.time())
    assert (got.goals["g12"], got.merge) == ({"o/listed"}, {"g12": {"o/listed"}})
    path.write_text(json.dumps(listing()))
    assert relay.read_list(path, time.time()).merge == {}


def test_a_list_of_version_4_says_what_each_goal_may_make(tmp_path):
    path = tmp_path / "list.json"
    path.write_text(json.dumps(listing(v=4, merge={"g12": ["o/listed"]}, made={"g12": ["o/listed"]})))
    got = relay.read_list(path, time.time())
    assert (got.merge, got.made) == ({"g12": {"o/listed"}}, {"g12": {"o/listed"}})
    path.write_text(json.dumps(listing(v=3, merge={})))
    assert relay.read_list(path, time.time()).made == {}


def test_no_list_file(tmp_path):
    assert relay.read_list(tmp_path / "none", time.time()) == relay.Listed("missing")
    assert relay.read_list(tmp_path, time.time()) == relay.Listed("missing")  # a folder


# -- host values, checks and the rest that needs no process --

GOOD = (HOST, KEY, "22")


def test_host_values():
    assert relay.Config.parse(*GOOD).authorization == "Basic " + BASIC


@pytest.mark.parametrize(
    "values",
    [
        ("", KEY, "22"),
        ("code", KEY, "22"),
        ("Code.example", KEY, "22"),
        ("code.example:8443", KEY, "22"),
        ("code.example/x", KEY, "22"),
        ("a@code.example", KEY, "22"),
        ("192.0.2.1", KEY, "22"),
        ("code.example\n", KEY, "22"),
        ("-code.example", KEY, "22"),
        ("x." * 126 + "example", KEY, "22"),
        (HOST, "", "22"),
        (HOST, "k" * 19, "22"),
        (HOST, "k" * 256, "22"),
        (HOST, KEY + "\r\nX: y", "22"),
        (HOST, KEY + "\n", "22"),
        (HOST, KEY + " ", "22"),
        (HOST, KEY + "é", "22"),
        (HOST, KEY, ""),
        (HOST, KEY, "0"),
        (HOST, KEY, "65536"),
        (HOST, KEY, "+22"),
        (HOST, KEY, "٢٢"),
    ],
)
def test_a_host_value_that_is_empty_or_malformed(values):
    with pytest.raises(ValueError):
        relay.Config.parse(*values)


def test_the_two_values_of_pull_requests():
    assert (relay.Config.parse(*GOOD).api_host, relay.Config.parse(*GOOD).no_merge) == ("", frozenset())
    told = relay.Config.parse(*GOOD, "api.code.example", " O/Nous , o/x.y ,")
    assert (told.api_host, told.no_merge) == ("api.code.example", {"o/nous", "o/x.y"})
    for api_host, no_merge in (("Api.code.example", ""), ("api", ""), ("", "o"), ("", "o/x/y"), ("", "o/x.git")):
        with pytest.raises(ValueError):
            relay.Config.parse(*GOOD, api_host, no_merge)


def test_the_key_is_not_in_the_text_of_the_host_values():
    assert KEY not in repr(relay.Config.parse(*GOOD))


def make_relay(tmp_path, config=True):
    (tmp_path / "list.json").write_text(json.dumps(listing()))
    made = relay.Relay(
        HOST,
        relay.Config.parse(*GOOD) if config else None,
        tmp_path / "list.json",
        tmp_path / "status.json",
        relay.RequestLog(tmp_path / "relay.log"),
        tmp_path / "boxes",
    )
    return made


def test_closed_until_the_first_check_passed_and_after_a_failed_or_old_one(tmp_path, monkeypatch):
    r = make_relay(tmp_path)
    good = relay.read_list(r.list_path, time.time())
    words = {"a": "timeout", "b": "timeout"}
    monkeypatch.setattr(relay, "check_targets", lambda config: {k: (k, 1) for k in words})
    monkeypatch.setattr(relay, "check", lambda ip, port: words[ip])
    assert r.why_closed(good) == "starting"
    for word in ("refused", "connected", "unreachable"):
        words["b"] = word
        r.run_checks()
        assert r.why_closed(good) == "starting"
    words["b"] = "timeout"
    r.run_checks()
    assert r.why_closed(good) is None
    words["a"] = "refused"
    r.run_checks()
    assert r.why_closed(good) == "checks"
    words["a"] = "timeout"
    r.run_checks()
    assert r.why_closed(good) is None
    r.checked -= 601
    assert r.why_closed(good) == "checks"
    r.run_checks()
    monkeypatch.setattr(relay, "check_targets", lambda config: {})
    r.run_checks()
    assert r.why_closed(good) == "checks"


def test_the_checks_are_asked_again_sooner_after_every_round_that_failed(tmp_path, monkeypatch):
    r = make_relay(tmp_path)
    rounds = iter(["refused", "timeout", "refused", "refused", "timeout", "timeout"])
    monkeypatch.setattr(relay, "check_targets", lambda config: {"a": ("a", 1)})
    monkeypatch.setattr(relay, "check", lambda ip, port: next(rounds))
    pauses = []

    def sleep(seconds):
        pauses.append(seconds)
        if len(pauses) == 6:
            raise KeyboardInterrupt

    monkeypatch.setattr(relay.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        r.checks_forever()
    assert pauses == [10, 180, 10, 10, 180, 180]


def test_a_list_that_is_not_ok_closes_it(tmp_path):
    r = make_relay(tmp_path)
    r.opened, r.ok, r.checked = True, True, time.monotonic()
    g12 = relay.Place(1, ipaddress.IPv4Interface("192.0.2.2/24"), "g12")
    assert r.open_list(g12) == {"o/listed"}
    assert r.open_list(replace(g12, goal="g13")) == frozenset()
    for goal in ("g14", None):
        with pytest.raises(relay.Refused, match="^no_goal$"):
            r.open_list(replace(g12, goal=goal))
    for state in ("missing", "broken", "old"):
        assert r.why_closed(relay.Listed(state)) == "list"
    r.list_path.unlink()
    with pytest.raises(relay.Refused, match="^list$"):
        r.open_list(g12)


# -- pull requests, without a process --

G12 = relay.Place(1, ipaddress.IPv4Interface("192.0.2.2/24"), "g12")
PULL = {
    "number": 7,
    "state": "open",
    "merged": False,
    "mergeable_state": "clean",
    "head": {"ref": "nous-box/g12/x", "sha": A, "repo": {"full_name": "o/listed"}},
    "base": {"ref": "main", "repo": {"full_name": "o/listed", "default_branch": "main"}},
}
RUNS = f"/repos/o/listed/commits/{A}/check-runs?per_page=50"
STATUSES = f"/repos/o/listed/commits/{A}/status?per_page=50"
HOST_SAYS = {
    ("GET", "/user"): {"login": "o", "id": 1},
    ("GET", "/repos/o/listed"): {"full_name": "o/listed", "default_branch": "main"},
    ("POST", "/repos/o/listed/pulls"): PULL,
    ("GET", "/repos/o/listed/pulls/7"): PULL,
    ("PUT", "/repos/o/listed/pulls/7/merge"): {"merged": True, "sha": B, "message": "Pull Request successfully merged"},
    ("GET", RUNS): {
        "total_count": 2,
        "check_runs": [
            {"name": "test", "status": "completed", "conclusion": "failure", "output": {"text": "a log"}},
            {"name": "lint", "status": "in_progress", "conclusion": None, "html_url": "https://x"},
        ],
    },
    ("GET", STATUSES): {
        "state": "pending",
        "statuses": [
            {"context": "ci/x", "state": "pending", "description": "words", "target_url": "https://x"},
            {"context": "ci/y", "state": "success"},
        ],
    },
}
OPEN = {"head": "nous-box/g12/x", "title": "T"}


def pull_with(change) -> dict:
    made = json.loads(json.dumps(PULL))
    change(made)
    return made


def rest_call(tmp_path, target, given=OPEN, *, method="POST", headers=None, says=None, during=None, **values):
    """``(code, answer, what the host was asked, the connection)`` of one REST request to a relay that is open, with
    o/listed and o/other listed for g12 and o/listed of them allowed to merge. The host's API is a stand-in."""
    r = make_relay(tmp_path)
    r.config = relay.Config.parse(*GOOD, values.get("api_host", HOST), values.get("no_merge", ""))
    r.opened, r.ok, r.checked = True, True, time.monotonic()
    merge = {"g12": values.get("merge", ["o/listed"])}
    r.list_path.write_text(json.dumps(listing(repositories=["o/listed", "o/other"], v=3, merge=merge)))
    r.spent = values.get("spent", {})
    asked = []

    def api(c, made, method, path, body=None):
        asked.append((method, path, body))
        if during:
            during(r, method, path)
        return {**HOST_SAYS, **(says or {})}[method, path]

    raw = given if isinstance(given, bytes) else json.dumps(given).encode()
    lines = ["Content-Type: application/json", f"Content-Length: {len(raw)}"] if headers is None else headers
    h = relay.Handler.__new__(relay.Handler)
    h.rfile, h.wfile, h.api = io.BytesIO(raw), io.BytesIO(), api
    c = relay.Connection(None, 0, 0, place=G12)
    try:
        h.rest(c, r, method, target, http.client.parse_headers(io.BytesIO(("\r\n".join([*lines, "", ""])).encode())))
        out = h.wfile.getvalue()
    except relay.Refused as e:
        out = relay.refusal(e)
    head, _, data = out.partition(b"\r\n\r\n")
    code = re.search(rb"X-Relay: ([a-z_]+)", head)[1].decode()
    return code, json.loads(data) if b"application/json" in head else data, asked, c


def test_a_pull_request_is_opened_and_merged(tmp_path):
    code, told, asked, c = rest_call(tmp_path, "/_relay/o/listed/pulls", {**OPEN, "body": "why"})
    assert (code, told) == ("ok", {"number": 7, "head_sha": A, "base": "main", "state": "open"})
    made = {"title": "T", "body": "why", "head": "nous-box/g12/x", "base": "main", "draft": False}
    assert asked == [("GET", "/repos/o/listed", None), ("POST", "/repos/o/listed/pulls", made)]
    assert (c.op, c.pr, c.sha, c.branches) == ("pr_open", 7, "", ["nous-box/g12/x"])
    code, told, asked, c = rest_call(tmp_path, "/_relay/o/listed/pulls/7/merge", {"sha": A})
    assert (code, told) == ("ok", {"merged": True, "sha": B})
    # The body of the merge is exactly this: never an admin, bypass or other field.
    put = ("PUT", "/repos/o/listed/pulls/7/merge", {"sha": A, "merge_method": "squash"})
    assert asked == [("GET", "/repos/o/listed/pulls/7", None), put]
    assert (c.op, c.pr, c.sha, c.branches) == ("pr_merge", 7, A, ["nous-box/g12/x"])


MERGE = "/_relay/o/listed/pulls/7/merge"
GOT = [("GET", "/repos/o/listed/pulls/7", None)]  # read, and no merge sent
REST_REFUSALS = {
    "a repository not listed": ({"target": "/_relay/o/unlisted/pulls"}, "not_listed", []),
    "a listed one spelled otherwise": ({"target": "/_relay/O/Listed/pulls"}, "not_listed", []),
    "opened where it may not merge": ({"target": "/_relay/o/other/pulls"}, "merge_not_listed", []),
    "merged where it may not": (
        {"target": "/_relay/o/other/pulls/7/merge", "given": {"sha": A}},
        "merge_not_listed",
        [],
    ),
    "never, in any spelling": ({"target": "/_relay/o/listed/pulls", "no_merge": "O/LISTED"}, "merge_never", []),
    "never a merge either": ({"target": MERGE, "given": {"sha": A}, "no_merge": "x/y,o/listed"}, "merge_never", []),
    "no API host": ({"target": "/_relay/o/listed/pulls", "api_host": ""}, "api_off", []),
    "a read": ({"target": "/_relay/o/listed/pulls/7", "method": "GET"}, "not_git", []),
    "another path": ({"target": "/_relay/o/listed/issues"}, "not_git", []),
    "a number with a zero first": ({"target": "/_relay/o/listed/pulls/07/merge", "given": {"sha": A}}, "not_git", []),
    "a head not under nous-box/": ({"given": {**OPEN, "head": "main"}}, "pr_head", []),
    "a head of another owner": ({"given": {**OPEN, "head": "x:nous-box/a"}}, "pr_head", []),
    "a head with two dots": ({"given": {**OPEN, "head": "nous-box/g12/a..b"}}, "pr_head", []),
    "a head of another goal": ({"given": {**OPEN, "head": "nous-box/g7/x"}}, "pr_head", []),
    "a head of a goal whose name it begins": ({"given": {**OPEN, "head": "nous-box/g1/x"}}, "pr_head", []),
    "a head under nous-box/ alone": ({"given": {**OPEN, "head": "nous-box/x"}}, "pr_head", []),
    "a key more": ({"given": {**OPEN, "draft": True}}, "bad_json", []),
    "no title": ({"given": {"head": "nous-box/g12/x"}}, "bad_json", []),
    "an empty title": ({"given": {**OPEN, "title": ""}}, "bad_json", []),
    "a title over 200": ({"given": {**OPEN, "title": "t" * 201}}, "bad_json", []),
    "a body over 4000": ({"given": {**OPEN, "body": "b" * 4001}}, "bad_json", []),
    "a number as title": ({"given": {**OPEN, "title": 5}}, "bad_json", []),
    "not json": ({"given": b"{"}, "bad_json", []),
    "a list": ({"given": b"[]"}, "bad_json", []),
    "a key twice": ({"given": b'{"head": "nous-box/g12/x", "title": "T", "title": "U"}'}, "bad_json", []),
    "another type": ({"headers": ["Content-Type: text/plain", "Content-Length: 37"]}, "bad_json", []),
    "chunked": ({"headers": ["Content-Type: application/json", "Transfer-Encoding: chunked"]}, "bad_request", []),
    "chunked and a length": (
        {"headers": ["Content-Type: application/json", "Content-Length: 37", "Transfer-Encoding: chunked"]},
        "bad_request",
        [],
    ),
    "no length": ({"headers": ["Content-Type: application/json"]}, "bad_request", []),
    "two lengths": ({"headers": ["Content-Type: application/json", "Content-Length: 37"] * 2}, "bad_request", []),
    "shorter than its length": (
        {"headers": ["Content-Type: application/json", "Content-Length: 99"]},
        "bad_request",
        [],
    ),
    "over 8 KB": ({"headers": ["Content-Type: application/json", "Content-Length: 8193"]}, "too_large", []),
    "gzip": (
        {"headers": ["Content-Type: application/json", "Content-Length: 37", "Content-Encoding: gzip"]},
        "bad_request",
        [],
    ),
    "a merge without its sha": ({"target": MERGE, "given": {}}, "bad_json", []),
    "a short sha": ({"target": MERGE, "given": {"sha": A[:39]}}, "bad_json", []),
    "a sha in capitals": ({"target": MERGE, "given": {"sha": A.upper()}}, "bad_json", []),
    "a renamed repository": (
        {"says": {("GET", "/repos/o/listed"): {"full_name": "o/renamed", "default_branch": "main"}}},
        "moved",
        [("GET", "/repos/o/listed", None)],
    ),
    "a default branch with two dots": (
        {"says": {("GET", "/repos/o/listed"): {"full_name": "o/listed", "default_branch": "a..b"}}},
        "host_answer",
        [("GET", "/repos/o/listed", None)],
    ),
}


def merge_of(change) -> dict:
    return {"target": MERGE, "given": {"sha": A}, "says": {("GET", "/repos/o/listed/pulls/7"): pull_with(change)}}


REST_REFUSALS |= {
    "its branch not under nous-box/": (merge_of(lambda p: p["head"].update(ref="feature")), "pr_head", GOT),
    "its branch of another goal": (merge_of(lambda p: p["head"].update(ref="nous-box/g7/x")), "pr_head", GOT),
    "its branch under nous-box/ alone": (merge_of(lambda p: p["head"].update(ref="nous-box/x")), "pr_head", GOT),
    "from a fork": (merge_of(lambda p: p["head"]["repo"].update(full_name="x/listed")), "pr_fork", GOT),
    "from a fork that is gone": (merge_of(lambda p: p["head"].update(repo=None)), "pr_fork", GOT),
    "to another repository": (merge_of(lambda p: p["base"]["repo"].update(full_name="o/other")), "pr_fork", GOT),
    "to another branch": (merge_of(lambda p: p["base"].update(ref="dev")), "pr_base", GOT),
    "closed": (merge_of(lambda p: p.update(state="closed")), "pr_closed", GOT),
    "merged": (merge_of(lambda p: p.update(merged=True)), "pr_closed", GOT),
    "not ready": (merge_of(lambda p: p.update(mergeable_state="blocked")), "merge_not_ready", GOT),
    "not worked out yet": (merge_of(lambda p: p.update(mergeable_state="unknown")), "merge_not_ready", GOT),
    "no word yet": (merge_of(lambda p: p.update(mergeable_state=None)), "merge_not_ready", GOT),
    "no number": (merge_of(lambda p: p.pop("head")), "host_answer", GOT),
    "a number as merged": (merge_of(lambda p: p.update(merged=0)), "host_answer", GOT),
    "a short head": (merge_of(lambda p: p["head"].update(sha="a")), "host_answer", GOT),
}


@pytest.mark.parametrize("name", REST_REFUSALS)
def test_what_a_pull_request_is_refused_for(tmp_path, name):
    how, expected, asked_for = REST_REFUSALS[name]
    how = dict(how)
    code, told, asked, c = rest_call(tmp_path, how.pop("target", "/_relay/o/listed/pulls"), **how)
    assert (code, asked) == (expected, asked_for)


def test_a_moved_head_or_one_not_ready_is_told_in_json(tmp_path):
    moved = merge_of(lambda p: p["head"].update(sha=B))
    code, told, asked, c = rest_call(tmp_path, moved.pop("target"), **moved)
    assert (code, told, asked) == ("merge_sha", {"error": "merge_sha", "head_sha": B}, GOT)
    for word, said in (("behind", "behind"), ("Blocked!", "unknown")):
        ready = merge_of(lambda p, w=word: p.update(mergeable_state=w))
        code, told, asked, c = rest_call(tmp_path, ready.pop("target"), **ready)
        assert (code, told) == ("merge_not_ready", {"error": "merge_not_ready", "mergeable_state": said})
    code, told, asked, c = rest_call(tmp_path, "/_relay/o/unlisted/pulls")
    assert told == b"relay: not_listed\n"  # the shared refusals stay text


CALLS = {
    "pr_open": ("/_relay/o/listed/pulls", OPEN, "POST", None),
    "pr_merge": (MERGE, {"sha": A}, "POST", None),
    "pr_checks": ("/_relay/o/listed/pulls/7/checks", b"", "GET", []),
}


@pytest.mark.parametrize(("op", "most"), [("pr_open", 10), ("pr_merge", 10), ("pr_checks", 120)])
def test_a_goal_makes_so_many_calls_of_each_an_hour(tmp_path, op, most):
    target, given, method, headers = CALLS[op]
    now = time.monotonic()

    def call(times, other=()):
        spent = {("g12", op): deque(times), ("g13", op): deque(other)}
        code, told, asked, c = rest_call(tmp_path, target, given, method=method, headers=headers, spent=spent)
        return code, told, asked, spent

    code, told, asked, spent = call([now - 3600] + [now] * (most - 1), other=[now] * most)  # an hour ago: gone
    assert code == "ok" and len(spent["g12", op]) == most and len(spent["g13", op]) == most
    code, told, asked, spent = call([now] * most)
    assert (code, told, asked) == ("goal_rate_limited", b"relay: goal_rate_limited\n", [])
    assert len(spent["g12", op]) == most  # a refused call is not counted
    for other in set(CALLS) - {op}:  # each kind is counted apart
        assert call([now] * most)[3].get(("g12", other)) is None


def test_a_call_refused_before_the_host_is_asked_is_not_counted(tmp_path):
    spent = {}
    rest_call(tmp_path, "/_relay/o/listed/pulls", {**OPEN, "head": "nous-box/g7/x"}, spent=spent)
    rest_call(tmp_path, MERGE, {"sha": "x"}, spent=spent)
    assert spent == {}


def test_the_lists_are_read_again_before_the_merge(tmp_path):
    def unlist(r, method, path):
        r.list_path.write_text(json.dumps(listing(repositories=["o/listed"], v=3, merge={"g12": []})))

    code, told, asked, c = rest_call(tmp_path, MERGE, {"sha": A}, during=unlist)
    assert (code, asked) == ("merge_not_listed", GOT)


# ---- repositories a goal's team makes (list version 4) ----

NONCE = "ab" * 16
MARK = f"nous made {NONCE}"
NEW_REPO = {"name": "site", "private": True, "auto_init": True, "has_wiki": False, "description": MARK}
MADE = {"full_name": "o/site", "private": True, "owner": {"login": "o"}, "description": MARK}
PENDING = {"o/site": {"goal": "g12", "nonce": NONCE}}
MADE_SAYS = {("GET", "/repos/o/site"): relay.Refused("not_found", 404), ("POST", "/user/repos"): MADE}


@pytest.fixture(autouse=True)
def fixed_nonce(monkeypatch):
    """The nonce of every make in these tests is NONCE."""
    monkeypatch.setattr(relay, "token_hex", lambda n: NONCE[: 2 * n])


def made_relay(tmp_path, login="o"):
    """An open relay whose list lets g12 make o/site and x/site, and lists o/listed as an ordinary repository."""
    r = make_relay(tmp_path)
    r.config = relay.Config.parse(*GOOD, HOST)
    r.opened, r.ok, r.checked, r.login = True, True, time.monotonic(), login
    made = {"g12": ["o/site", "x/site"]}
    r.list_path.write_text(json.dumps(listing(repositories=["o/listed", "o/site", "x/site"], v=4, merge={}, made=made)))
    return r


def made_call(r, repo="o/site", says=None):
    """(code, what the host was asked) of one check of ``repo`` for a box of g12."""
    asked = []

    def api(c, made, method, path, body=None):
        asked.append((method, path, body))
        answer = {**MADE_SAYS, **(says or {})}[method, path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    h = relay.Handler.__new__(relay.Handler)
    h.api = api
    try:
        h.made_ready(relay.Connection(None, 0, 0, place=G12), r, repo, relay.read_list(r.list_path, time.time()))
        return "ok", asked
    except relay.Refused as e:
        return e.code, asked


def record(made=None, pending=None, taken=None):
    """The text of made.json."""
    return {"v": 1, "made": made or {}, "pending": pending or {}, "taken": taken or {}}


def logged_ops(tmp_path):
    return [row["op"] for row in map(json.loads, (tmp_path / "relay.log").read_text().splitlines())]


GOT_SITE = ("GET", "/repos/o/site", None)


def test_a_made_repository_is_made_private_on_first_use_and_remembered(tmp_path):
    r = made_relay(tmp_path)
    assert made_call(r) == ("ok", [GOT_SITE, ("POST", "/user/repos", NEW_REPO)])
    assert made_call(r) == ("ok", [])  # made once
    again = made_relay(tmp_path)  # a restart: the record is a file
    assert made_call(again) == ("ok", [])
    assert json.loads((tmp_path / "made.json").read_text()) == record(made={"o/site": "g12"})
    assert logged_ops(tmp_path) == ["repo_new"]


def test_a_made_repository_is_let_through_without_the_lock_or_the_host(tmp_path):
    r = made_relay(tmp_path)
    made_call(r)
    r.made_lock = None  # taking it would raise
    assert made_call(r) == ("ok", [])


@pytest.mark.parametrize("private", [True, False])
def test_an_existing_repository_is_never_adopted_and_stays_refused(tmp_path, private):
    r = made_relay(tmp_path)
    says = {("GET", "/repos/o/site"): {**MADE, "private": private}}
    assert made_call(r, says=says) == ("made_taken", [GOT_SITE])
    r.made_lock = None  # a name once refused is refused from memory, with no lock and no call of the host
    assert made_call(r) == ("made_taken", [])
    assert made_call(made_relay(tmp_path)) == ("made_taken", [])  # also after a restart, when it is gone
    assert json.loads((tmp_path / "made.json").read_text()) == record(taken={"o/site": "g12"})


def test_what_a_made_repository_is_refused_for(tmp_path):
    r = made_relay(tmp_path)
    assert made_call(r, "x/site") == ("made_account", [])  # another account than the key's
    assert made_call(made_relay(tmp_path, login=None)) == ("starting", [])  # the account is not known yet
    lost = {("GET", "/repos/o/site"): relay.Refused("host_answer", 502)}
    assert made_call(r, says=lost) == ("host_answer", [GOT_SITE])
    assert not (tmp_path / "made.json").exists()  # no answer of the host: nothing written
    declined = {("POST", "/user/repos"): relay.Refused("host_declined", 409, {"outside_text": "name already exists"})}
    assert made_call(r, says=declined)[0] == "host_declined"
    assert json.loads((tmp_path / "made.json").read_text()) == record(pending=PENDING)  # an earlier make may land
    public = {("POST", "/user/repos"): {**MADE, "private": False}}
    assert made_call(r, says=public)[0] == "host_answer"
    other = {("POST", "/user/repos"): {**MADE, "full_name": "o/site-1"}}
    r.spent = {}  # each try above counted
    assert made_call(r, says=other)[0] == "host_answer"
    assert json.loads((tmp_path / "made.json").read_text()) == record(pending=PENDING)  # not made
    (tmp_path / "made.json").write_text(json.dumps(record(made={"o/site": "g13"})))
    assert made_call(made_relay(tmp_path)) == ("made_taken", [])  # made for another goal


@pytest.mark.parametrize("lost", ["answer", "check", "record"])
def test_a_create_whose_answer_was_lost_is_recovered_later(tmp_path, monkeypatch, lost):
    r = made_relay(tmp_path)
    says = {
        "answer": {("POST", "/user/repos"): relay.Refused("host_answer", 502)},
        "check": {("POST", "/user/repos"): {"full_name": "o/site", "private": True}},
        "record": {},
    }[lost]
    if lost == "record":
        writes = []
        real = os.replace

        def replace_once(a, b):  # the pending entry is written, the made one is not
            writes.append(b)
            if len(writes) > 1:
                raise OSError("disk full")
            real(a, b)

        monkeypatch.setattr(relay.os, "replace", replace_once)
    assert made_call(r, says=says)[0] == ("ok" if lost == "record" else "host_answer")
    monkeypatch.undo()
    assert json.loads((tmp_path / "made.json").read_text()) == record(pending=PENDING)
    again = made_relay(tmp_path)  # after a restart; the host has it
    assert made_call(again, says={("GET", "/repos/o/site"): MADE}) == ("ok", [GOT_SITE])
    assert made_call(again) == ("ok", [])
    assert json.loads((tmp_path / "made.json").read_text()) == record(made={"o/site": "g12"})
    assert "repo_new" in logged_ops(tmp_path)


def test_a_pending_create_that_never_reached_the_host_is_made_again(tmp_path):
    (tmp_path / "made.json").write_text(json.dumps(record(pending=PENDING)))
    assert made_call(made_relay(tmp_path)) == ("ok", [GOT_SITE, ("POST", "/user/repos", NEW_REPO)])
    assert json.loads((tmp_path / "made.json").read_text()) == record(made={"o/site": "g12"})


@pytest.mark.parametrize(
    "found",
    [
        {**MADE, "private": False},
        {**MADE, "owner": {"login": "p"}},
        {},
        {**MADE, "description": "nous made " + "cd" * 16},  # made by another make, or by someone else
        {**MADE, "description": None},
        {k: v for k, v in MADE.items() if k != "description"},
        {**MADE, "description": MARK + " "},
    ],
)
def test_a_pending_name_is_taken_unless_private_the_keys_and_marked_with_its_nonce(tmp_path, found):
    (tmp_path / "made.json").write_text(json.dumps(record(pending=PENDING)))
    assert made_call(made_relay(tmp_path), says={("GET", "/repos/o/site"): found}) == ("made_taken", [GOT_SITE])
    assert json.loads((tmp_path / "made.json").read_text()) == record(taken={"o/site": "g12"})


def test_a_create_that_ended_while_connecting_keeps_its_pending_entry(tmp_path):
    r = made_relay(tmp_path)
    with pytest.raises(relay.Ended):
        made_call(r, says={("POST", "/user/repos"): relay.Ended("time")})
    assert json.loads((tmp_path / "made.json").read_text()) == record(pending=PENDING)


def test_a_retry_keeps_the_nonce_so_a_late_make_is_still_taken(tmp_path, monkeypatch):
    nonces = iter(["ab" * 16, "cd" * 16])
    monkeypatch.setattr(relay, "token_hex", lambda n: next(nonces))
    r = made_relay(tmp_path)
    lost = {("POST", "/user/repos"): relay.Refused("host_answer", 502)}  # the host is still making it
    assert made_call(r, says=lost)[0] == "host_answer"
    exists = {("POST", "/user/repos"): relay.Refused("host_declined", 422, {"outside_text": "name already exists"})}
    assert made_call(r, says=exists) == ("host_declined", [GOT_SITE, ("POST", "/user/repos", NEW_REPO)])  # same nonce
    assert json.loads((tmp_path / "made.json").read_text()) == record(pending=PENDING)
    r.spent = {}
    assert made_call(r, says={("GET", "/repos/o/site"): MADE}) == ("ok", [GOT_SITE])  # the first make landed
    assert json.loads((tmp_path / "made.json").read_text()) == record(made={"o/site": "g12"})


def test_a_pending_name_of_another_goal_is_refused_without_a_call(tmp_path):
    (tmp_path / "made.json").write_text(json.dumps(record(pending={"o/site": {"goal": "g13", "nonce": NONCE}})))
    assert made_call(made_relay(tmp_path), says={("GET", "/repos/o/site"): MADE}) == ("made_taken", [])


def test_no_create_without_its_pending_entry_on_disk(tmp_path):
    r = made_relay(tmp_path)
    (tmp_path / "made.json.tmp").mkdir()  # the record cannot be written
    assert made_call(r) == ("made_record", [GOT_SITE])
    assert made_call(r) == ("made_record", [GOT_SITE])
    assert not (tmp_path / "made.json").exists()


def test_a_record_that_cannot_be_read_refuses_every_made_repository(tmp_path):
    (tmp_path / "made.json").write_text("{")
    r = made_relay(tmp_path)
    assert made_call(r) == ("made_record", [])
    assert made_call(r, "o/listed") == ("ok", [])  # an ordinary listed one goes on
    assert (tmp_path / "made.json").read_text() == "{"


@pytest.mark.parametrize(
    "text",
    [
        {"v": 1, "made": {}},
        {**record(), "v": 2},
        record(made={"O/site": "g12"}),
        record(taken={"o/site": "x"}),
        record(pending=["o/site"]),
        record(pending={"o/site": "g12"}),
        record(pending={"o/site": {"goal": "g12"}}),
        record(pending={"o/site": {"goal": "g12", "nonce": "x y"}}),
        record(pending={"o/site": {"goal": "x", "nonce": NONCE}}),
        record(made={"o/site": {"goal": "g12", "nonce": NONCE}}),
        {**record(), "more": {}},
    ],
)
def test_a_record_not_exactly_the_format_is_not_read(tmp_path, text):
    (tmp_path / "made.json").write_text(json.dumps(text))
    assert relay.read_made(tmp_path / "made.json") is None


def test_a_listed_repository_not_in_made_is_never_made(tmp_path):
    r = made_relay(tmp_path)
    assert made_call(r, "o/listed") == ("ok", [])


def test_at_most_three_tries_to_make_in_an_hour_each_check_counted(tmp_path):
    r = made_relay(tmp_path)
    r.spent = {("g12", "repo_new"): deque([time.monotonic()] * 3)}
    assert made_call(r) == ("goal_rate_limited", [])
    assert relay.RATES["repo_new"] == 3


def test_git_and_pull_requests_of_a_made_repository_ask_first(tmp_path):
    r = made_relay(tmp_path)
    (tmp_path / "made.json").write_text(json.dumps(record(made={"o/site": "g13"})))
    r.record = relay.read_made(tmp_path / "made.json")
    h = relay.Handler.__new__(relay.Handler)
    h.rfile, h.wfile = (
        io.BytesIO(b"GET /o/site/info/refs?service=git-upload-pack HTTP/1.1\r\nHost: relay\r\n\r\n"),
        io.BytesIO(),
    )
    c = relay.Connection(None, 0, 0, place=G12)
    with pytest.raises(relay.Refused, match="^made_taken$"):
        h.carry(c, r)
    r.list_path.write_text(
        json.dumps(listing(repositories=["o/site"], v=4, merge={"g12": ["o/site"]}, made={"g12": ["o/site"]}))
    )
    headers = http.client.parse_headers(io.BytesIO(b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n"))
    h.rfile = io.BytesIO(b"{}")
    with pytest.raises(relay.Refused, match="^made_taken$"):
        h.rest(c, r, "POST", "/_relay/o/site/pulls", headers)


@pytest.mark.parametrize("call", ["git", "pull"])
@pytest.mark.parametrize("good", [1, 2, 3, 4])
@pytest.mark.parametrize("change", ["broken", "made_removed"])
def test_a_list_that_changes_during_a_call_never_skips_the_made_check(tmp_path, monkeypatch, call, good, change):
    """The list reads well ``good`` times, then breaks or loses its made rows: a repository another goal's team made
    is still refused, and nothing reaches the host."""
    r = made_relay(tmp_path)
    r.list_path.write_text(
        json.dumps(listing(repositories=["o/site"], v=4, merge={"g12": ["o/site"]}, made={"g12": ["o/site"]}))
    )
    (tmp_path / "made.json").write_text(json.dumps(record(made={"o/site": "g13"})))
    r.record = relay.read_made(tmp_path / "made.json")
    first = relay.read_list(r.list_path, time.time())
    later = relay.Listed("broken") if change == "broken" else replace(first, made={})
    reads = []
    monkeypatch.setattr(
        relay, "read_list", lambda path, now: reads.append(1) or (first if len(reads) <= good else later)
    )
    went = []
    h = relay.Handler.__new__(relay.Handler)
    h.forward = lambda *a: went.append("forward")
    h.read_json = lambda headers: went.append("pull") or {"head": "nous-box/g12/x", "title": "T"}
    h.checks = lambda *a: went.append("checks")
    h.api = lambda *a: went.append("host")
    c = relay.Connection(None, 0, 0, place=G12)
    try:
        if call == "git":
            h.rfile = io.BytesIO(
                b"POST /o/site/git-upload-pack HTTP/1.1\r\nHost: relay\r\n"
                b"Content-Type: application/x-git-upload-pack-request\r\nContent-Length: 0\r\n\r\n"
            )
            h.carry(c, r)
        else:
            h.rest(c, r, "POST", "/_relay/o/site/pulls", http.client.parse_headers(io.BytesIO(b"\r\n")))
        code = "ok"
    except relay.Refused as e:
        code = e.code
    assert (code in ("made_taken", "list"), went) == (True, [])


def test_the_relay_has_no_way_to_delete_rename_or_change_a_repository():
    source = (ROOT / "box" / "relay.py").read_text(encoding="utf-8")
    assert set(re.findall(r'\bapi(?:_call)?\([^"]*"([A-Z]+)"', source)) == {"GET", "POST", "PUT"}
    assert "DELETE" not in source and "PATCH" not in source


def test_the_status_says_the_login_once_read(tmp_path, monkeypatch):
    r = make_relay(tmp_path)
    monkeypatch.setattr(relay, "check_targets", lambda config: {"a": ("a", 1)})
    monkeypatch.setattr(relay, "check", lambda ip, port: "timeout")
    told = {"login": "nous-bot"}
    asked = []

    def api_call(made, c, method, path, body=None):
        asked.append((method, path))
        if isinstance(told, Exception):
            raise told
        return told

    monkeypatch.setattr(relay, "api_call", api_call)
    r.run_checks()  # no API host: no read
    assert (asked, json.loads((tmp_path / "status.json").read_text())["login"]) == ([], None)
    r.config = relay.Config.parse(*GOOD, "api.code.example")
    for told in ({"login": "bad login"}, {}, relay.Refused("host_refused"), OSError()):
        r.run_checks()
        assert r.login is None
    told = {"login": "nous-bot"}
    r.run_checks()
    r.run_checks()  # once known, not read again
    assert asked == [("GET", "/user")] * 5
    assert json.loads((tmp_path / "status.json").read_text())["login"] == "nous-bot"


CHECKS_AT = "/_relay/o/listed/pulls/7/checks"
TOLD_CHECKS = [
    {"name": "test", "status": "completed", "conclusion": "failure"},
    {"name": "lint", "status": "in_progress", "conclusion": None},
    {"name": "ci/x", "status": "pending", "conclusion": None},
    {"name": "ci/y", "status": "completed", "conclusion": "success"},
]


def checks_call(tmp_path, **how):
    return rest_call(tmp_path, how.pop("target", CHECKS_AT), b"", method="GET", headers=[], **how)


def test_the_checks_of_a_pull_request_are_read(tmp_path):
    code, told, asked, c = checks_call(tmp_path)
    assert (code, told) == ("ok", {"head_sha": A, "mergeable_state": "clean", "checks": TOLD_CHECKS})
    assert asked == [*GOT, ("GET", RUNS, None), ("GET", STATUSES, None)]
    assert (c.op, c.pr, c.sha, c.branches) == ("pr_checks", 7, A, ["nous-box/g12/x"])
    # Closed or not ready, it is still read: the member learns why it may not merge.
    done = pull_with(lambda p: p.update(state="closed", mergeable_state="dirty"))
    code, told, asked, c = checks_call(tmp_path, says={("GET", "/repos/o/listed/pulls/7"): done})
    assert (code, told["mergeable_state"]) == ("ok", "dirty")


def test_at_most_50_checks_with_their_names_clipped(tmp_path):
    runs = [{"name": f"café\n{i}" + "n" * 200, "status": "queued", "conclusion": None} for i in range(60)]
    code, told, asked, c = checks_call(tmp_path, says={("GET", RUNS): {"check_runs": runs}})
    assert code == "ok" and len(told["checks"]) == 50
    assert told["checks"][3] == {"name": "caf??3" + "n" * 94, "status": "queued", "conclusion": None}
    assert asked == [*GOT, ("GET", RUNS, None)]  # no room for the commit statuses


def check_runs(*runs) -> dict:
    return {("GET", RUNS): {"check_runs": list(runs)}}


READ = [*GOT, ("GET", RUNS, None)]
BOTH = [*READ, ("GET", STATUSES, None)]  # few runs: the statuses are read before either is looked at
CHECKS_REFUSALS = {
    "where it may not merge": ({"target": "/_relay/o/other/pulls/7/checks"}, "merge_not_listed", []),
    "of a repository not listed": ({"target": "/_relay/o/unlisted/pulls/7/checks"}, "not_listed", []),
    "of a head of another goal": (
        {"says": {("GET", "/repos/o/listed/pulls/7"): pull_with(lambda p: p["head"].update(ref="nous-box/g7/x"))}},
        "pr_head",
        GOT,
    ),
    "of a fork": (
        {"says": {("GET", "/repos/o/listed/pulls/7"): pull_with(lambda p: p["head"].update(repo=None))}},
        "pr_fork",
        GOT,
    ),
    "posted": ({"method": "POST"}, "not_git", []),
    "with a body": ({"headers": ["Content-Length: 2"]}, "bad_request", []),
    "chunked": ({"headers": ["Transfer-Encoding: chunked"]}, "bad_request", []),
    "a run without its status": ({"says": check_runs({"name": "x", "conclusion": None})}, "host_answer", BOTH),
    "a status that is not a word": (
        {"says": check_runs({"name": "x", "status": "In Progress", "conclusion": None})},
        "host_answer",
        BOTH,
    ),
    "a name that is a number": (
        {"says": check_runs({"name": 5, "status": "queued", "conclusion": None})},
        "host_answer",
        BOTH,
    ),
    "runs that are not a list": ({"says": {("GET", RUNS): {"check_runs": {"a": 1}}}}, "host_answer", READ),
    "a commit status of another shape": (
        {"says": {("GET", STATUSES): {"statuses": [{"context": "x", "state": 1}]}}},
        "host_answer",
        BOTH,
    ),
}


@pytest.mark.parametrize("name", CHECKS_REFUSALS)
def test_what_a_read_of_checks_is_refused_for(tmp_path, name):
    how, expected, asked_for = CHECKS_REFUSALS[name]
    how = dict(how)
    method, headers = how.pop("method", "GET"), how.pop("headers", [])
    code, told, asked, c = rest_call(tmp_path, how.pop("target", CHECKS_AT), b"", method=method, headers=headers, **how)
    assert (code, asked) == (expected, asked_for)


HOST_ANSWERS = {
    "ok": ((200, None, b'{"a": 1}', False), {"a": 1}),
    "made": ((201, None, b'{"a": 1}', True), {"a": 1}),
    "the key's rights": ((403, "4999", b"{}", True), "host_refused"),
    "no key": ((401, None, b"{}", False), "host_refused"),
    "the rate, 403": ((403, "0", b"{}", True), "host_rate_limited"),
    "the rate, 429": ((429, None, b"{}", False), "host_rate_limited"),
    "not there": ((404, None, b"{}", True), "not_found"),
    "moved": ((301, None, b"", False), "moved"),
    "a read is not declined": ((422, None, b'{"message": "x"}', False), "host_answer"),
    "a failure": ((500, None, b"{}", True), "host_answer"),
    "a list": ((200, None, b"[]", False), "host_answer"),
    "not json": ((200, None, b"<html>", False), "host_answer"),
    "too long": ((200, None, b'{"a": "' + b"x" * (1 << 20) + b'"}', False), "host_answer"),
    "the key in it": ((200, None, b'{"a": "' + KEY.encode() + b'"}', False), "host_answer"),
}


@pytest.mark.parametrize("name", HOST_ANSWERS)
def test_what_an_answer_of_the_host_becomes(name):
    given, expected = HOST_ANSWERS[name]
    if isinstance(expected, dict):
        assert relay.host_json(*given[:3], list(SECRETS), given[3]) == expected
        return
    with pytest.raises(relay.Refused) as e:
        relay.host_json(*given[:3], list(SECRETS), given[3])
    assert e.value.code == expected and e.value.data is None


@pytest.mark.parametrize("status", [405, 409, 422])
def test_a_declined_call_passes_on_the_hosts_words_and_nothing_else(status):
    def declined(raw: bytes) -> dict:
        with pytest.raises(relay.Refused) as e:
            relay.host_json(status, None, raw, list(SECRETS), True)
        assert (e.value.code, e.value.status) == ("host_declined", 409)
        return e.value.data

    errors = [{"message": "A pull request already exists for o:nous-box/x."}, {"code": "custom"}, "odd"]
    said = declined(json.dumps({"message": "Validation Failed", "errors": errors, "x": KEY[:5]}).encode())
    assert said == {"outside_text": "Validation Failed A pull request already exists for o:nous-box/x."}
    assert declined(json.dumps({"message": "caf\u00e9\n\x00" + "m" * 400}).encode())["outside_text"] == (
        "caf???" + "m" * 294
    )
    assert declined(json.dumps({"message": f"key {KEY}"}).encode()) == {"outside_text": ""}
    assert declined(json.dumps({"message": BASIC}).encode()) == {"outside_text": ""}
    escaped = f'{{"message": "\\u{ord(KEY[0]):04x}{KEY[1:]}"}}'  # the key spelled with an escape
    assert declined(escaped.encode()) == {"outside_text": ""}
    with pytest.raises(relay.Refused, match="^host_answer$"):
        relay.host_json(200, None, escaped.encode(), list(SECRETS), False)
    assert declined(b"not json") == {"outside_text": ""}
    assert relay.refusal(relay.Refused("host_declined", 409, {"outside_text": 'a"b'})).endswith(
        b'{"error": "host_declined", "outside_text": "a\\"b"}'
    )


class FakeConnection:
    def __init__(self, fail=False):
        self.fail = fail
        self.sent = []

    def putrequest(self, method, path):
        self.sent.append((method, path))

    def putheader(self, name, value):
        self.sent.append((name, value))

    def endheaders(self, data=None):
        self.sent.append(data)

    def getresponse(self):
        if self.fail:
            raise ConnectionResetError
        return SimpleNamespace(status=200, read=lambda n: b'{"a": 1}', getheader=lambda name: None)


@pytest.mark.parametrize("fail", [False, True])
def test_each_call_of_the_api_has_its_own_socket_closed_before_it_returns(tmp_path, fail):
    r = make_relay(tmp_path)
    r.config = relay.Config.parse(*GOOD, "api.code.example")
    mine, other = socket.socketpair()
    conn = FakeConnection(fail)

    def connect(c, host):
        assert host == "api.code.example"
        c.upstream = mine
        return conn

    r.connect = connect
    c = relay.Connection(None, 0, 0)
    h = relay.Handler.__new__(relay.Handler)
    try:
        if fail:
            with pytest.raises(relay.Refused, match="^host_answer$"):
                h.api(c, r, "PUT", "/repos/o/x/pulls/7/merge", {"sha": A, "merge_method": "squash"})
        else:
            assert h.api(c, r, "PUT", "/repos/o/x/pulls/7/merge", {"sha": A, "merge_method": "squash"}) == {"a": 1}
        assert c.upstream is None and mine.fileno() == -1
        assert ("Authorization", f"Bearer {KEY}") in conn.sent and ("X-GitHub-Api-Version", "2022-11-28") in conn.sent
        assert conn.sent[-1] == json.dumps({"sha": A, "merge_method": "squash"}).encode()
    finally:
        other.close()


def test_without_host_values_it_is_closed_and_checks_nothing(tmp_path):
    r = make_relay(tmp_path, config=False)
    assert relay.check_targets(None) == {}
    r.run_checks()
    assert r.why_closed(relay.Listed("ok")) == "not_configured"


ROUTES = """Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT
eth1\t00000000\t017100CB\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth0\t006433C6\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
eth1\t007100CB\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0
"""


SECOND = "eth2\t807100CB\t00000000\t0001\t0\t0\t0\t80FFFFFF\t0\t0\t0\n"


def test_the_checks_go_to_the_server_on_every_network():
    config = relay.Config.parse(HOST, KEY, "2222")
    assert relay.check_targets(config, ROUTES + SECOND) == {
        "outward_gateway": ("203.0.113.1", 2222),
        "inner_gateway_1": ("198.51.100.1", 2222),
        "inner_gateway_2": ("203.0.113.129", 2222),
    }
    one = "\n".join(line for line in ROUTES.splitlines() if "eth0" not in line)
    none = "\n".join(line for line in ROUTES.splitlines() if "00000000\t017100CB" not in line)
    for text in (one, none):
        with pytest.raises(ValueError):
            relay.check_targets(config, text)


def test_a_check_ends_in_a_word(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.listen()
        assert relay.check("127.0.0.1", port) == "connected"
    for error, word in ((TimeoutError, "timeout"), (ConnectionRefusedError, "refused"), (OSError, "unreachable")):

        def dial(ip, port, timeout, error=error):
            assert timeout > 3  # longer than the kernel takes to say that nobody has the address
            raise error

        monkeypatch.setattr(relay, "dial_ipv4", dial)
        assert relay.check("192.0.2.1", 1) == word


def test_ipv4_and_public_addresses_only(monkeypatch):
    asked = {}

    def getaddrinfo(host, port, **kw):
        asked.update(kw)
        return [(0, 0, 0, "", ("203.0.113.7", port))]

    monkeypatch.setattr(relay.socket, "getaddrinfo", getaddrinfo)
    assert relay.resolve_ipv4(HOST) == ["203.0.113.7"]
    assert asked["family"] == socket.AF_INET
    with pytest.raises(ValueError):
        relay.dial_ipv4("2001:db8::1", 443, 1)
    with pytest.raises(ValueError):
        relay.dial_ipv4(HOST, 443, 1)
    for text in ("192.0.2.1", "198.51.100.1", "203.0.113.1", "127.0.0.1", "0.0.0.0"):
        assert not relay.ordinary_public(relay.ipaddress.IPv4Address(text))
    assert relay.ordinary_public(SimpleNamespace(is_global=True, is_multicast=False))
    assert not relay.ordinary_public(SimpleNamespace(is_global=True, is_multicast=True))


def test_the_scan_finds_a_secret_wherever_the_pieces_end():
    text = b"before " + SECRETS[0] + b" after " + b"x" * 300
    for cut in range(len(text)):
        scan = relay.KeyScan(list(SECRETS))
        with pytest.raises(relay.Ended, match="key"):
            scan.feed(text[:cut])
            scan.feed(text[cut:])
    scan = relay.KeyScan(list(SECRETS))
    with pytest.raises(relay.Ended, match="key"):
        for i in range(len(text)):
            scan.feed(text[i : i + 1])
    clean = os.urandom(5000)
    scan = relay.KeyScan(list(SECRETS))
    assert b"".join(scan.feed(clean[i : i + 37]) for i in range(0, 5000, 37)) + scan.end() == clean


def test_a_log_line_is_bounded(tmp_path):
    log = relay.RequestLog(tmp_path / "l")
    names = ["nous-box/" + "y" * 191] * 32
    log.write(None, op="push", repo="o/x", branches=names, out=1, in_=2, seconds=1.23, verdict="ok")
    raw = (tmp_path / "l").read_bytes()
    assert raw.isascii() and raw.count(b"\n") == 1 and len(raw) < 8000
    row = json.loads(raw)
    assert row.pop("t")
    told = {"op": "push", "repo": "o/x", "branches": names, "out": 1, "in": 2, "s": 1.2, "verdict": "ok"}
    assert row == {"box": 0, "goal": "", "pr": 0, "sha": "", **told}


def test_the_log_is_two_bounded_files(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "LOG_FILE_BYTES", 2000)
    log = relay.RequestLog(tmp_path / "l")
    for _ in range(100):
        log.write(None, op="read", repo="o/x", branches=[], out=0, in_=0, seconds=0, verdict="ok")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["l", "l.1"]
    assert all(p.stat().st_size <= 2000 for p in tmp_path.iterdir())


def test_a_log_or_status_that_cannot_be_written_does_not_stop_the_relay(tmp_path, capsys):
    r = make_relay(tmp_path)
    r.status_path = tmp_path / "none" / "status.json"
    r.write_status()
    relay.RequestLog(tmp_path / "none" / "l").write(
        None, op="", repo="", branches=[], out=0, in_=0, seconds=0, verdict="busy"
    )
    assert capsys.readouterr().err == "status: FileNotFoundError\nlog: FileNotFoundError\n"


def test_the_numbers():
    assert (relay.BODY_BYTES, relay.CONNECTIONS, relay.STALE_S) == (200 * 1024 * 1024, 32, 600)
    assert (relay.HEAD_S, relay.CONNECT_S, relay.IDLE_S, relay.TOTAL_S) == (15, 10, 300, 3600)
    assert (relay.PUSH_LIST_S, relay.ANSWER_HEAD_BYTES) == (60, 32 * 1024)


def test_a_connection_over_the_limit_or_without_a_thread_holds_no_place(tmp_path, monkeypatch):
    r = make_relay(tmp_path)

    def no_thread(self):
        raise RuntimeError

    net = ipaddress.IPv4Network("127.0.0.0/24")
    with relay.Server(socket.create_server(("127.0.0.1", 0)), net, r) as server:
        monkeypatch.setattr(relay.threading.Thread, "start", no_thread)
        for n, busy in ((0, False), (31, False), (32, True)):
            r.connections = held = {relay.Connection(None, 0, 0) for _ in range(n)}
            before = set(held)
            ours, theirs = socket.socketpair()
            with ours, theirs:
                if busy:
                    server.process_request(theirs, ("", 0))
                    assert b"X-Relay: busy" in ours.recv(1000)
                else:
                    with pytest.raises(RuntimeError):
                        server.process_request(theirs, ("", 0))
            assert r.connections == before


def test_the_key_leaves_the_environment(tmp_path, monkeypatch):
    for k, v in (("HOST", HOST), ("KEY", KEY), ("CANARY", "22"), ("STATUS", str(tmp_path / "status.json"))):
        monkeypatch.setenv("RELAY_" + k, v)
    started = []
    monkeypatch.setattr(relay, "listeners", lambda port: [port])
    monkeypatch.setattr(relay.Relay, "serve", lambda self, sockets: started.append((self.config.key, sockets)))
    relay.main()
    assert started == [(KEY, [8080])]
    assert KEY not in os.environ.values()


def test_one_file_of_the_standard_library():
    for node in ast.walk(ast.parse(RELAY_PY.read_text(encoding="utf-8"))):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
        names += [node.module] if isinstance(node, ast.ImportFrom) else []
        assert all(n.partition(".")[0] in sys.stdlib_module_names for n in names)


# -- the relay as a process, between git and a stand-in code host --


class StandIn:
    """The code host: TLS, ``git http-backend``, the key asked for except on ``public`` repositories."""

    def __init__(self, folder: Path, cert: str | None, public=("o/other",)):
        self.folder = folder
        self.public = public
        self.requests = []  # (method, path, headers)
        self.connections = 0
        self.say = None  # a function that answers instead
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def go(self):
                outer.requests.append((self.command, self.path, dict(self.headers)))
                self.close_connection = True
                if outer.say:
                    return outer.say(self)
                outer.backend(self)

            do_GET = do_POST = do_PUT = go

        class S(ThreadingHTTPServer):
            daemon_threads = True

            def get_request(self):
                got = super().get_request()
                outer.connections += 1
                return got

            def finish_request(self, request, address):
                if cert:
                    request = context.wrap_socket(request, server_side=True)
                super().finish_request(request, address)

            def handle_error(self, request, address):
                pass

        if cert:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert + ".pem", cert + ".key")
        self.server = S(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def body(self, h) -> bytes:
        if h.headers.get("Transfer-Encoding") == "chunked":
            out = []
            while size := int(h.rfile.readline(), 16):
                out.append(h.rfile.read(size))
                h.rfile.readline()
            h.rfile.readline()
            return b"".join(out)
        return h.rfile.read(int(h.headers.get("Content-Length") or 0))

    def backend(self, h) -> None:
        path, _, query = h.path.partition("?")
        repo = "/".join(path.split("/")[1:3]).removesuffix(".git")
        if repo not in self.public and h.headers.get("Authorization") != "Basic " + BASIC:
            return plain(h, 401, b"no", {"WWW-Authenticate": 'Basic realm="x"'})
        body = self.body(h)
        if not path.split("/")[2].endswith(".git"):
            path = path.replace(repo, repo + ".git", 1)
        env = dict(
            os.environ,
            GIT_PROJECT_ROOT=str(self.folder),
            GIT_HTTP_EXPORT_ALL="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            PATH_INFO=path,
            QUERY_STRING=query,
            REQUEST_METHOD=h.command,
            REMOTE_USER="agent",
            CONTENT_TYPE=h.headers.get("Content-Type", ""),
            CONTENT_LENGTH=str(len(body)),
            HTTP_CONTENT_ENCODING=h.headers.get("Content-Encoding", ""),
            GIT_PROTOCOL=h.headers.get("Git-Protocol", ""),
        )
        out = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout
        head, _, data = out.partition(b"\r\n\r\n")
        # H.go closes every response. Tell Git before it tries to reuse the tunnel.
        status, headers = 200, {"Connection": "close"}
        for line in head.decode().split("\r\n"):
            k, _, v = line.partition(": ")
            if k == "Status":
                status = int(v[:3])
            else:
                headers[k] = v
        plain(h, status, data, headers)


def plain(h, status: int, data: bytes, headers: dict) -> None:
    h.send_response(status)
    for k, v in headers.items():
        h.send_header(k, v)
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    h.wfile.write(data)


class Proxy:
    """Stands for the sandbox's web proxy: CONNECT to the code host only."""

    def __init__(self, port: int):
        self.asked = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def go(self):
                outer.asked.append((self.command, self.path))
                self.send_error(403)

            do_GET = do_POST = go

            def do_CONNECT(self):
                outer.asked.append((self.command, self.path))
                if self.path != HOST + ":443":
                    return self.send_error(403)
                up = socket.create_connection(("127.0.0.1", port))
                self.send_response(200)
                self.end_headers()
                t = threading.Thread(target=pump, args=(up, self.connection), daemon=True)
                t.start()
                pump(self.connection, up)
                t.join()

        def pump(a, b):
            try:
                while data := a.recv(65536):
                    b.sendall(data)
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


def run(*args, cwd=None, env=None, stdin=None):
    return subprocess.run(args, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=120)


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    folder = tmp_path_factory.mktemp("certs")

    def make(name, subject, *extra):
        made = run(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-days", "2", "-subj", f"/CN={subject}", "-addext", f"subjectAltName=DNS:{subject}",
            "-keyout", str(folder / f"{name}.key"), "-out", str(folder / f"{name}.pem"), *extra,
        )  # fmt: skip
        assert made.returncode == 0, made.stderr

    make("good", HOST)
    make("unknown", HOST)
    make("wrong", "other.example")
    both = (folder / "good.pem").read_text() + (folder / "wrong.pem").read_text()
    (folder / "trusted.pem").write_text(both)
    return folder


class World:
    def __init__(self, folder: Path, certs: Path):
        self.folder, self.certs = folder, certs
        self.process = None
        self.host = None
        self.list()
        (folder / "check").write_text("timeout")
        self.holds(1, "g12", "127.0.0.1/24")
        self.holds(2, "g13", "127.0.2.2/24")

    def holds(self, box, goal, address):
        place = self.folder / "boxes" / str(box)
        place.mkdir(parents=True, exist_ok=True)
        told = {"v": 1, "box": box, "time": 5, "address": address, "goal": goal, "running": 0}
        (place / "new").write_text(json.dumps(told))
        os.replace(place / "new", place / "place.json")

    def list(self, *repositories, **changes):
        data = listing(repositories=list(repositories or ["o/listed"]), **changes)
        tmp = self.folder / "list.new"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.folder / "list.json")

    def check(self, word):
        tmp = self.folder / "check.new"
        tmp.write_text(word)
        os.replace(tmp, self.folder / "check")

    def start(self, *, cert="good", wait=True, env=None, **told):
        self.host = StandIn(self.folder / "srv", cert and str(self.certs / cert))
        self.proxy = Proxy(self.host.port)
        told = {"folder": str(self.folder), "host_port": self.host.port, **told}
        full = {
            "PATH": os.environ["PATH"],
            "RELAY_HOST": HOST,
            "RELAY_KEY": KEY,
            "RELAY_CANARY": "22",
            "RELAY_LIST": str(self.folder / "list.json"),
            "RELAY_STATUS": str(self.folder / "status.json"),
            "RELAY_LOG": str(self.folder / "relay.log"),
            "RELAY_BOXES": str(self.folder / "boxes"),
            "SSL_CERT_FILE": str(self.certs / "trusted.pem"),
            "PYTHONUNBUFFERED": "1",
            **(env or {}),
        }
        self.err = open(self.folder / "stderr", "w+")
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "tests" / "box_relay_runner.py"), json.dumps(told)],
            env=full, stdout=subprocess.PIPE, stderr=self.err, text=True,
        )  # fmt: skip
        word, *ports = self.process.stdout.readline().split()
        assert word == "listening"
        self.port, self.port2 = map(int, ports)
        if wait:
            self.until(lambda: self.status()["opened"])
        return self

    def until(self, what, seconds=10):
        end = time.monotonic() + seconds
        while not what():
            if time.monotonic() > end:
                assert what(), "timed out"
                return
            time.sleep(0.02)

    def status(self):
        return json.loads((self.folder / "status.json").read_text())

    def log(self, n):
        path = self.folder / "relay.log"
        self.until(lambda: path.exists() and path.read_text().count("\n") >= n)
        return [json.loads(line) for line in path.read_text().splitlines()]

    def raw(self, data: bytes, *, seconds=30, close=False, box=1, source=None) -> bytes:
        there = ("127.0.0.1", self.port) if box == 1 else ("127.0.2.1", self.port2)
        here = source or ("127.0.0.1" if box == 1 else "127.0.2.2")
        with socket.create_connection(there, seconds, (here, 0)) as s:
            out = b""
            try:
                s.sendall(data)
                if close:
                    s.shutdown(socket.SHUT_WR)
                while got := s.recv(65536):
                    out += got
            except ConnectionError:
                pass
            return out

    def ask(self, method, target, headers=(), body=b"", **kw) -> tuple[int, str, bytes]:
        lines = [f"{method} {target} HTTP/1.1", "Host: relay", *headers]
        if body:
            lines.append(f"Content-Length: {len(body)}")
        out = self.raw("\r\n".join([*lines, "", ""]).encode("latin1") + body, **kw)
        head, _, data = out.partition(b"\r\n\r\n")
        code = re.search(rb"X-Relay: ([a-z_]+)", head)
        return int(out[9:12] or 0), code[1].decode() if code else "", data

    def refs(self, repo="o/listed", **kw):
        return self.ask("GET", f"/{repo}/info/refs?service=git-upload-pack", **kw)

    def push(self, raw: bytes, *headers, repo="o/listed"):
        kind = "Content-Type: application/x-git-receive-pack-request"
        return self.ask("POST", f"/{repo}.git/git-receive-pack", [kind, *headers], raw)

    def env(self):
        pairs = [
            ("user.name", "a"), ("user.email", "a@mail.example"), ("init.defaultBranch", "main"),
            ("safe.directory", "*"), ("advice.detachedHead", "false"),
        ]  # fmt: skip
        if self.process:
            pairs.append((f"url.http://127.0.0.1:{self.port}/.insteadOf", f"https://{HOST}/"))
        env = {
            "PATH": os.environ["PATH"], "HOME": str(self.folder), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": str(len(pairs)),
            "GIT_SSL_CAINFO": str(self.certs / "trusted.pem"),
        }  # fmt: skip
        for i, (k, v) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
        if self.process:
            proxy = f"http://t1:x@127.0.0.1:{self.proxy.port}"
            env |= {k: proxy for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
            env |= {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        return env

    def git(self, *args, cwd="w", ok=True, env=None):
        done = run("git", *args, cwd=self.folder / cwd, env=env or self.env())
        assert (done.returncode == 0) == ok, done.stdout + done.stderr
        return done.stdout + done.stderr

    def repos(self, *names, fmt="sha1"):
        """Bare repositories with two commits on main, copied from one that is made once."""
        (self.folder / "w").mkdir(exist_ok=True)
        made = self.certs / f"{fmt}.git"
        if not made.exists():
            seed = self.certs / f"seed-{fmt}"
            self.git("init", "-q", f"--object-format={fmt}", str(seed), cwd=".")
            for i in (1, 2):
                (seed / "f").write_text(f"{i}\n")
                self.git("add", "f", cwd=seed)
                self.git("commit", "-qm", f"c{i}", cwd=seed)
            self.git("clone", "-q", "--bare", str(seed), str(made), cwd=".")
            self.git("--git-dir", str(made), "config", "http.receivepack", "true", cwd=".")
        for name in names:
            shutil.copytree(made, self.folder / "srv" / f"{name}.git")
        return self

    def branches(self, name="o/listed") -> dict:
        bare = str(self.folder / "srv" / f"{name}.git")
        out = self.git("--git-dir", bare, "for-each-ref", "--format=%(refname) %(objectname)", cwd=".")
        return dict(line.split() for line in out.splitlines())

    def stop(self):
        if self.process:
            self.process.kill()
            self.process.wait()
            self.process.stdout.close()
            self.err.close()
        if self.host:
            self.host.server.shutdown()
            self.host.server.server_close()
            self.proxy.server.shutdown()
            self.proxy.server.server_close()

    def written(self) -> bytes:
        return b"".join(
            (self.folder / n).read_bytes() for n in ("relay.log", "status.json", "stderr") if (self.folder / n).exists()
        )


@pytest.fixture
def world(tmp_path, certs):
    w = World(tmp_path, certs)
    yield w
    try:
        assert not any(s in w.written() for s in SECRETS)  # after every test of this file
    finally:
        w.stop()


@linux_only
def test_clone_and_fetch_of_a_listed_repository(world):
    world.repos("o/listed").start()
    for i, spelling in enumerate(("o/listed", "o/listed.git", "o/listed/")):
        world.git("clone", "-q", f"https://{HOST}/{spelling}", f"c{i}")
    world.git("fetch", "origin", cwd="w/c0")
    world.git("-c", "protocol.version=0", "fetch", "origin", cwd="w/c0")
    assert (world.folder / "w" / "c0" / "f").read_text() == "2\n"
    assert world.proxy.asked == []
    for _, path, headers in world.host.requests:
        assert path.startswith("/o/listed.git/")
        assert headers["Authorization"] == "Basic " + BASIC
        assert headers["Host"] == HOST
    for path in (world.folder / "w").rglob("*"):
        assert not path.is_file() or not any(s in path.read_bytes() for s in SECRETS)
    rows = world.log(6)
    assert {(r["op"], r["repo"], r["verdict"]) for r in rows} == {
        ("refs", "o/listed", "ok"),
        ("read", "o/listed", "ok"),
    }


@linux_only
def test_an_unlisted_public_repository_is_read_at_the_code_host_through_the_proxy(world):
    world.repos("o/listed", "o/other").start()
    for spelling in ("o/other", "o/other.git"):
        world.git("clone", "-q", f"https://{HOST}/{spelling}", spelling.replace("/", "-"))
    assert (world.folder / "w" / "o-other" / "f").read_text() == "2\n"
    assert {a for a in world.proxy.asked} == {("CONNECT", HOST + ":443")}
    assert [p for _, p, _ in world.host.requests].count("/o/other/git-upload-pack") >= 1
    assert not any("Authorization" in h for _, _, h in world.host.requests)
    assert not (world.folder / "dialled").exists()  # the relay itself connected to nothing
    assert {(r["op"], r["verdict"]) for r in world.log(2)} == {("refs", "redirect")}
    world.git("fetch", "origin", cwd="w/o-other")  # and later, with the address git kept


@linux_only
def test_an_empty_list_is_a_good_list(world):
    world.repos("o/listed", "o/other").start()
    world.list()
    (world.folder / "list.json").write_text(json.dumps(listing(repositories=[])))
    world.git("clone", "-q", f"https://{HOST}/o/other", "c")
    assert world.ask("GET", "/o/listed/info/refs?service=git-receive-pack")[:2] == (403, "not_listed")


@linux_only
def test_a_private_unlisted_repository_gets_no_key(world):
    world.repos("o/listed", "o/private").start()
    out = world.git("clone", "-q", f"https://{HOST}/o/private", "c", ok=False)
    assert "could not read Username" in out
    assert not any("Authorization" in h for _, _, h in world.host.requests)


@linux_only
def test_what_the_redirect_says(world):
    world.start()
    for target in (
        "/o/other/info/refs?service=git-upload-pack",
        "/o/other.git/info/refs?service=git-upload-pack",
        "/o/listed2/info/refs?service=git-upload-pack",
        "/O/listed/info/refs?service=git-upload-pack",
    ):
        out = world.raw(f"GET {target} HTTP/1.1\r\nHost: evil.example\r\nAuthorization: Basic abc\r\n\r\n".encode())
        head = out.decode().split("\r\n")
        assert head[0] == "HTTP/1.1 302 relay"
        assert f"Location: https://{HOST}{target}" in head
        assert "abc" not in out.decode() and "evil" not in out.decode()


@linux_only
def test_credentials_given_to_the_relay_do_not_go_with_the_redirect(world):
    """Git as it comes, towards a host that asks for a login and one that does not."""
    world.repos("o/listed", "o/other", "o/private").start()
    url = f"http://someone:secretword@127.0.0.1:{world.port}/o/other"
    world.git("clone", "-q", url, "c")
    header = "http.extraHeader=Authorization: Basic c29tZW9uZTpzZWNyZXR3b3Jk"
    world.git("-c", header, "ls-remote", f"https://{HOST}/o/listed")
    assert [h["Authorization"] for _, p, h in world.host.requests if "/o/listed" in p] == ["Basic " + BASIC] * 2
    world.git("clone", "-q", url.replace("o/other", "o/private"), "p", ok=False)
    asked = [h for _, p, h in world.host.requests if "/o/other" in p or "/o/private" in p]
    assert len(asked) >= 3 and not any("Authorization" in h for h in asked)


@linux_only
def test_git_of_a_command_goes_through_the_relay(world):
    """The environment is the command server's own (box/server.py), with the addresses of this test."""
    from tests.box_server_runner import load

    server = load()
    world.repos("o/listed", "o/other").start()
    cfg = server.Config(code_host=HOST, relay=f"127.0.0.1:{world.port}", gate=f"127.0.0.1:{world.proxy.port}")
    env = {
        **server.command_env(cfg, {"goal": "g12", "task": 7}), "PATH": os.environ["PATH"], "HOME": str(world.folder),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_SSL_CAINFO": str(world.certs / "trusted.pem"),
        **{f"GIT_{who}_{what}": "a@mail.example" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")},
    }  # fmt: skip
    world.git("clone", "-q", f"https://{HOST}/o/listed", "c", env=env)
    assert world.proxy.asked == []
    (world.folder / "w/c/f").write_text("3")
    world.git("commit", "-qam", "3", cwd="w/c", env=env)
    world.git("push", "origin", "HEAD:refs/heads/nous-box/one", cwd="w/c", env=env)
    assert "refs/heads/nous-box/one" in world.branches()
    main = world.branches()["refs/heads/main"]
    said = world.git("push", "origin", "HEAD:refs/heads/main", cwd="w/c", env=env, ok=False)
    assert "403" in said and world.branches()["refs/heads/main"] == main
    assert all(h["Authorization"] == "Basic " + BASIC for _, _, h in world.host.requests)
    world.git("clone", "-q", f"https://{HOST}/o/other", "d", env=env)
    assert ("CONNECT", HOST + ":443") in world.proxy.asked
    world.git("push", "origin", "HEAD:refs/heads/nous-box/one", cwd="w/d", env=env, ok=False)
    assert "refs/heads/nous-box/one" not in world.branches("o/other")


@linux_only
def test_git_asks_the_proxy_for_the_relay_when_no_proxy_is_not_set(world):
    world.repos("o/listed", "o/other").start()
    env = {k: v for k, v in world.env().items() if k.lower() != "no_proxy"}
    world.git("ls-remote", f"https://{HOST}/o/listed", ok=False, env=env)
    assert any("127.0.0.1" in path for _, path in world.proxy.asked)


@linux_only
def test_pushes_of_git(world):
    world.repos("o/listed", "o/other").start()
    world.git("clone", "-q", f"https://{HOST}/o/listed", "c")
    c = "w/c"
    before = world.branches()

    def commit(text):
        (world.folder / c / "f").write_text(text)
        world.git("commit", "-qam", text, cwd=c)

    commit("3")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/one", cwd=c)
    one = world.branches()["refs/heads/nous-box/one"]
    world.git("push", "origin", "HEAD:refs/heads/nous-box/same-commit", cwd=c)
    world.git("push", "--atomic", "origin", "HEAD:refs/heads/nous-box/a", "HEAD:refs/heads/nous-box/b", cwd=c)
    commit("4")
    made = world.branches()
    for args in (
        ["HEAD:refs/heads/nous-box/one"],
        ["-f", "HEAD:refs/heads/nous-box/one"],
        ["-f", "HEAD~2:refs/heads/nous-box/one"],
        ["HEAD:main"],
        ["-f", "HEAD:main"],
        ["HEAD:refs/heads/feature"],
        ["HEAD:refs/heads/nous-box"],
        ["HEAD:refs/tags/v1"],
        ["HEAD:refs/heads/nous-box/new", "HEAD:main"],
        ["--atomic", "HEAD:refs/heads/nous-box/new", "HEAD:main"],
        ["HEAD:refs/heads/nous-box/new", "HEAD:refs/heads/nous-box/one"],
        [":refs/heads/nous-box/one"],
        [":main"],
        ["HEAD:refs/heads/nous-box/new", ":refs/heads/nous-box/one"],
    ):
        world.git("push", "origin", *args, cwd=c, ok=False)
    world.git("push", "--mirror", "origin", cwd=c, ok=False)
    world.git("push", f"https://{HOST}/o/other", "HEAD:refs/heads/nous-box/one", cwd=c, ok=False)
    assert world.branches() == made
    assert set(made) - set(before) == {f"refs/heads/nous-box/{n}" for n in ("one", "same-commit", "a", "b")}
    assert made["refs/heads/nous-box/one"] == one
    assert "refs/heads/nous-box/one" not in world.branches("o/other")
    pushed = [r["branches"] for r in world.log(1) if r["op"] == "push" and r["verdict"] == "ok"]
    assert [["nous-box/one"], ["nous-box/same-commit"], ["nous-box/a", "nous-box/b"]] == [b for b in pushed if b]


@linux_only
def test_a_large_push_a_shallow_clone_and_sha256(world):
    world.repos("o/listed")
    world.repos("o/long", fmt="sha256").start()
    world.list("o/listed", "o/long")
    world.git("clone", "-q", "--depth=1", f"https://{HOST}/o/listed", "c")
    (world.folder / "w" / "c" / "big").write_bytes(os.urandom(12_000_000))
    world.git("add", "big", cwd="w/c")
    world.git("commit", "-qm", "big", cwd="w/c")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/big", cwd="w/c")
    assert any(h.get("Transfer-Encoding") == "chunked" for _, _, h in world.host.requests)
    world.git("clone", "-q", f"https://{HOST}/o/long", "l")
    (world.folder / "w" / "l" / "f").write_text("3")
    world.git("commit", "-qam", "3", cwd="w/l")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/long", cwd="w/l")
    assert len(world.branches("o/long")["refs/heads/nous-box/long"]) == 64
    assert "refs/heads/nous-box/big" in world.branches()


@linux_only
def test_push_options_of_git(world):
    world.repos("o/listed").start()
    bare = str(world.folder / "srv" / "o/listed.git")
    world.git("--git-dir", bare, "config", "receive.advertisePushOptions", "true", cwd=".")
    world.git("clone", "-q", f"https://{HOST}/o/listed", "c")
    world.git("push", "-o", "x=y", "origin", "HEAD:refs/heads/nous-box/o", cwd="w/c", ok=False)
    assert world.log(1)[-1]["verdict"] == "push_capability"
    world.git("push", "origin", "HEAD:refs/heads/nous-box/o", cwd="w/c")


@linux_only
def test_a_creation_of_a_branch_that_exists_is_refused_by_the_host(world):
    """The relay forwards it: what it reads is a creation. The host compares the old id."""
    world.repos("o/listed").start()
    world.git("clone", "-q", f"https://{HOST}/o/listed", "c")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/one", cwd="w/c")
    made = world.branches()
    old = world.git("rev-parse", "HEAD~1", cwd="w/c").strip()
    pack = b"PACK" + (2).to_bytes(4) + (0).to_bytes(4)
    pack += __import__("hashlib").sha1(pack).digest()
    for caps in ("\0 report-status", "\0 report-status atomic"):
        raw = change(new=old, ref="refs/heads/nous-box/one", caps=caps) + b"0000" + pack
        status, code, data = world.push(raw)
        assert (status, code) == (200, "") and b"ng refs/heads/nous-box/one" in data
    assert world.branches() == made
    raw = change(new=old, ref="refs/heads/nous-box/two", caps="\0 report-status") + b"0000" + pack
    assert b"ok refs/heads/nous-box/two" in world.push(raw)[2]


@linux_only
def test_a_box_updates_and_forces_the_branches_of_its_own_goal(world):
    world.repos("o/listed").start()
    world.git("clone", "-q", f"https://{HOST}/o/listed", "c")
    for name in ("nous-box/g12/fix", "nous-box/fix"):
        world.git("push", "origin", f"HEAD:refs/heads/{name}", cwd="w/c")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/g13/fix", cwd="w/c", ok=False)
    assert world.log(1)[-1]["verdict"] == "push_branch"
    bare = str(world.folder / "srv" / "o/listed.git")
    head = world.git("rev-parse", "HEAD", cwd="w/c").strip()
    world.git("--git-dir", bare, "update-ref", "refs/heads/nous-box/g13/fix", head, cwd=".")  # g13's box made it
    (world.folder / "w" / "c" / "f").write_text("3\n")
    world.git("commit", "-qam", "3", cwd="w/c")
    world.git("push", "origin", "HEAD:refs/heads/nous-box/g12/fix", cwd="w/c")  # a fix on the same branch
    world.git("push", "-f", "origin", "HEAD~2:refs/heads/nous-box/g12/fix", cwd="w/c")
    first = world.git("rev-parse", "HEAD~2", cwd="w/c").strip()
    assert world.branches()["refs/heads/nous-box/g12/fix"] == first
    for name in ("nous-box/g13/fix", "nous-box/fix"):
        world.git("push", "origin", f"HEAD:refs/heads/{name}", cwd="w/c", ok=False)
        assert world.log(1)[-1]["verdict"] == "push_update"
    world.git("push", "origin", ":refs/heads/nous-box/g12/fix", cwd="w/c", ok=False)
    assert world.log(1)[-1]["verdict"] == "push_delete"
    assert world.branches()["refs/heads/nous-box/g12/fix"] == first


TARGETS = {
    ("GET", "/o/listed/pulls"): "not_git",
    ("GET", "/o/listed.git/HEAD"): "not_git",
    ("GET", "/o/listed.git/info/refs"): "not_git",
    ("GET", "/o/listed.git/info/refs?service=git-upload-archive"): "not_git",
    ("GET", "/o/listed.git/info/refs?service=git-upload-pack&x=y"): "not_git",
    ("GET", "/o/listed.git/info/refs?x=y&service=git-upload-pack"): "not_git",
    ("GET", "/o/listed.git/info/refs?service=git-upload-pack#x"): "not_git",
    ("GET", "/o/listed.git/info/lfs/objects/batch"): "not_git",
    ("POST", "/o/listed.git/info/lfs/objects/batch"): "not_git",
    ("GET", "/o/listed.git/git-upload-pack"): "not_git",
    ("POST", "/o/listed.git/info/refs?service=git-upload-pack"): "not_git",
    ("POST", "/o/listed.git/git-upload-pack?x"): "not_git",
    ("POST", "/o/listed.git/git-upload-pack?"): "not_git",
    ("POST", "/o/listed.git/git-upload-archive"): "not_git",
    ("GET", "/o/listed/../other/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/../info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/./info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o%2flisted/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/%6cisted/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/listed%2f..%2fother/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "//o/listed/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/x/o/listed/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/listed//info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/listed.git.git/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/listed;x/info/refs?service=git-upload-pack"): "not_git",
    ("GET", "/o/li@sted/info/refs?service=git-upload-pack"): "not_git",
    ("POST", "/o/other.git/git-upload-pack"): "not_listed",
    ("POST", "/o/other.git/git-receive-pack"): "not_listed",
    ("GET", "/o/other/info/refs?service=git-receive-pack"): "not_listed",
    ("GET", "/o/listed2/info/refs?service=git-receive-pack"): "not_listed",
    ("GET", "/O/Listed/info/refs?service=git-receive-pack"): "not_listed",
    ("GET", "/o/liste/info/refs?service=git-receive-pack"): "not_listed",
    ("GET", "http://code.example/o/listed/info/refs?service=git-upload-pack"): "bad_request",
    ("GET", "/o/listed/info/refs?service=git-upload-pack x"): "bad_request",
    ("GET", "/" + "o" * 1001): "bad_request",
    ("GET", "/o/é/info/refs?service=git-upload-pack"): "bad_request",
    ("PUT", "/o/listed.git/git-receive-pack"): "bad_request",
    ("HEAD", "/o/listed.git/info/refs?service=git-upload-pack"): "bad_request",
    ("DELETE", "/o/listed.git"): "bad_request",
    ("PATCH", "/o/listed"): "bad_request",
    ("CONNECT", "code.example:443"): "bad_request",
    ("OPTIONS", "*"): "bad_request",
    ("get", "/o/listed.git/info/refs?service=git-upload-pack"): "bad_request",
}  # fmt: skip


@linux_only
def test_three_paths_and_nothing_else(world):
    world.start()
    got = {}
    for method, target in TARGETS:
        status, got[method, target], _ = world.ask(method, target)
        assert status in (400, 403)
    assert got == TARGETS
    assert world.host.connections == 0 and not (world.folder / "dialled").exists()
    rows = world.log(len(TARGETS))
    assert {(r["op"], r["repo"]) for r in rows if r["verdict"] in ("not_git", "bad_request")} == {("", "")}
    assert {r["verdict"] for r in rows} == {"not_git", "bad_request", "not_listed"}


@linux_only
def test_a_request_that_is_not_plain_http_is_refused(world):
    world.start()
    target = "GET /o/listed/info/refs?service=git-upload-pack"
    many = "".join(f"X-{i}: {'y' * 200}\r\n" for i in range(90))
    lots = "".join(f"X{i}: y\r\n" for i in range(150))
    for raw in (
        f"{target} HTTP/1.0\r\n\r\n",
        f"{target}\r\n\r\n",
        f"{target} HTTP/1.1\nHost: x\n\n",
        f"{target} HTTP/1.1\r\nX: a\nY: b\r\n\r\n",
        f"{target} HTTP/1.1\r\nX: a\x00b\r\n\r\n",
        f"{target} HTTP/1.1\r\nX: a\rb\r\n\r\n",
        f"{target} HTTP/1.1\r\nX: a\r\n b\r\n\r\n",
        f"{target} HTTP/1.1\r\n{many}\r\n",
        f"{target} HTTP/1.1\r\n{lots}\r\n",
        f"{target} HTTP/1.1\r\nContent-Length: 1\r\n\r\nx",
        f"{target} HTTP/1.1\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        "\r\n\r\n",
        "\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n",
        "x" * 20000,
    ):
        out = world.raw(raw.encode("latin1"), close=True)
        assert b"X-Relay: bad_request" in out, raw[:80]
    assert world.host.connections == 0


@linux_only
def test_what_a_push_request_must_be(world):
    world.start()
    good = change() + b"0000PACK"
    assert world.push(good, "Content-Encoding: gzip")[1] == "push_encoded"
    assert world.push(good, "Content-Encoding: identity")[1] == "push_encoded"
    assert world.push(good, "Content-Type: text/plain")[1] == "not_git"
    assert world.ask("POST", "/o/listed.git/git-receive-pack", [], good)[1] == "not_git"
    upload = "Content-Type: application/x-git-upload-pack-request"
    assert world.ask("POST", "/o/listed.git/git-receive-pack", [upload], good)[1] == "not_git"
    assert (
        world.ask("POST", "/o/listed.git/git-upload-pack", [upload, "Content-Encoding: br"], b"x")[1] == "bad_request"
    )
    assert world.push(change(old=A) + b"0000PACK")[:2] == (403, "push_update")
    status, code, data = world.push(b"0000")  # answered here
    assert (status, code, data) == (200, "", b"")
    assert world.host.connections == 0
    log = world.log(8)
    assert log[-2]["verdict"] == "push_update" and log[-2]["branches"] == []


@linux_only
def test_only_the_relays_own_headers_reach_the_host(world):
    world.start()
    world.host.say = lambda h: plain(h, 404, b"", {})
    sent = [
        "Authorization: Basic abc", "Cookie: a=b", "X-Forwarded-For: 192.0.2.1", "User-Agent: other",
        "Accept: text/html", "Accept-Encoding: gzip", "Accept-Language: x", "Expect: 100-continue",
        "Proxy-Authorization: Basic abc", "X-HTTP-Method-Override: DELETE", "Git-Protocol: version=2",
    ]  # fmt: skip
    world.ask("GET", "/o/listed/info/refs?service=git-upload-pack", sent)
    headers = world.host.requests[-1][2]
    assert headers == {
        "Host": HOST,
        "Authorization": "Basic " + BASIC,
        "User-Agent": "git/2 (relay)",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "close",
        "Git-Protocol": "version=2",
    }
    for other in ("version=3", "version=2:x", "x\tversion=2"):
        world.ask("GET", "/o/listed/info/refs?service=git-upload-pack", [f"Git-Protocol: {other}"])
        assert "Git-Protocol" not in world.host.requests[-1][2]
    kind = "Content-Type: application/x-git-upload-pack-request"
    world.ask("POST", "/o/listed/git-upload-pack", [kind, "Content-Encoding: gzip", "Cookie: a"], b"xyz")
    assert {k: v for k, v in world.host.requests[-1][2].items() if k not in headers} == {
        "Content-Type": "application/x-git-upload-pack-request",
        "Content-Encoding": "gzip",
        "Content-Length": "3",
    }
    assert {tuple(line.split()) for line in (world.folder / "dialled").read_text().splitlines()} == {
        ("203.0.113.7", "443")
    }


ADVERT = "application/x-git-upload-pack-advertisement"


def echo(h) -> bytes:
    return "".join(f"{k}: {v}\n" for k, v in h.headers.items()).encode()


def echo_in_pieces(h):
    """The headers back, one byte in each chunk."""
    h.send_response(200)
    h.send_header("Content-Type", ADVERT)
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()
    h.wfile.write(b"400\r\n" + b"x" * 0x400 + b"\r\n")
    for b in echo(h):
        h.wfile.write(b"1\r\n" + bytes([b]) + b"\r\n")
    h.wfile.write(b"0\r\n\r\n")


ECHOES = {
    "good answer, headers in the body": (lambda h: plain(h, 200, echo(h), {"Content-Type": ADVERT}), None),
    "good answer, only the encoded part": (
        lambda h: plain(h, 200, h.headers["Authorization"][6:].encode(), {"Content-Type": ADVERT}),
        None,
    ),
    "good answer, only the key": (lambda h: plain(h, 200, KEY.encode(), {"Content-Type": ADVERT}), None),
    "good answer, late in a large body": (
        lambda h: plain(h, 200, b"y" * 70000 + echo(h), {"Content-Type": ADVERT}),
        None,
    ),
    "good answer, in pieces": (echo_in_pieces, None),
    "another type": (lambda h: plain(h, 200, echo(h), {"Content-Type": "text/html"}), "host_answer"),
    "no type": (lambda h: plain(h, 200, echo(h), {}), "host_answer"),
    "compressed": (
        lambda h: plain(h, 200, echo(h), {"Content-Type": ADVERT, "Content-Encoding": "gzip"}),
        "host_answer",
    ),
    "error text": (lambda h: plain(h, 500, echo(h), {"Content-Type": ADVERT}), "host_answer"),
    "partial": (lambda h: plain(h, 206, echo(h), {"Content-Type": ADVERT}), "host_answer"),
    "not found": (lambda h: plain(h, 404, echo(h), {"Content-Type": "text/plain"}), "not_found"),
    "asks for a login": (
        lambda h: plain(h, 401, echo(h), {"WWW-Authenticate": "Basic realm=" + h.headers["Authorization"]}),
        "host_refused",
    ),
    "forbidden": (lambda h: plain(h, 403, echo(h), {}), "host_refused"),
    "redirect": (
        lambda h: plain(h, 302, echo(h), {"Location": f"https://{HOST}/{h.headers['Authorization'][6:]}"}),
        "moved",
    ),
    "in a header": (
        lambda h: plain(h, 200, b"fine", {"Content-Type": ADVERT, "X-Echo": h.headers["Authorization"]}),
        "",
    ),
    "in the reason": (
        lambda h: h.wfile.write(
            f"HTTP/1.1 500 {h.headers['Authorization']}\r\nContent-Length: 0\r\n\r\n".encode("ascii")
        ),
        "host_answer",
    ),
    "not http": (lambda h: h.wfile.write(h.headers["Authorization"].encode() + b"\r\n\r\n"), "host_answer"),
    "nothing": (lambda h: None, "host_answer"),
    "an answer without an end": (
        lambda h: h.wfile.write(f"HTTP/1.1 200 OK\r\nContent-Type: {ADVERT}\r\n\r\n".encode() + echo(h)),
        "host_answer",
    ),
}


@linux_only
@pytest.mark.parametrize("name", ECHOES)
def test_a_host_that_echoes_the_request_back(world, name):
    world.start()
    world.host.say, code = ECHOES[name]
    out = world.raw(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\nHost: x\r\n\r\n")
    assert world.host.requests and world.host.requests[0][2]["Authorization"] == "Basic " + BASIC
    assert not any(s in out for s in SECRETS) and b"Authorization" not in out
    row = world.log(1)[0]
    if code is None:
        assert row["verdict"] == "ended:key" and not out.endswith(b"0\r\n\r\n")
    elif code:
        assert row["verdict"] == code and f"X-Relay: {code}".encode() in out
    else:
        assert row["verdict"] == "ok" and b"4\r\nfine\r\n0\r\n\r\n" in out
    assert not any(s in world.written() for s in SECRETS)


@linux_only
def test_a_redirect_of_the_host_is_not_followed(world):
    world.start()
    elsewhere = StandIn(world.folder / "srv", str(world.certs / "good"))
    for status in (301, 302, 303, 307, 308):
        target = f"https://localhost:{elsewhere.port}/o/listed.git/info/refs?service=git-upload-pack"
        world.host.say = lambda h, status=status, target=target: plain(h, status, b"", {"Location": target})
        out = world.raw(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\n\r\n")
        assert b"X-Relay: moved" in out and b"Location" not in out
    assert elsewhere.connections == 0
    assert (world.folder / "dialled").read_text().splitlines() == ["203.0.113.7 443"] * 5
    elsewhere.server.shutdown()
    elsewhere.server.server_close()


@linux_only
@pytest.mark.parametrize("cert", ["wrong", "unknown", None])
def test_a_host_without_the_right_certificate_gets_no_request(world, cert):
    world.repos("o/listed").start(cert=cert)
    assert world.refs()[:2] == (502, "tls")
    assert world.push(change() + b"0000PACK")[:2] == (502, "tls")
    assert world.host.connections == 2 and world.host.requests == []


@linux_only
@pytest.mark.parametrize(
    ("answers", "code"),
    [
        (["198.51.100.9"], "private"),
        (["203.0.113.7", "198.51.100.9"], "private"),
        (["198.51.100.9", "203.0.113.7"], "private"),
        ([], "no_name"),
    ],
)
def test_an_address_that_is_not_public_is_not_connected_to(world, answers, code):
    world.start(answers=answers)
    assert world.refs()[:2] == (502, code)
    assert world.host.connections == 0


@linux_only
def test_a_host_that_is_not_there(world):
    world.start()
    world.host.server.shutdown()
    world.host.server.server_close()
    assert world.refs()[:2] == (502, "connect")


@linux_only
def test_the_status_of_an_earlier_run_is_replaced_before_the_first_check_ends(world):
    (world.folder / "status.json").write_text(json.dumps({"opened": True, "ok": True}))
    world.check("wait")
    world.start(wait=False)
    status = world.status()
    assert (status["opened"], status["ok"], status["why"], status["checked"]) == (False, False, "starting", None)
    assert world.refs("o/other")[0] == 302
    assert world.refs()[:2] == (403, "starting")


@linux_only
def test_nothing_is_forwarded_until_the_first_check_passed(world):
    world.repos("o/listed")
    world.check("connected")
    world.start(wait=False)
    asked = {
        "read": lambda: world.refs(),
        "unlisted": lambda: world.ask("GET", "/o/other/info/refs?service=git-receive-pack"),
        "push": lambda: world.push(change() + b"0000PACK"),
        "nothing": lambda: world.ask("GET", "/o/listed/pulls"),
    }
    for ask in asked.values():
        assert ask()[:2] == (403, "starting")
    assert world.refs("o/other")[0] == 302
    assert world.ask("PUT", "/")[:2] == (400, "bad_request")
    status = world.status()
    assert (status["opened"], status["ok"], status["why"]) == (False, False, "starting")
    world.until(lambda: world.status()["checks"] == {"outward_gateway": "connected"})
    assert world.host.connections == 0
    world.check("timeout")
    world.until(lambda: world.status()["opened"])
    assert world.refs()[0] == 200 and world.refs("o/other")[0] == 302
    connections = world.host.connections
    world.check("refused")
    world.until(lambda: not world.status()["ok"])
    for ask in asked.values():
        assert ask()[:2] == (403, "checks")
    assert world.refs("o/other")[0] == 302
    assert world.status()["why"] == "checks" and world.host.connections == connections
    world.check("timeout")
    world.until(lambda: world.status()["ok"])
    assert world.refs()[0] == 200


@linux_only
@pytest.mark.parametrize(
    "env", [{"RELAY_KEY": ""}, {"RELAY_HOST": ""}, {"RELAY_CANARY": ""}, {"RELAY_KEY": KEY + " x"}]
)
def test_without_a_host_value_nothing_is_forwarded(world, env):
    world.repos("o/listed").start(wait=False, env=env)
    assert world.refs()[:2] == (403, "not_configured")
    assert world.push(change() + b"0000PACK")[:2] == (403, "not_configured")
    redirected = (403, "not_configured") if "RELAY_HOST" in env else (302, "")
    assert world.refs("o/other")[:2] == redirected
    assert world.status()["why"] == "not_configured" and world.status()["checks"] == {}
    assert world.host.connections == 0


@linux_only
def test_the_list_is_read_again_for_every_request(world):
    world.repos("o/listed", "o/second").start()
    path = world.folder / "list.json"
    assert world.refs("o/second")[0] == 302
    world.list("o/second")
    assert world.refs("o/second")[0] == 200 and world.refs("o/listed")[0] == 302
    connections = world.host.connections
    for spoil in (
        path.unlink,
        lambda: path.write_text("{"),
        lambda: path.write_text(json.dumps(listing(written=ago(630)))),
    ):
        spoil()
        for repo in ("o/listed", "o/second", "o/other"):
            assert world.refs(repo)[:2] == (403, "list")
        assert world.push(change() + b"0000PACK")[:2] == (403, "list")
    assert world.host.connections == connections
    world.list("o/listed")
    assert world.refs()[0] == 200


@linux_only
def test_a_transfer_ends_when_its_repository_leaves_the_list_or_the_relay_closes(world):
    world.start(numbers={"CHECK_EVERY_S": 0.1})

    def slow(h):
        h.send_response(200)
        h.send_header("Content-Type", ADVERT)
        h.send_header("Content-Length", "100000000")
        h.end_headers()
        for _ in range(300):
            h.wfile.write(b"x" * 1000)
            time.sleep(0.05)

    world.host.say = slow
    for n, (act, undo, verdict) in enumerate(
        (
            (lambda: world.list("o/second"), world.list, "ended:not_listed"),
            ((world.folder / "list.json").unlink, world.list, "ended:list"),
            (lambda: world.check("refused"), lambda: world.check("timeout"), "ended:checks"),
        ),
        1,
    ):
        world.until(lambda: world.status()["ok"] and world.refs("o/unlisted")[0] == 302)
        with socket.create_connection(("127.0.0.1", world.port), 10) as s:
            s.sendall(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\n\r\n")
            assert s.recv(1000).startswith(b"HTTP/1.1 200")
            act()
            while s.recv(65536):
                pass
        world.until(lambda: [r["verdict"] for r in world.log(1) if r["op"] == "refs"].count(verdict) == 1, 5)
        undo()


@linux_only
def test_a_transfer_that_ended_while_it_was_connecting_sends_nothing(world):
    world.start()
    (world.folder / "hold").touch()
    with socket.create_connection(("127.0.0.1", world.port), 10) as s:
        s.sendall(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\n\r\n")
        world.until((world.folder / "dialled").exists)
        world.list("o/second")
        assert s.recv(1000) == b""  # the relay has ended it
    (world.folder / "hold").unlink()
    assert world.log(1)[0]["verdict"] == "ended:not_listed"
    assert world.host.connections == 1 and world.host.requests == []


@linux_only
def test_the_unlisted_is_read_while_the_relay_is_closed(world):
    world.repos("o/listed", "o/other")
    world.check("refused")
    world.start(wait=False)
    world.git("clone", "-q", f"https://{HOST}/o/other", "c")
    assert world.git("clone", "-q", f"https://{HOST}/o/listed", "d", ok=False).count("relay: starting") == 1
    assert not (world.folder / "dialled").exists()


@linux_only
def test_the_head_of_an_answer_is_bounded(world):
    world.start()

    def say(h, lines, size):
        head = f"HTTP/1.1 200 OK\r\nContent-Type: {ADVERT}\r\nContent-Length: 4\r\n"
        h.wfile.write(head.encode() + b"".join(b"X-%d: " % i + b"y" * size + b"\r\n" for i in range(lines)))
        h.wfile.write(b"\r\nfine")

    world.host.say = lambda h: say(h, 30, 1000)
    assert world.refs()[0] == 200
    before = peak(world.process.pid)
    for lines, size in ((40, 1000), (90, 60000), (1, 33000)):
        world.host.say = lambda h, lines=lines, size=size: say(h, lines, size)
        assert world.refs()[:2] == (502, "host_answer")
    assert peak(world.process.pid) - before < 2 << 20


@linux_only
def test_the_time_for_the_list_of_changes_ends_with_it(world):
    world.start(numbers={"PUSH_LIST_S": 1})
    world.host.say = lambda h: (world.host.body(h), plain(h, 404, b"", {}))
    raw = change() + b"0000PACK"
    head = (
        "POST /o/listed.git/git-receive-pack HTTP/1.1\r\n"
        f"Content-Type: application/x-git-receive-pack-request\r\nContent-Length: {len(raw) + 4}\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", world.port), 20) as s:
        s.sendall(head + raw)
        time.sleep(3)
        s.sendall(b"rest")
        assert b"X-Relay: not_found" in s.recv(1000)


@linux_only
def test_a_list_of_changes_that_ends_after_the_relay_closed_is_not_forwarded(world):
    world.start()
    raw = change() + b"0000PACK"
    head = (
        "POST /o/listed.git/git-receive-pack HTTP/1.1\r\n"
        f"Content-Type: application/x-git-receive-pack-request\r\nContent-Length: {len(raw)}\r\n\r\n"
    ).encode()
    for act, code in (
        (lambda: world.list("o/second"), b"not_listed"),
        ((world.folder / "list.json").unlink, b"list"),
    ):
        world.list()
        with socket.create_connection(("127.0.0.1", world.port), 10) as s:
            s.sendall(head + raw[:20])
            time.sleep(0.3)
            act()
            s.sendall(raw[20:])
            assert b"X-Relay: " + code in s.recv(1000)
    assert world.host.connections == 0


@linux_only
def test_an_answer_that_is_cut_does_not_look_whole(world):
    world.start()

    def cut_length(h):
        h.send_response(200)
        h.send_header("Content-Type", ADVERT)
        h.send_header("Content-Length", "1000")
        h.end_headers()
        h.wfile.write(b"x" * 500)

    def cut_chunk(h):
        h.send_response(200)
        h.send_header("Content-Type", ADVERT)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        h.wfile.write(b"200\r\n" + b"x" * 0x200 + b"\r\n")

    for n, say in enumerate((cut_length, cut_chunk), 1):
        world.host.say = say
        out = world.raw(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\n\r\n")
        assert out.startswith(b"HTTP/1.1 200") and not out.endswith(b"0\r\n\r\n")
        assert world.log(n)[-1]["verdict"] == "ended:cut"


@linux_only
def test_a_host_that_answers_before_it_has_read_the_push(world):
    world.start()

    def early(h):
        plain(h, 403, b"no", {})
        h.connection.shutdown(socket.SHUT_RDWR)

    world.host.say = early
    raw = change() + b"0000PACK" + b"p" * 30_000_000
    assert world.push(raw)[0] in (403, 502)
    assert world.host.requests[0][2]["Content-Length"] == str(len(raw))


@linux_only
def test_a_body_over_the_limit(world):
    world.start()
    head = b"POST /o/listed.git/git-receive-pack HTTP/1.1\r\nContent-Type: application/x-git-receive-pack-request\r\n"
    out = world.raw(head + f"Content-Length: {200 * 2**20 + 1}\r\n\r\n".encode() + change() + b"0000PACK")
    assert b"X-Relay: too_large" in out and world.host.connections == 0
    seen = []

    def say(h):
        try:
            seen.append(len(world.host.body(h)))
        except (OSError, ValueError):
            seen.append(None)

    world.host.say = say
    first = change() + b"0000PACK"
    piece = b"100000\r\n" + b"p" * 0x100000 + b"\r\n"
    with socket.create_connection(("127.0.0.1", world.port), 60) as s:
        s.sendall(head + b"Transfer-Encoding: chunked\r\n\r\n" + b"%x\r\n%b\r\n" % (len(first), first))
        out = b""
        try:
            for _ in range(201):
                s.sendall(piece)
            out = s.recv(1000)
        except ConnectionError:
            pass
    assert b"X-Relay: too_large" in out
    assert world.log(2)[-1]["verdict"] == "too_large"
    world.until(lambda: seen == [None])  # the host never saw the end of it


def peak(pid: int) -> int:
    return int(re.search(r"VmHWM:\s+(\d+) kB", Path(f"/proc/{pid}/status").read_text())[1]) * 1024


@linux_only
def test_the_memory_does_not_grow_with_a_body(world):
    """Eight pushes of 50 MB and eight answers of 50 MB at once, the readers slow: under 1 MB per connection."""
    world.start()
    block = os.urandom(1 << 20)
    size = 50
    sums = []

    def say(h):
        if h.command == "POST":
            left = int(h.headers["Content-Length"])
            got = 0
            time.sleep(0.5)
            while got < left:
                data = h.rfile.read(min(1 << 20, left - got))
                if not data:
                    break
                got += len(data)
            sums.append(got)
            return plain(h, 200, b"0000", {"Content-Type": "application/x-git-receive-pack-result"})
        h.send_response(200)
        h.send_header("Content-Type", ADVERT)
        h.send_header("Content-Length", str(size << 20))
        h.end_headers()
        for _ in range(size):
            h.wfile.write(block)

    world.host.say = say
    assert world.refs("o/unlisted")[0] == 302
    before = peak(world.process.pid)
    got = []

    def read():
        with socket.create_connection(("127.0.0.1", world.port), 100) as s:
            s.sendall(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\n\r\n")
            time.sleep(0.5)
            n, tail = 0, b""
            while data := s.recv(1 << 20):
                n, tail = n + len(data), (tail + data)[-5:]
            got.append((n > size << 20, tail))

    def push():
        first = change() + b"0000PACK"
        head = (
            "POST /o/listed.git/git-receive-pack HTTP/1.1\r\n"
            "Content-Type: application/x-git-receive-pack-request\r\n"
            f"Content-Length: {len(first) + (size << 20)}\r\n\r\n"
        ).encode()
        with socket.create_connection(("127.0.0.1", world.port), 100) as s:
            s.sendall(head + first)
            for _ in range(size):
                s.sendall(block)
            assert s.recv(1000).startswith(b"HTTP/1.1 200")

    threads = [threading.Thread(target=f) for f in [read, push] * 8]
    for t in threads:
        t.start()
    for t in threads:
        t.join(100)
    assert got == [(True, b"0\r\n\r\n")] * 8
    assert sums == [len(change() + b"0000PACK") + (size << 20)] * 8
    grown = peak(world.process.pid) - before
    print(f"memory: {before >> 10} KB before, grew by {grown >> 10} KB")
    assert grown < 16 << 20


@linux_only
def test_connections_over_the_limit_are_answered_busy(world):
    world.start(numbers={"CONNECTIONS": 3})
    held = [socket.create_connection(("127.0.0.1", world.port), 10) for _ in range(3)]
    world.until(lambda: b"X-Relay: busy" in world.raw(b"", close=True))
    for s in held:
        s.close()
    world.until(lambda: world.refs("o/unlisted")[0] == 302)
    assert "busy" in {r["verdict"] for r in world.log(1)}


@linux_only
@pytest.mark.parametrize(
    ("numbers", "start", "verdict"),
    [
        ({"HEAD_S": 1}, b"GET /o/listed", "ended:time"),
        (
            {"TOTAL_S": 1},
            b"POST /o/listed.git/git-receive-pack HTTP/1.1\r\nContent-Length: 9\r\n"
            b"Content-Type: application/x-git-receive-pack-request\r\n\r\n00",
            "ended:time",
        ),
        (
            {"PUSH_LIST_S": 1},
            b"POST /o/listed.git/git-receive-pack HTTP/1.1\r\nContent-Length: 9\r\n"
            b"Content-Type: application/x-git-receive-pack-request\r\n\r\n00",
            "ended:time",
        ),
        (
            {"IDLE_S": 1},
            b"POST /o/listed.git/git-receive-pack HTTP/1.1\r\nContent-Length: 9\r\n"
            b"Content-Type: application/x-git-receive-pack-request\r\n\r\n00",
            "bad_request",
        ),
    ],
)
def test_a_slow_client_is_ended(world, numbers, start, verdict):
    world.start(numbers=numbers)
    began = time.monotonic()
    with socket.create_connection(("127.0.0.1", world.port), 20) as s:
        s.sendall(start)
        while s.recv(1000):
            pass
    assert time.monotonic() - began < 8
    assert world.log(1)[0]["verdict"] == verdict


@linux_only
def test_a_client_that_drips_is_ended_too(world):
    world.start(numbers={"HEAD_S": 1})
    with socket.create_connection(("127.0.0.1", world.port), 20) as s:
        began = time.monotonic()
        try:
            for b in b"GET /" + b"o" * 500:
                s.sendall(bytes([b]))
                time.sleep(0.05)
        except OSError:
            pass
    assert time.monotonic() - began < 8
    assert world.log(1)[0]["verdict"] == "ended:time"


@linux_only
@pytest.mark.parametrize(("numbers", "verdict"), [({"IDLE_S": 1}, "host_answer"), ({"TOTAL_S": 1}, "ended:time")])
def test_a_host_that_does_not_answer_is_ended(world, numbers, verdict):
    world.start(numbers=numbers)
    world.host.say = lambda h: time.sleep(10)
    began = time.monotonic()
    world.refs()
    assert time.monotonic() - began < 8
    assert world.log(1)[0]["verdict"] == verdict


@linux_only
def test_a_repository_is_listed_for_its_goal_alone(world):
    """Box 2 holds g13, which has no repository: what is another goal's is as any that is not listed."""
    world.repos("o/listed").start()
    assert world.refs()[0] == 200
    assert world.refs(box=2)[0] == 302 and len(world.host.requests) == 1
    receive = "/o/listed/info/refs?service=git-receive-pack"
    assert world.ask("GET", receive)[0] == 200
    assert world.ask("GET", receive, box=2)[:2] == (403, "not_listed")
    kind = "Content-Type: application/x-git-upload-pack-request"
    assert world.ask("POST", "/o/listed.git/git-upload-pack", [kind], b"0000", box=2)[:2] == (403, "not_listed")
    assert len(world.host.requests) == 2
    world.holds(1, "g13", "127.0.0.1/24")
    world.holds(2, "g12", "127.0.2.2/24")
    assert (world.refs()[0], world.refs(box=2)[0]) == (302, 200)
    world.holds(2, None, "127.0.2.2/24")
    assert world.refs(box=2)[:2] == (403, "no_goal")
    world.holds(2, "g14", "127.0.2.2/24")
    assert world.refs(box=2)[:2] == (403, "no_goal") == world.refs("o/other", box=2)[:2]
    rows = world.log(9)
    assert {(r["box"], r["goal"]) for r in rows} == {
        (1, "g12"),
        (2, "g13"),
        (1, "g13"),
        (2, "g12"),
        (2, ""),
        (2, "g14"),
    }


@linux_only
def test_a_place_that_is_not_certain_is_refused(world):
    world.repos("o/listed").start()
    assert world.refs(source="127.0.2.2")[:2] == (403, "no_place")  # the address of box 2 on the network of box 1
    assert world.refs(box=2, source="127.0.0.1")[:2] == (403, "no_place")
    assert world.refs(source="127.0.0.9")[:2] == (403, "no_place")
    world.holds(2, "g12", "127.0.0.1/24")  # two that say the same
    assert world.refs()[:2] == world.refs(box=2)[:2] == (403, "no_place")
    world.holds(2, "g12", "127.0.2.2/24")
    (world.folder / "boxes/1/place.json").write_text("{")
    assert world.refs()[:2] == (403, "no_place") and world.refs(box=2)[0] == 200
    (world.folder / "boxes/1/place.json").unlink()
    assert world.refs()[:2] == (403, "no_place")
    assert len(world.host.requests) == 1 and {r["verdict"] for r in world.log(8)} == {"no_place", "ok"}


@linux_only
def test_a_connection_ends_when_its_box_holds_another_goal(world):
    world.repos("o/listed").start()
    (world.folder / "hold").touch()  # the code host does not answer yet
    with socket.create_connection(("127.0.0.1", world.port), 20) as s:
        s.sendall(b"GET /o/listed/info/refs?service=git-upload-pack HTTP/1.1\r\nHost: relay\r\n\r\n")
        world.until(lambda: (world.folder / "dialled").exists())
        world.list("o/listed")
        world.holds(1, "g13", "127.0.0.1/24")
        assert s.recv(100) == b""
    (world.folder / "hold").unlink()
    assert world.log(1)[0]["verdict"] == "ended:goal"


@linux_only
def test_one_box_takes_at_most_its_part_of_the_connections(world):
    world.repos("o/listed").start(numbers={"OF_ONE_BOX": 2, "CHECK_EVERY_S": 0.1, "CHECK_RETRY_S": 0.1})
    held = [socket.create_connection(("127.0.2.1", world.port2), 10, ("127.0.2.2", 0)) for _ in range(2)]
    time.sleep(0.3)
    assert world.refs(box=2)[:2] == (503, "busy")
    assert world.refs()[0] == 200
    [s.close() for s in held]


def test_gate_and_relay_tell_the_place_in_the_same_words():
    gate_py = (ROOT / "box" / "gate.py").read_text(encoding="utf-8")
    relay_py = RELAY_PY.read_text(encoding="utf-8")
    for first, last in (
        ("@dataclass(frozen=True)\nclass Place:", "    return found[0]\n"),
        ("def inner_networks", "    return out\n"),
    ):
        part = relay_py[(at := relay_py.index(first)) : relay_py.index(last, at) + len(last)]
        assert part in gate_py and len(part) > 1000


@linux_only
def test_the_status_file(world):
    world.repos("o/listed").start()
    status = world.status()
    assert set(status) == {
        "v", "written", "started", "checked", "ok", "opened", "why", "list", "goals", "checks", "connections", "api",
        "login",
    }  # fmt: skip
    assert (status["v"], status["ok"], status["opened"], status["why"]) == (1, True, True, None)
    assert (status["list"], status["goals"], status["checks"]) == ("ok", 2, {"outward_gateway": "timeout"})
    assert (status["api"], status["login"]) == ("off", None)  # no API host: the account is not asked
    assert datetime.fromisoformat(status["checked"]).tzinfo is not None
    assert not (world.folder / "status.json.tmp").exists() or world.status()


class Api:
    """The code host's REST API: answers by method and path from ``says``, and keeps what it was sent."""

    def __init__(self, **says):
        self.says = {key: (200 if key[0] != "POST" else 201, value) for key, value in HOST_SAYS.items()} | says
        self.sent = []

    def __call__(self, h):
        self.sent.append((h.command, h.path, h.rfile.read(int(h.headers.get("Content-Length") or 0))))
        status, data, *headers = self.says[h.command, h.path]
        plain(h, status, json.dumps(data).encode(), {"Content-Type": "application/json", **(headers or [{}])[0]})


def api_world(world, **env):
    """A relay with the REST API on, once it has read its account: what the host was sent before is forgotten."""
    world.list("o/listed", "o/other", v=3, merge={"g12": ["o/listed"]})
    world.start(env={"RELAY_API_HOST": HOST, **env})
    world.host.say = Api()
    world.until(lambda: world.status()["login"] == "o")
    world.host.say.sent.clear()
    world.host.requests.clear()
    world.host.connections = 0
    return world.host.say


def post(world, path, given, *headers):
    raw = given if isinstance(given, bytes) else json.dumps(given).encode()
    kind = "Content-Type: application/json"
    status, code, data = world.ask("POST", f"/_relay/{path}", [kind, *headers], raw)
    return status, code, json.loads(data) if data.startswith(b"{") else data


@linux_only
def test_a_pull_request_is_opened_and_merged_through_the_relay(world):
    api = api_world(world)
    assert world.status()["api"] == "on"
    told = post(world, "o/listed/pulls", {**OPEN, "body": "why"})
    assert told == (201, "ok", {"number": 7, "head_sha": A, "base": "main", "state": "open"})
    assert post(world, "o/listed/pulls/7/merge", {"sha": A}) == (200, "ok", {"merged": True, "sha": B})
    paths = [("GET", "/repos/o/listed"), ("POST", "/repos/o/listed/pulls"), ("GET", "/repos/o/listed/pulls/7")]
    assert [(m, p) for m, p, _ in api.sent] == [*paths, ("PUT", "/repos/o/listed/pulls/7/merge")]
    assert api.sent[-1][2] == json.dumps({"sha": A, "merge_method": "squash"}).encode()
    for _, _, headers in world.host.requests:
        assert headers["Authorization"] == f"Bearer {KEY}" and headers["Host"] == HOST
        assert (headers["Accept"], headers["X-GitHub-Api-Version"]) == ("application/vnd.github+json", "2022-11-28")
    assert world.host.connections == 4  # a connection of its own for each call
    rows = [(r["op"], r["repo"], r["pr"], r["sha"], r["branches"], r["verdict"]) for r in world.log(2)]
    assert rows == [
        ("pr_open", "o/listed", 7, "", ["nous-box/g12/x"], "ok"),
        ("pr_merge", "o/listed", 7, A, ["nous-box/g12/x"], "ok"),
    ]
    assert b"why" not in (world.folder / "relay.log").read_bytes()


@linux_only
def test_the_checks_are_read_through_the_relay(world):
    api = api_world(world)
    status, code, data = world.ask("GET", "/_relay/o/listed/pulls/7/checks")
    told = {"head_sha": A, "mergeable_state": "clean", "checks": TOLD_CHECKS}
    assert (status, code, json.loads(data)) == (200, "ok", told)
    assert [(m, p) for m, p, _ in api.sent] == [("GET", "/repos/o/listed/pulls/7"), ("GET", RUNS), ("GET", STATUSES)]
    assert world.host.connections == 3
    row = world.log(1)[-1]
    assert (row["op"], row["pr"], row["sha"], row["branches"], row["verdict"]) == (
        "pr_checks", 7, A, ["nous-box/g12/x"], "ok",
    )  # fmt: skip
    api.says[("GET", "/repos/o/listed/pulls/7")] = (200, pull_with(lambda p: p["head"].update(ref="nous-box/g7/x")))
    assert world.ask("GET", "/_relay/o/listed/pulls/7/checks")[:2] == (403, "pr_head")
    assert world.ask("GET", "/_relay/o/other/pulls/7/checks")[:2] == (403, "merge_not_listed")
    assert b"a log" not in world.written()


@linux_only
def test_what_the_relay_refuses_of_a_pull_request_before_it_asks_the_host(world):
    api = api_world(world, RELAY_NO_MERGE="O/Other")
    assert post(world, "o/other/pulls", OPEN)[:2] == (403, "merge_never")
    assert post(world, "o/unlisted/pulls", OPEN)[:2] == (403, "not_listed")
    assert post(world, "o/listed/pulls", {**OPEN, "head": "main"})[:2] == (403, "pr_head")
    assert post(world, "o/listed/pulls", b"x" * 8193)[:2] == (413, "too_large")
    assert world.ask("GET", "/_relay/o/listed/pulls/7")[:2] == (403, "not_git")
    chunked = b"POST /_relay/o/listed/pulls HTTP/1.1\r\nContent-Type: application/json\r\n"
    chunked += b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"
    assert b"X-Relay: bad_request" in world.raw(chunked)
    assert api.sent == []


@linux_only
def test_the_hosts_refusals_reach_the_member_as_codes(world):
    api = api_world(world)
    words = {"message": "Validation Failed", "errors": [{"message": f"exists {KEY}"}]}
    api.says[("POST", "/repos/o/listed/pulls")] = (422, words)
    assert post(world, "o/listed/pulls", OPEN) == (409, "host_declined", {"error": "host_declined", "outside_text": ""})
    api.says[("POST", "/repos/o/listed/pulls")] = (422, {"message": "No commits between main and nous-box/x"})
    said = {"error": "host_declined", "outside_text": "No commits between main and nous-box/x"}
    assert post(world, "o/listed/pulls", OPEN) == (409, "host_declined", said)
    api.says[("GET", "/repos/o/listed/pulls/7")] = (403, {}, {"X-RateLimit-Remaining": "0"})
    assert post(world, "o/listed/pulls/7/merge", {"sha": A})[:2] == (429, "host_rate_limited")
    api.says[("GET", "/repos/o/listed/pulls/7")] = (200, pull_with(lambda p: p.update(mergeable_state="dirty")))
    said = {"error": "merge_not_ready", "mergeable_state": "dirty"}
    assert post(world, "o/listed/pulls/7/merge", {"sha": A}) == (409, "merge_not_ready", said)
    api.says[("GET", "/repos/o/listed/pulls/7")] = (200, PULL)
    api.says[("PUT", "/repos/o/listed/pulls/7/merge")] = (409, {"message": "Head branch was modified."})
    said = {"error": "host_declined", "outside_text": "Head branch was modified."}
    assert post(world, "o/listed/pulls/7/merge", {"sha": A}) == (409, "host_declined", said)
    assert [r["verdict"] for r in world.log(5)][-3:] == ["host_rate_limited", "merge_not_ready", "host_declined"]
    assert not any(b"Validation" in world.written() or b"modified" in world.written() for _ in "x")


@linux_only
def test_without_an_api_host_no_pull_request(world):
    world.list("o/listed", v=3, merge={"g12": ["o/listed"]})
    world.start()
    assert world.status()["api"] == "off"
    assert post(world, "o/listed/pulls", OPEN)[:2] == (403, "api_off")
    assert world.host.requests == []


@linux_only
def test_a_part_that_fails_ends_the_program():
    code = (
        "import sys; sys.path.insert(0, 'tests')\n"
        "from box_relay_runner import load\n"
        "relay = load()\n"
        "def broken(): raise ValueError('text that stays inside')\n"
        "relay.or_exit(broken)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and done.stderr == "broken: ValueError\n"
