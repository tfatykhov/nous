"""F125: the command server of the separate box, run as a plain process (Linux). See tests/box_server_runner.py."""

import contextlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the box's server runs on Linux only")

RUNNER = Path(__file__).with_name("box_server_runner.py")
GOAL = "3f0c2f4e-0000-4000-8000-000000000001"
LIMITS = {"commands": 4, "floor_mb": 0, "work_floor_mb": 0}


@pytest.fixture(scope="module")
def module():
    from tests.box_server_runner import load

    return load()


# The keeper's two sides of its contract with this server, as box/keeper.py has them (copied, not imported).


def keeper_writes(goal: str | None, state: str = "ready", when: int = 1790000000) -> bytes:
    """goal.json, byte for byte as the keeper writes it."""
    told = {"v": 1, "goal": goal, "state": state, "time": when}
    return json.dumps(told, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def keeper_reads(data: bytes) -> dict:
    """activity.json, or ValueError where the keeper would call it bad."""

    def pairs(found):
        if len(dict(found)) != len(found):
            raise ValueError("twice")
        return dict(found)

    def refuse(text):
        raise ValueError(text)

    def whole(value):
        return type(value) is int and 0 <= value < 2**62

    assert len(data) <= 4096
    value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_float=refuse, parse_constant=refuse)
    if value.keys() != {"v", "time", "running", "last", "goal"} or type(value["v"]) is not int or value["v"] != 1:
        raise ValueError("keys")
    if not whole(value["time"]) or not whole(value["running"]) or not (value["last"] is None or whole(value["last"])):
        raise ValueError("values")
    goal = value["goal"]
    if goal is not None and (type(goal) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", goal)):
        raise ValueError("goal")
    return value


class Box:
    def __init__(self, root: str, work: str, **told):
        self.root, self.work = Path(root), Path(work)
        for name in ("sock", "status", "keeper"):
            (self.root / name).mkdir()
        self.marker(keeper_writes(GOAL))
        (self.root / "ipc").mkdir()
        for name, text in (
            ("shmall", "256\n"),
            ("msgmni", "16\n"),
            ("msgmnb", "16384\n"),
            ("sem", "32\t1024\t32\t32\n"),
        ):
            (self.root / "ipc" / name).write_text(text)
        self.sock = str(self.root / "sock" / "box.sock")
        config = {
            "work": str(work),
            "sock_dir": str(self.root / "sock"),
            "status": str(self.root / "status"),
            "keeper": str(self.root / "keeper"),
            "shm": str(self.root / "no-shm"),
            "ipc": str(self.root / "ipc"),
            "uid": os.getuid(),
            "gid": os.getgid(),
            "work_max_gb": 4096,
        }
        config.update(told.pop("config", {}))
        self.told = json.dumps({**told, "config": config})
        self.proc: subprocess.Popen | None = None

    def marker(self, data: bytes) -> None:
        path = self.root / "keeper" / "goal.json"
        new = path.with_name("." + path.name + ".tmp")
        new.write_bytes(data)
        os.replace(new, path)

    def activity(self) -> dict:
        return keeper_reads((self.root / "status" / "activity.json").read_bytes())

    def start(self, ready: bool = True) -> "Box":
        env = {**os.environ, "BOX_TEST_OUTER": "from the server's environment"}
        self.proc = subprocess.Popen([sys.executable, str(RUNNER), self.told], env=env)
        self.until(lambda: os.path.exists(self.sock))
        if ready:
            self.until(lambda: self.health()["open"])
        return self

    def until(self, what, seconds: float = 10.0) -> None:
        end = time.monotonic() + seconds
        while not what():
            assert time.monotonic() < end, "it did not happen in time"
            time.sleep(0.05)

    def connect(self) -> socket.socket:
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(60)
        s.connect(self.sock)
        return s

    def send(self, **req) -> socket.socket:
        s = self.connect()
        data = json.dumps({"v": 1, **req}).encode()
        s.sendall(struct.pack(">I", len(data)) + data)
        return s

    def end(self) -> None:
        """As the end of the container: the server and everything below it."""
        from tests.box_server_runner import load

        module = load()
        while self.proc is not None and (left := module.below(self.proc.pid, module.processes())):
            os.kill(self.proc.pid, signal.SIGSTOP)
            for pid in left:
                module.kill(pid)
            if all(state_of(pid) in (None, "Z") for pid in left):
                break
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()

    def start_run(self, command, *, timeout=20, goal=GOAL, cwd=".", limits=None, task=1) -> socket.socket:
        return self.send(
            op="run",
            goal=goal,
            task=task,
            command=command,
            cwd=cwd,
            timeout=timeout,
            limits={**LIMITS, **(limits or {})},
        )

    def run(self, command, **kw) -> dict:
        return patient(lambda: answer(self.start_run(command, **kw)), lambda r: r.get("refused"))

    def health(self) -> dict:
        return answer(self.send(op="health"))

    def keep(self, path, goal=GOAL):
        return patient(lambda: self.keep_once(path, goal), lambda r: r)

    def keep_once(self, path, goal):
        s = self.send(op="keep", goal=goal, task=1, path=path)
        first = answer(s, close=False)
        if "refused" in first:
            return first["refused"]
        data = b""
        while len(data) < first["size"]:
            data += frame(s)
        assert s.recv(1) == b""
        return data


def patient(call, word):
    """Ask again for a moment while the answer is ``busy``, as the client does: a call that has answered may not have
    left its place yet."""
    for _ in range(5):
        if word(result := call()) != "busy":
            return result
        time.sleep(0.2)
    return call()


def exactly(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        piece = s.recv(n - len(data))
        if not piece:
            raise ConnectionError("closed")
        data += piece
    return data


def frame(s: socket.socket) -> bytes:
    return exactly(s, struct.unpack(">I", exactly(s, 4))[0])


def answer(s: socket.socket, close: bool = True) -> dict:
    try:
        return json.loads(frame(s))
    finally:
        if close:
            s.close()


@pytest.fixture
def make():
    """A box on a file system of its own (/dev/shm), or with its work folder where the test puts it."""
    made: list[tuple[Box, str, str]] = []

    def build(work: str | None = None, **told) -> Box:
        root = tempfile.mkdtemp(prefix="box", dir="/tmp")
        work = work or tempfile.mkdtemp(prefix="box", dir="/dev/shm")
        box = Box(root, work, **told)
        made.append((box, root, work))
        return box

    yield build
    for box, root, work in made:
        box.end()
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


@pytest.fixture
def box(make):
    return make().start()


def living(mark: str) -> list[str]:
    """The command lines of the processes that carry ``mark``."""
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit() and int(name) != os.getpid():
            try:
                line = Path(f"/proc/{name}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                continue
            if mark in line:
                found.append(line)
    return found


@pytest.fixture
def mark():
    return f"boxmark{uuid.uuid4().hex}"


# ---- a command --------------------------------------------------------------------------------------------------


def test_a_command_runs_in_the_work_folder_with_its_own_environment(box):
    (box.work / "t1").mkdir()
    r = box.run("pwd; env; echo to-err >&2; exit 3", cwd="t1", task=7)
    assert (r["exit"], r["ended"], r["err"]["head"]) == (3, None, "to-err\n")
    lines = r["out"]["head"].splitlines()
    assert lines[0] == str(box.work / "t1")
    env = dict(line.split("=", 1) for line in lines[1:])
    assert env.keys() - {"PWD", "SHLVL", "_"} == {
        "PATH", "HOME", "TMPDIR", "LANG", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
        "NO_PROXY", "no_proxy", "GIT_TERMINAL_PROMPT", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
    }  # fmt: skip
    assert env["HTTPS_PROXY"] == "http://t7:x@gate:3128"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1"
    assert env["PATH"].endswith(f":{box.work}/.home/.local/bin")
    assert env["HOME"] == str(box.work / ".home")


def test_a_command_holds_no_handle_but_its_streams(box):
    r = box.run("ls /proc/self/fd")
    assert r["out"]["head"].split() == ["0", "1", "2", "3"]  # 3 is ls reading the folder


def test_a_command_yields_to_the_rest_of_the_machine(box):
    r = box.run("nice; renice -n 0 -p $$; nice")
    assert r["out"]["head"].split()[0] == r["out"]["head"].split()[-1] == "15"


def test_a_child_that_is_still_this_program_cannot_be_traced(module):
    pid = os.fork()
    if pid == 0:
        module.not_traceable()
        os._exit(module._libc.prctl(3, 0, 0, 0, 0))  # PR_GET_DUMPABLE
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0


def test_a_command_ends_by_a_closed_pipe_as_in_a_shell(box):
    r = box.run("yes | head -n 1; echo ${PIPESTATUS[0]}")
    assert r["out"]["head"].split() == ["y", "141"]


def test_output_keeps_the_first_and_the_last_part(box):
    r = box.run("echo first; yes 0123456789 | head -c 30000000; echo last")
    out = r["out"]
    assert out["head"].startswith("first\n") and out["tail"].endswith("last\n")
    assert len(out["head"]) + len(out["tail"]) == 100_000
    assert out["dropped"] == 30_000_000 + 11 - 100_000


@pytest.mark.parametrize("cwd", ["../", "/", "link"])
def test_a_directory_outside_the_work_folder_is_refused(box, cwd):
    os.symlink("/", box.work / "link")
    r = box.run("pwd", cwd=cwd)
    assert r["exit"] == 127 and r["out"]["head"] == ""


LEFTOVERS = {
    "new session": "setsid python3 -c 'import time; time.sleep(300)' {m} >/dev/null 2>&1 & exit 0",
    "orphan that holds the pipe": "(setsid python3 -c 'import time; time.sleep(300)' {m} &) & exit 0",
    "daemon": (
        "python3 -c 'import os,time\nif os.fork(): os._exit(0)\nos.setsid()\nif os.fork(): os._exit(0)\n"
        "os.closerange(0,9); time.sleep(300)' {m}; exit 0"
    ),
    "respawning": "printf '#!/bin/bash\\nsleep 0.05\\nsetsid bash $0 $1 &\\n' > r.sh; bash r.sh {m} & sleep 0.5",
    "always a new one": (
        "python3 -c 'import os,time\nend=time.time()+20\n"
        "for _ in range(8):\n if os.fork()==0: break\nelse: os._exit(0)\n"
        "while time.time()<end:\n if os.fork(): os._exit(0)' {m} & sleep 0.3; exit 0"
    ),
    "always a new session": (
        "python3 -c 'import os,time\nend=time.time()+20\n"
        "for _ in range(8):\n if os.fork()==0: break\nelse: os._exit(0)\nwhile time.time()<end:\n"
        " if os.fork(): os._exit(0)\n os.setsid()' {m} & sleep 0.3; exit 0"
    ),
    "own reaper": (
        "python3 -c 'import ctypes,os,time\nctypes.CDLL(None).prctl(36,1,0,0,0)\n"
        "if os.fork()==0:\n os.setsid()\n if os.fork(): os._exit(0)\ntime.sleep(300)' {m} & sleep 0.5; exit 0"
    ),
}


def state_of(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except OSError:
        return None


def alive_below(proc: subprocess.Popen, module) -> list[int]:
    return [pid for pid in module.below(proc.pid, module.processes()) if state_of(pid) not in (None, "Z")]


@pytest.mark.parametrize("command", LEFTOVERS.values(), ids=LEFTOVERS.keys())
def test_nothing_of_a_command_outlives_it(box, module, mark, command):
    r = box.run(command.replace("{m}", mark))
    assert r.get("exit") == 0, (r, box.proc.poll(), len(living(mark)), os.cpu_count())
    assert living(mark) == []
    supervisors = {pid for pid, parent in module.processes().items() if parent == box.proc.pid}
    assert set(alive_below(box.proc, module)) <= supervisors  # one that just answered may still be leaving
    box.until(lambda: not alive_below(box.proc, module))


def in_a_supervisor(module, work) -> int:
    """``work`` in a process of its own that is the reaper of what it starts; 42 when it was true."""
    pid = os.fork()
    if pid == 0:
        ok = False
        try:
            module.subreaper()
            ok = work()
        finally:
            os._exit(42 if ok else 1)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def sleeper(*before) -> int:
    """A child that does ``before`` and sleeps; it is there when this returns."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        for step in before:
            step()
        os.write(w, b"x")
        time.sleep(60)
        os._exit(0)
    os.read(r, 1)
    return pid


def test_a_process_that_no_look_has_seen_is_still_waited_for(module, monkeypatch):
    """What was started while a look was under way is in none of the first looks, and lives on."""
    real, looks = module.look, []
    monkeypatch.setattr(module, "look", lambda: looks.append(1) or (real() if len(looks) > 10 else (0, False)))

    def work():
        sleeper()
        return module.sweep() and not module.has_children() and len(looks) > 10

    assert in_a_supervisor(module, work) == 42


def test_the_time_to_end_a_command_is_counted_in_looks_too(module, monkeypatch):
    """One look may take longer than the whole time, on a machine that is short of memory."""
    looks = []
    monkeypatch.setattr(module, "look", lambda: looks.append(1) or (1, False))
    monkeypatch.setattr(module, "has_children", lambda: True)
    monkeypatch.setattr(module, "reap", lambda most: {})
    assert module.sweep(0.0) is False and len(looks) == 3


def test_a_group_is_ended_as_a_whole_through_one_that_is_dead(module, monkeypatch):
    monkeypatch.setattr(module, "kill", lambda pid: None)

    def work():
        first = sleeper(os.setsid, sleeper)  # one more in its group
        os.kill(first, signal.SIGKILL)
        while state_of(first) != "Z":
            time.sleep(0.01)
        me = os.getpid()
        module.children = lambda pid: [first] if pid == me else []
        return module.sweep(5.0) and not module.has_children()

    assert in_a_supervisor(module, work) == 42


def test_the_group_of_the_supervisor_is_never_ended(module):
    def work():
        os.setsid()
        sleeper()
        other = sleeper(os.setsid)
        return module.sweep(5.0) and not os.path.exists(f"/proc/{other}")

    assert in_a_supervisor(module, work) == 42


@pytest.mark.parametrize("listed", [True, False], ids=["children listed", "children not listed"])
def test_what_is_deeper_is_ended_too(module, monkeypatch, listed):
    """Each process below is a group of its own and none of them is dead."""
    if not listed:
        monkeypatch.setattr(module, "children", lambda pid: [])

    def deeper(left):
        return lambda: sleeper(os.setsid, deeper(left - 1)) if left else None

    def work():
        sleeper(os.setsid, deeper(4))
        # Seen from here at once, though only the first is a child.
        module.kill, killed, real = lambda pid: killed.append(pid), [], module.kill
        os_killpg, module.os.killpg = module.os.killpg, lambda group, sig: None
        module.look()
        module.kill, module.os.killpg = real, os_killpg
        return len(set(killed)) == 5 and module.sweep(5.0) and not module.has_children()

    assert in_a_supervisor(module, work) == 42


def test_a_look_takes_the_newest_first_and_so_many(module, monkeypatch):
    killed, me = [], os.getpid()
    monkeypatch.setattr(module, "NEWEST", 3)
    monkeypatch.setattr(module, "children", lambda pid: [2**22 + n for n in range(1, 6)] if pid == me else [])
    monkeypatch.setattr(module, "kill", killed.append)
    assert module.look() == (5, False) and killed == [2**22 + 5, 2**22 + 4, 2**22 + 3]


def test_the_dead_keep_their_places_while_something_lives(module, monkeypatch):
    seen = iter([(5, True), (5, True), (module.MANY_DEAD + 1, True), (5, True), (5, False)])
    collected, looks = [], []
    monkeypatch.setattr(module, "look", lambda: looks.append(1) or next(seen))
    monkeypatch.setattr(module, "reap", lambda most: collected.append((len(looks), most)))
    monkeypatch.setattr(module, "has_children", lambda: len(looks) < 5)
    assert module.sweep() is True
    assert collected == [(3, 2 * (module.MANY_DEAD + 1)), (5, 1000)]


def test_dead_children_are_collected_so_many_at_a_time(module):
    def work():
        for _ in range(30):
            if os.fork() == 0:
                os._exit(0)
        while any(state_of(pid) != "Z" for pid in module.children(os.getpid())):
            time.sleep(0.01)
        return [len(module.reap(20)), len(module.reap(20)), len(module.reap(20))] == [20, 10, 0]

    assert in_a_supervisor(module, work) == 42


def test_many_other_processes_do_not_slow_the_end_of_a_command(module, monkeypatch):
    """A look asks for what is below this process only."""
    monkeypatch.setattr(module, "processes", lambda: 1 / 0)

    def work():
        sleeper(os.setsid)
        return module.look() == (1, True)

    if not os.path.exists(f"/proc/self/task/{os.getpid()}/children"):
        pytest.skip("this kernel does not list the children of a process")
    assert in_a_supervisor(module, work) == 42


def test_dead_orphans_are_collected_while_the_command_runs(box, module):
    s = box.start_run("for i in $(seq 2000); do (true &); done; touch done; sleep 20", timeout=60)
    box.until(lambda: (box.work / "done").exists(), 60)
    box.until(lambda: sum(state_of(pid) == "Z" for pid in module.below(box.proc.pid, module.processes())) < 50)
    s.close()


TRACE = (
    "python3 -c 'import ctypes,os,sys,time\nl=ctypes.CDLL(None,use_errno=True)\n"
    "l.ptrace.argtypes=[ctypes.c_long,ctypes.c_long,ctypes.c_void_p,ctypes.c_void_p]\n"
    "l.prctl(0x59616d61,ctypes.c_ulong(-1),0,0,0)\nme,other=sys.argv[1:]\n"
    'open(me+".new","w").write(str(os.getpid()))\nos.rename(me+".new",me)\n'
    "while not os.path.exists(other): time.sleep(0.05)\np=int(open(other).read())\n"
    "for what,pid,opt in ((0x4206,p,0x40),(16,p,0),(0,0,0)): print(l.ptrace(what,pid,None,opt),ctypes.get_errno())\n"
    "sys.stdout.flush()\ntime.sleep(300)' "
)


def test_no_command_traces_another_and_both_end_in_their_time(box):
    started = time.monotonic()
    two = [box.start_run(TRACE + names, timeout=3) for names in ("a b", "b a")]
    for r in (answer(s) for s in two):
        assert r["ended"] == "timeout" and r["out"]["head"].split() == ["-1", "1"] * 3, r
    assert time.monotonic() - started < 8
    assert box.run("true")["exit"] == 0


def verdict(module, arch: int, number: int) -> int:
    """What the rule says of one call: its instructions walked by hand, on any machine."""
    at, value = 0, 0
    while True:
        code, yes, no, k = module._NO_TRACE[at]
        at += 1
        if code == module._LOAD:
            value = {0: number, 4: arch}[k]
        elif code == module._RETURN:
            return k
        else:
            at += yes if (value == k if code == module._EQ else value >= k) else no


@pytest.mark.parametrize(
    ("arch", "passes", "refused"),
    [
        (0xC000003E, [0, 1, 100, 102, 335, 0x3FFFFFFF], [101, 0x40000000, 0x40000065, 0x40000209, 0xFFFFFFFF]),
        (0xC00000B7, [0, 101, 116, 118, 0x40000000], [117]),
        (0x40000003, [], [0, 26, 101, 117]),
        (0xC00000F3, [], [0, 101, 117]),
    ],
    ids=["x86-64", "arm64", "another", "one more"],
)
def test_the_rule_on_each_architecture(module, arch, passes, refused):
    assert {verdict(module, arch, n) for n in passes} <= {0x7FFF0000}
    assert {verdict(module, arch, n) for n in refused} == {0x00050001}


def test_a_command_may_not_take_the_rule_off_or_leave_it(box):
    r = box.run(
        TRACE.replace("time.sleep(300)", "pass").replace("'import", "'import subprocess,")
        + "a a; "
        + TRACE.replace("time.sleep(300)", "pass")
        + "a a"
    )
    assert r["out"]["head"].split() == ["-1", "1"] * 6
    assert "NoNewPrivs:\t1\nSeccomp:\t2" in box.run("cat /proc/self/status")["out"]["head"]


def test_a_command_gets_its_limits(box):
    r = box.run("ulimit -c; ulimit -f; ulimit -n; cat /proc/self/oom_score_adj")
    assert r["out"]["head"].split() == ["0", str((2 << 30) // 1024), "4096", "1000"]


def test_the_children_that_are_still_this_program_say_they_cannot_be_traced(make, tmp_path):
    log = tmp_path / "log"
    box = make(log_not_traceable=str(log)).start()
    (box.work / "f").write_text("x")
    assert box.run("true")["exit"] == 0 and log.read_text() == "x"
    assert box.keep("f") == b"x" and log.read_text() == "xx"


def test_a_process_whose_first_thread_is_dead_is_ended_too(box):
    r = box.run(
        "python3 -c 'import ctypes,threading,time\ndef go():\n while True:\n"
        '  open("ticks","a").write("x")\n  time.sleep(0.02)\n'
        "threading.Thread(target=go).start()\nctypes.CDLL(None).pthread_exit(None)' & sleep 1; exit 0"
    )
    ticks = os.path.getsize(box.work / "ticks")
    time.sleep(0.5)
    assert r["exit"] == 0 and ticks > 5 and os.path.getsize(box.work / "ticks") == ticks


def test_a_command_that_ignores_signals_ends_at_its_time(box, mark):
    started = time.monotonic()
    r = box.run(f"trap '' TERM INT HUP; while :; do sleep 1; : {mark}; done", timeout=1)
    assert (r["exit"], r["ended"]) == (None, "timeout")
    assert time.monotonic() - started < 5
    assert living(mark) == []


@pytest.mark.parametrize("how", ["close", "half", "byte"])
def test_the_end_of_the_connection_ends_the_command(box, mark, how):
    s = box.start_run(f"setsid python3 -c 'import time; time.sleep(300)' {mark} & sleep 300")
    box.until(lambda: living(mark))
    if how == "close":
        s.close()
    elif how == "half":
        s.shutdown(socket.SHUT_WR)
    else:
        s.sendall(b"x")
    box.until(lambda: not living(mark))
    if how != "close":
        assert answer(s)["ended"] == "cancelled"


def test_reading_what_is_left_of_a_stream_is_bounded(module):
    r, w = os.pipe()
    os.set_blocking(w, False)
    stop = threading.Event()

    def fill():
        while not stop.is_set():
            try:
                os.write(w, b"x" * 65536)
            except BlockingIOError:
                pass

    threads = [threading.Thread(target=fill) for _ in range(2)]
    [t.start() for t in threads]
    real = os.read
    try:

        def endless(fd, n):  # the writer is always ahead of the reader
            try:
                return real(fd, n)
            except BlockingIOError:
                return b"x"

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(module.os, "read", endless)
            started = time.monotonic()
            module.drain({r: module.Kept()}, 0.5)
            assert 0.4 < time.monotonic() - started < 3
    finally:
        stop.set()
        [t.join() for t in threads]
        os.close(r)
        os.close(w)


def test_the_server_ends_when_a_command_cannot_be_ended(make):
    box = make(never_clean=True).start()
    assert box.run("true")["refused"] == "lost"
    assert box.proc.wait(10) == 70
    assert box.activity()["running"] == 1  # the next server takes it for one that ended with this one


@pytest.mark.parametrize("how", ["killed", "failed"])
def test_the_server_ends_when_a_supervisor_ends_in_another_way(make, module, mark, how):
    box = make(supervisor_fails=how == "failed").start()
    s = box.start_run(f"python3 -c 'import time; time.sleep(20)' {mark}" if how == "killed" else "true")
    if how == "killed":
        box.until(lambda: living(mark))
        os.kill(next(pid for pid, parent in module.processes().items() if parent == box.proc.pid), signal.SIGKILL)
    with pytest.raises(ConnectionError):
        answer(s)
    assert box.proc.wait(10) == 70
    for pid in (int(p) for p in os.listdir("/proc") if p.isdigit()):  # the container's end, for this process
        with contextlib.suppress(OSError):
            if mark.encode() in Path(f"/proc/{pid}/cmdline").read_bytes() and pid != os.getpid():
                module.kill(pid)


# ---- places and limits ------------------------------------------------------------------------------------------


def test_health_and_keep_have_places_of_their_own(box):
    (box.work / "f").write_text("kept")
    two = {"commands": 2}
    runs = [box.start_run("sleep 30", limits=two) for _ in range(2)]
    box.until(lambda: box.health()["commands"] == 2)
    assert box.run("true", limits=two)["refused"] == "busy"
    assert box.run("echo third", limits={"commands": 3})["out"]["head"] == "third\n"  # the limit is the request's
    assert box.health()["open"] and box.keep("f") == b"kept"
    [s.close() for s in runs]


def test_a_server_that_cannot_start_a_process_says_busy_and_stays(make):
    box = make(cannot_fork=True).start()
    (box.work / "f").write_text("x")
    assert box.run("true")["refused"] == "busy"
    assert box.keep("f") == "busy"
    assert box.health()["open"]


def test_a_command_can_repair_what_a_command_took_away(box):
    assert box.run("rmdir .home; touch .home; chmod 000 /dev/null 2>/dev/null; ls -d .home")["exit"] == 0
    assert box.run("rm .home")["exit"] == 0
    for mode in ("000", "300", "500", "600"):
        assert box.run(f"chmod {mode} {box.work}")["exit"] == 0
        assert box.run("ls >/dev/null && touch t$RANDOM && echo again")["out"]["head"].split() == ["again"], mode
    assert (box.work / ".home").is_dir()


def test_the_longest_command(box):
    assert box.run("true " + "x" * (131_071 - 5))["exit"] == 0
    assert box.run("true " + "x" * (131_072 - 5))["refused"] == "bad_request"
    assert box.run("true " + chr(0xE9) * 65_533)["exit"] == 0
    assert box.run("true " + chr(0xE9) * 65_534)["refused"] == "bad_request"
    assert box.run("echo " + chr(0xD800))["refused"] == "bad_request"


def test_more_connections_than_places_to_wait_are_closed(box):
    held = [box.connect() for _ in range(16)]
    time.sleep(0.5)
    with pytest.raises(OSError):
        box.health()
    [s.close() for s in held]
    time.sleep(1)
    assert box.run("true")["exit"] == 0


@pytest.mark.parametrize("floor", ["floor_mb", "work_floor_mb"])
def test_below_the_floor_only_rm_runs(box, floor):
    (box.work / "big").write_text("x")
    limits = {floor: 1 << 24}
    assert box.run("echo no", limits=limits)["refused"] == "disk"
    for command in ("rm big; echo no", "rm big && echo no", "rm $(echo big)", "rm big\necho no", "rmdir x", "rm `x`"):
        assert box.run(command, limits=limits)["refused"] == "disk"
    assert (box.work / "big").exists()
    assert box.run("rm -rf big*", limits=limits)["exit"] == 0
    assert not (box.work / "big").exists()


def test_a_command_that_takes_the_space_below_the_floor_is_ended(box):
    v = os.statvfs(box.work)
    free = v.f_bavail * v.f_frsize >> 20
    r = box.run("head -c 60000000 /dev/zero > big; sleep 20", limits={"work_floor_mb": free - 40})
    assert (r["exit"], r["ended"]) == (None, "disk")


BAD = [
    {"op": "run"},
    {"op": "read"},
    {"op": "write"},
    {"op": "health", "more": 1},
    {"op": "health", "v": 2},
    {"op": ["health"]},
    {"op": "keep", "goal": GOAL, "task": 1, "path": "a\0b"},
    {"op": "keep", "goal": "../x", "task": 1, "path": "a"},
    *(
        {"op": "run", "goal": GOAL, "task": 1, "command": "true", "cwd": ".", "timeout": 5, "limits": LIMITS, **change}
        for change in (
            {"timeout": 0},
            {"timeout": 1801},
            {"timeout": True},
            {"timeout": "5"},
            {"task": 0},
            {"task": 1.0},
            {"command": ["true"]},
            {"command": "a\0b"},
            {"limits": {"commands": 4}},
            {"limits": {**LIMITS, "commands": 9}},
            {"limits": {**LIMITS, "floor_mb": -1}},
            {"limits": {**LIMITS, "x": 1}},
        )
    ),
]


@pytest.mark.parametrize("req", BAD, ids=lambda r: json.dumps(r)[:60])
def test_a_request_that_is_not_exactly_one_of_the_three_is_refused(module, req):
    with pytest.raises(module.BadRequest):
        module.parse(json.dumps({"v": 1, **req}).encode())


@pytest.mark.parametrize(
    "raw", [struct.pack(">I", (1 << 20) + 1), b"\0\0\0\x05hello", struct.pack(">I", 2) + b"{}more", b"\0\0\0\x02[]"]
)
def test_a_bad_frame_is_refused(box, raw):
    s = box.connect()
    s.sendall(raw)
    s.settimeout(3)  # at once, not when its time to send is over
    assert answer(s)["refused"] == "bad_request"
    assert box.health()["open"]


def test_a_frame_that_never_ends_is_refused_and_holds_nobody_up(make):
    box = make(numbers={"REQUEST_SECONDS": 0.5}).start()
    s = box.connect()
    s.sendall(b"\0\0")
    assert box.health()["open"]
    assert answer(s)["refused"] == "bad_request"


def test_the_socket_is_its_owners_alone(box):
    assert os.stat(box.sock).st_mode & 0o777 == 0o600


# ---- when it is closed ------------------------------------------------------------------------------------------


def test_closed_from_the_start_until_the_first_checks_have_passed(make):
    box = make()
    go = box.root / "go"
    told = json.loads(box.told)
    box.told = json.dumps({**told, "wait_for": str(go)})
    (box.root / "status" / "box.json").write_text('{"v": 1, "open": true, "why": []}')
    box.start(ready=False)
    assert json.loads((box.root / "status" / "box.json").read_text())["open"] is False
    assert box.health()["why"] == ["not_checked"]
    assert box.run("true") == {"v": 1, "refused": "closed", "why": ["not_checked"]}
    go.touch()
    box.until(lambda: box.health()["open"])
    assert box.run("true")["exit"] == 0
    box.until(lambda: json.loads((box.root / "status" / "box.json").read_text())["open"])


def test_closed_while_a_check_fails(make):
    box = make(network=["canary"]).start(ready=False)
    box.until(lambda: box.health()["why"] == ["canary"])
    assert box.run("true")["why"] == ["canary"]


def test_a_failed_round_is_tried_again_soon(make):
    box = make(network=["gate"], numbers={"CHECK_AGAIN": 0.2, "CHECK_AGE": 1.0}).start(ready=False)
    box.until(lambda: box.health()["why"] == ["gate"])
    time.sleep(1.5)
    assert box.health()["why"] == ["gate"]  # rounds go on: none of them is old


def test_closed_when_a_round_after_a_good_one_says_nothing(make, tmp_path):
    flag = tmp_path / "flag"
    box = make(breaks_after=str(flag), numbers={"CHECK_EVERY": 0.3}).start()
    flag.touch()
    box.until(lambda: box.health()["why"] == ["not_checked"])


def test_closed_when_the_checks_are_old_or_do_not_end(make):
    box = make(numbers={"CHECK_AGE": 1.0}).start()
    box.until(lambda: box.health()["why"] == ["not_checked"])
    assert box.run("true")["refused"] == "closed"
    stuck = make(wait_for="/nonexistent/never", numbers={"CHECK_SECONDS": 0.5}).start(ready=False)
    time.sleep(1.5)
    assert stuck.health()["why"] == ["not_checked"]


def test_closed_while_the_work_folder_is_no_file_system_of_its_own(make):
    box = make(work=tempfile.mkdtemp(prefix="box", dir="/tmp")).start(ready=False)
    box.until(lambda: box.health()["why"] == ["work"])
    assert box.run("true") == {"v": 1, "refused": "closed", "why": ["work"]}


def test_the_work_file_system_is_told_by_its_device_and_its_size(module, tmp_path):
    with tempfile.TemporaryDirectory(dir="/dev/shm") as work:

        def cfg(**kw):
            here = str(tmp_path)
            told = {"work": work, "sock_dir": here, "status": here, "keeper": here, "work_max_gb": 4096, **kw}
            return module.Config(**told)

        assert module.own_file_system(cfg())
        assert not module.own_file_system(cfg(work_max_gb=0))  # no host value
        for other in ("sock_dir", "status", "keeper", "tmp"):  # another path, the same device
            with tempfile.TemporaryDirectory(dir="/dev/shm") as beside:
                assert not module.own_file_system(cfg(**{other: beside}))


def test_the_size_of_the_work_file_system_is_bounded(module, tmp_path, monkeypatch):
    here = str(tmp_path)
    with tempfile.TemporaryDirectory(dir="/dev/shm") as work:
        cfg = module.Config(work=work, sock_dir=here, status=here, keeper=here, work_max_gb=10)
        real = os.statvfs(work)

        def sized(blocks):
            fields = list(real)
            fields[1], fields[2] = 4096, blocks  # f_frsize, f_blocks
            return lambda path: os.statvfs_result(fields)

        monkeypatch.setattr(module.os, "statvfs", sized((10 << 30) // 4096))
        assert module.own_file_system(cfg)
        monkeypatch.setattr(module.os, "statvfs", sized((10 << 30) // 4096 + 1))
        assert not module.own_file_system(cfg)


def test_closed_while_the_goal_is_not_on_a_read_only_mount(make):
    box = make(read_only=False).start(ready=False)
    box.until(lambda: box.health()["why"] == ["goal"])
    assert box.run("true")["why"] == ["goal"]


def test_the_goal_is_the_keepers_word_and_not_a_file_of_the_work_folder(box):
    other = "3f0c2f4e-0000-4000-8000-000000000002"
    for name in (".goal", "goal", "goal.json"):
        (box.work / name).write_bytes(keeper_writes(other))
    assert box.run("true", goal=other)["refused"] == "wrong_goal"
    assert box.keep("goal", goal=other) == "wrong_goal"
    assert box.run("true")["exit"] == 0
    marker = box.root / "keeper" / "goal.json"
    marker.unlink()
    assert box.run("true")["refused"] == "wrong_goal"
    os.symlink(box.work / "goal.json", marker)
    assert box.run("true", goal=other)["refused"] == "wrong_goal"
    marker.unlink()
    os.mkfifo(marker)
    assert box.run("true")["refused"] == "wrong_goal"
    marker.unlink()
    box.marker(keeper_writes(other))
    assert box.run("true", goal=other)["exit"] == 0


NOT_A_MARKER = [
    b"",
    b"g12",
    b"[]",
    b"\xff",
    keeper_writes(GOAL) + b" " * 4096,
    keeper_writes(GOAL, "changing"),
    keeper_writes(None, "changing"),
    keeper_writes(None, "none"),
    keeper_writes(None, "error"),
    keeper_writes(None, "ready"),
    keeper_writes(GOAL.upper().replace("0", "G")),
    keeper_writes(GOAL).replace(b'"v":1', b'"v":2'),
    keeper_writes(GOAL).replace(b'"v":1', b'"v":true'),
    keeper_writes(GOAL).replace(b'"v":1', b'"v":1.0'),
    keeper_writes(GOAL).replace(b'"v":1,', b'"v":1,"v":1,'),
    keeper_writes(GOAL).replace(b"1790000000", b"1790000000.5"),
    keeper_writes(GOAL).replace(b"1790000000", b"-1"),
    keeper_writes(GOAL).replace(b"1790000000", b"NaN"),
    keeper_writes(GOAL).replace(b"1790000000", b"null"),
    keeper_writes(GOAL).replace(b'"time":1790000000', b'"time":1790000000,"x":1'),
    keeper_writes(GOAL).replace(b',"time":1790000000', b""),
]


@pytest.mark.parametrize("data", NOT_A_MARKER, ids=lambda d: d[:80].decode("latin1"))
def test_a_marker_that_is_not_exactly_the_keepers_names_no_goal(module, tmp_path, data):
    cfg = module.Config(keeper=str(tmp_path))
    (tmp_path / "goal.json").write_bytes(keeper_writes(GOAL))
    assert module.current_goal(cfg) == GOAL
    (tmp_path / "goal.json").write_bytes(data)
    assert module.current_goal(cfg) is None


# ---- what the keeper reads --------------------------------------------------------------------------------------


def test_the_activity_says_what_runs_and_when_it_last_did(make):
    box = make()
    (box.root / "status" / "activity.json").write_text('{"v": 1, "time": 5, "running": 0, "last": null, "goal": null}')
    box.start()
    box.until(lambda: box.activity()["goal"] == GOAL)
    assert box.activity()["running"] == 0 and box.activity()["last"] is None
    assert box.run("true", goal="g12")["refused"] == "wrong_goal"
    assert box.activity()["last"] is None  # a call that was refused is no command
    before = int(time.time())
    two = [box.start_run("sleep 30") for _ in range(2)]
    box.until(lambda: box.activity()["running"] == 2)
    time.sleep(1.1)
    [s.close() for s in two]
    box.until(lambda: box.activity()["running"] == 0)
    assert box.activity()["last"] >= before + 1
    (box.work / "f").write_text("x")
    last = box.activity()["last"]
    time.sleep(1.1)
    assert box.keep("f") == b"x" and box.health()["open"]
    assert box.activity()["last"] == last


def test_the_activity_counts_a_command_before_its_process_is_there(make, tmp_path):
    box = make(copy_before_start=str(tmp_path / "copy")).start()
    before = int(time.time())
    assert box.run("true")["exit"] == 0
    seen = keeper_reads((tmp_path / "copy").read_bytes())
    assert seen["running"] == 1 and seen["last"] >= before and seen["goal"] == GOAL


def test_the_activity_is_written_anew_and_kept_over_a_restart(make):
    box = make(numbers={"ACTIVITY_EVERY": 1.0})
    (box.root / "status" / "activity.json").write_text('{"v": 1, "time": 5, "running": 0, "last": 7, "goal": null}')
    box.start()
    assert box.activity()["last"] == 7
    first = box.activity()["time"]
    box.until(lambda: box.activity()["time"] > first)


@pytest.mark.parametrize(
    "old",
    [
        '{"v": 1, "time": 5, "running": 1, "last": 7, "goal": null}',
        '{"v": 1, "time": 5, "running": 0, "last": 7.5, "goal": null}',
        '{"v": 1, "time": 5, "running": 0, "goal": null}',
        '{"v": 1, "time": 5, "run',
        "",
        None,
    ],
)
def test_a_command_that_ended_with_the_server_counts_as_the_last(make, old):
    box = make()
    if old is not None:
        (box.root / "status" / "activity.json").write_text(old)
    before = int(time.time())
    box.start()
    assert box.activity()["running"] == 0 and box.activity()["last"] >= before


def test_a_command_waits_for_its_count_and_then_reads_the_goal_again(make, mark):
    box = make(changes_when_counted=keeper_writes(None, "changing").decode()).start()
    assert box.run(f"touch {mark}")["refused"] == "wrong_goal"
    assert not (box.work / mark).exists()
    box.until(lambda: box.activity()["running"] == 0 and box.activity()["goal"] is None)


@pytest.mark.parametrize(
    ("name", "text", "ok"),
    [
        ("shmall", "256", True),
        ("shmall", "257", False),
        ("msgmni", "64", True),
        ("msgmni", "65", False),
        ("msgmnb", "65536", True),
        ("msgmnb", "65537", False),
        ("sem", "32 8192 32 32", True),
        ("sem", "32 8193 32 32", False),
        ("sem", "", False),
        ("shmall", None, False),
    ],
)
def test_memory_that_outlives_its_process_is_bounded(module, tmp_path, name, text, ok):
    if os.sysconf("SC_PAGE_SIZE") != 4096:
        pytest.skip("pages of another size")
    for file, small in (("shmall", "1"), ("msgmni", "16"), ("msgmnb", "16384"), ("sem", "32 32 32 32")):
        (tmp_path / file).write_text(small)
    cfg = module.Config(shm=str(tmp_path / "none"), ipc=str(tmp_path), work="/", keeper="/")
    assert "shm" not in module.standing_problems(cfg)
    if text is None:
        (tmp_path / name).unlink()
    else:
        (tmp_path / name).write_text(text)
    assert ("shm" not in module.standing_problems(cfg)) is ok


def test_closed_while_shared_memory_is_larger_than_stated(make):
    box = make(config={"shm": "/dev/shm"}).start(ready=False)
    box.until(lambda: box.health()["why"] == ["shm"])
    assert box.run("true")["why"] == ["shm"]


def test_no_command_starts_while_the_activity_cannot_be_written(box, mark):
    os.chmod(box.root / "status", 0o500)
    try:
        assert box.run(f"touch {mark}") == {"v": 1, "refused": "closed", "why": ["activity"]}
    finally:
        os.chmod(box.root / "status", 0o700)
    assert not (box.work / mark).exists()
    assert box.run("true")["exit"] == 0


# ---- the network checks -----------------------------------------------------------------------------------------


def test_the_canary_passes_only_when_nothing_comes_back(module, monkeypatch):
    cfg = module.Config(canary_port=22)
    monkeypatch.setattr(module, "gateways", lambda: ["192.0.2.1", "198.51.100.1"])
    for said, passes in (
        (("timeout", "timeout"), True),
        (("timeout", "answered"), False),
        (("open", "timeout"), False),
    ):
        told = iter(said)
        monkeypatch.setattr(module, "connects", lambda host, port, told=told: next(told))
        assert module.canary_closed(cfg) is passes
    monkeypatch.setattr(module, "gateways", lambda: [])
    assert module.canary_closed(cfg) is False


@pytest.mark.parametrize(("said", "passes"), [("answered", True), ("timeout", True), ("open", False)])
def test_an_outside_address_passes_unless_it_connects(module, monkeypatch, said, passes):
    monkeypatch.setattr(module, "connects", lambda host, port: said)
    assert module.public_closed(module.Config(probe_public="203.0.113.1:443")) is passes


@pytest.mark.parametrize(
    "value",
    ["", ":443", "203.0.113.1", "203.0.113.1:", "203.0.113.1:0", "203.0.113.1:65536", "name.example:443", "203.0.1:80"],
)
def test_an_outside_address_that_is_none_fails(module, monkeypatch, value):
    monkeypatch.setattr(module, "connects", lambda host, port: "timeout")
    assert "public" in module.network_problems(module.Config(probe_public=value))


def test_an_outside_name_passes_unless_it_resolves(module, monkeypatch):
    cfg = module.Config(probe_name="name.example")

    def fails(*a):
        raise socket.gaierror

    monkeypatch.setattr(module.socket, "getaddrinfo", fails)
    assert module.name_closed(cfg) is True
    monkeypatch.setattr(module.socket, "getaddrinfo", lambda *a: [1])
    assert module.name_closed(cfg) is False


@pytest.mark.parametrize(
    ("reply", "passes"),
    [
        (b"HTTP/1.1 403 gate: server\r\nX-Gate: server\r\nContent-Length: 0\r\n\r\n", True),
        (b"HTTP/1.1 403 gate: starting\r\nX-Gate: starting\r\n\r\n", False),
        (b"HTTP/1.1 403 gate: off\r\nX-Gate: off\r\n\r\n", False),
        (b"HTTP/1.1 403 x\r\n\r\n", False),
        (b"HTTP/1.1 200 ok\r\nX-Gate: server\r\n\r\n", False),
        (b"", False),
    ],
)
def test_the_gate_passes_only_when_it_refuses_the_server_as_that(module, reply, passes):
    with socket.create_server(("127.0.0.1", 0)) as s:
        asked = []

        def serve():
            c, _ = s.accept()
            asked.append(c.recv(200))
            c.sendall(reply)
            c.close()

        t = threading.Thread(target=serve)
        t.start()
        cfg = module.Config(server="192.0.2.9", canary_port=22, gate=f"127.0.0.1:{s.getsockname()[1]}")
        assert module.gate_refuses(cfg) is passes
        t.join()
        assert asked[0].startswith(b"CONNECT 192.0.2.9:22 HTTP/1.1\r\n")


def test_git_asks_the_relay_only_while_a_code_host_is_named(module):
    plain = module.command_env(module.Config(), 7)
    assert plain["GIT_CONFIG_COUNT"] == "1" and "GIT_CONFIG_KEY_1" not in plain
    assert plain["NO_PROXY"] == plain["no_proxy"] == "localhost,127.0.0.1"
    env = module.command_env(module.Config.from_env({"BOX_CODE_HOST": "code.example"}), 7)
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("safe.directory", "*")
    assert env["GIT_CONFIG_KEY_1"] == "url.http://relay:8080/.insteadOf"
    assert env["GIT_CONFIG_VALUE_1"] == "https://code.example/"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,relay"
    git = {"GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1"}
    assert set(env) - set(plain) == git  # and no other git setting: none that sends a password of its own accord
    for bad in (
        "",
        "code",
        "CODE.example",
        "code.example/x",
        "a b.example",
        "-a.example",
        "code.example:443",
        "a\n.example",
    ):
        assert module.Config.from_env({"BOX_CODE_HOST": bad}).code_host == "", bad


def test_the_code_hosts_pattern_is_the_relays(module):
    relay = (Path(module.__file__).parent / "relay.py").read_text(encoding="utf-8")
    assert f'_HOST = re.compile(r"{module._HOST.pattern}")' in relay


def test_a_check_without_its_host_value_fails(module):
    assert module.network_problems(module.Config()) == ["canary", "public", "name", "gate"]
    assert module.Config.from_env({}).work_max_gb == 0
    assert module.Config.from_env({"BOX_WORK_MAX_GB": "x", "BOX_CANARY_PORT": "22"}).canary_port == 22


def test_what_comes_back_tells_a_drop_from_an_answer(module, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert module.connects("127.0.0.1", port) == "open"
    assert module.connects("127.0.0.1", port) == "answered"
    with socket.socket() as full:  # a listener whose queue is full answers nothing
        full.bind(("127.0.0.1", 0))
        full.listen(0)
        monkeypatch.setattr(module, "CONNECT_SECONDS", 0.5)
        held = []
        for _ in range(4):
            c = socket.socket()
            c.setblocking(False)
            c.connect_ex(full.getsockname())
            held.append(c)
        time.sleep(0.2)
        assert module.connects(*full.getsockname()) == "timeout"
        [c.close() for c in held]


# ---- one file out -----------------------------------------------------------------------------------------------


def test_a_kept_file_comes_whole_up_to_its_limit(box):
    most = os.urandom(10 * 1024 * 1024)
    (box.work / "most").write_bytes(most)
    (box.work / "more").write_bytes(most + b"x")
    (box.work / "empty").write_bytes(b"")
    (box.work / "d").mkdir()
    (box.work / "d" / "f").write_text("below")
    assert box.keep("most") == most
    assert box.keep("more") == "too_large"
    assert box.keep("empty") == b""
    assert box.keep("./d//f") == box.keep(str(box.work / "d" / "f")) == b"below"


def test_only_a_regular_file_of_the_work_folder_is_kept(box):
    (box.work / "f").write_text("x")
    (box.work / "d").mkdir()
    (box.work / "d" / "f").write_text("x")
    os.symlink("f", box.work / "link")
    os.symlink("d", box.work / "dirlink")
    os.mkfifo(box.work / "pipe")
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(box.work / "s"))
    assert box.keep("link") == "not_regular"
    assert box.keep("d") == box.keep("pipe") == "not_regular"
    for path in ("dirlink/f", "missing", "../x", "d/../f", "/etc/hostname", "", ".", "s", str(box.work)):
        assert box.keep(path) in ("no_file", "not_regular"), path
    assert box.health()["open"]
    s.close()


def test_a_kept_file_is_given_while_the_box_is_closed(make):
    box = make(network=["canary"]).start(ready=False)
    (box.work / "f").write_text("x")
    assert box.keep("f") == b"x"
