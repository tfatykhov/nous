"""F125: which box a goal's call goes to, with stand-ins and with the real server."""

import asyncio
import shutil
import sys
import tempfile
import threading
import time

import pytest

from nous.box import places, protocol
from nous.box.client import BoxClient, BoxDown, BoxLost, BoxRefused
from nous.box.places import Places

linux = pytest.mark.skipif(sys.platform != "linux", reason="the box's server runs on Linux only")
IDS = {"g12": "3f0c2f4e-0000-4000-8000-000000000001", "g13": "3f0c2f4e-0000-4000-8000-000000000002"}
IDS["g14"] = "3f0c2f4e-0000-4000-8000-000000000003"
RAN = protocol.RunResult(0, None, protocol.Stream("", "", 0), protocol.Stream("", "", 0))


class Client:
    """A box as its client sees it."""

    def __init__(self, goal="", commands=0, idle=0, open=True, hold=None, run=None, health=None):
        self.goal, self.commands, self.idle, self.open = goal, commands, idle, open
        self.answers = {"hold": hold, "run": run, "health": health}
        self.held, self.ran = [], []

    def _raise(self, what):
        if isinstance(self.answers[what], Exception):
            raise self.answers[what]

    async def health(self):
        await asyncio.sleep(0)
        self._raise("health")
        return protocol.Health(self.open, (), self.goal, self.commands, self.idle)

    async def hold(self, goal, goal_id):
        self.held.append((goal, goal_id))
        await asyncio.sleep(0)
        self._raise("hold")
        if self.goal not in ("", goal):
            raise BoxRefused("taken")
        self.goal = goal

    async def run(self, command, *, goal, **kw):
        self.ran.append((command, goal))
        self._raise("run")
        return RAN

    async def keep(self, path, *, goal, **kw):
        self._raise("run")
        return b"x"


def of(*clients) -> Places:
    return Places(clients)


async def run(p: Places, goal="g12", command="true"):
    return await (await p.held(goal, IDS[goal])).run(command, task=1, timeout=5)


async def code(call) -> str:
    with pytest.raises(BoxRefused) as caught:
        await call
    return caught.value.code


async def test_the_box_that_holds_the_goal_then_an_empty_one_then_the_one_idle_longest():
    cases = (
        ([Client("g13", idle=900), Client("g12")], 1),
        ([Client("g13", idle=900), Client("")], 1),
        ([Client("", open=False), Client("")], 1),
        ([Client("", open=False), Client("g13", idle=900)], 0),
    )
    for clients, chosen in cases:
        assert await run(of(*clients)) == RAN
        assert [bool(c.ran) for c in clients] == [n == chosen for n in range(2)]
        assert clients[chosen].held == [("g12", IDS["g12"])]
    clients = [Client("g13", idle=200), Client("g14", idle=300)]
    assert await code(run(of(*clients))) == "busy"
    assert [c.held for c in clients] == [[], [("g12", IDS["g12"])]]
    clients = [Client("g13", commands=1, idle=0), Client("g14", commands=1)]
    assert await code(run(of(*clients))) == "busy" and not clients[0].held + clients[1].held


async def test_a_box_that_is_not_there_is_left_out():
    for gone in (BoxDown("x"), BoxLost("x"), BoxRefused("switching")):
        clients = [Client(health=gone), Client("")]
        assert await run(of(*clients)) == RAN and clients[1].ran
    with pytest.raises(BoxDown):
        await run(of(Client(health=BoxDown("x")), Client(health=BoxDown("x"))))


async def test_a_box_that_hangs_does_not_hold_the_others_up(monkeypatch):
    monkeypatch.setattr(places, "HEALTH_SECONDS", 0.05)
    hangs = Client()

    async def health():
        await asyncio.sleep(60)

    hangs.health = health
    assert await asyncio.wait_for(run(of(hangs, Client(""))), 2) == RAN


@pytest.mark.parametrize("word", ["taken", "switching"])
async def test_a_box_that_is_being_given_up_is_busy(word):
    client = Client("g13", idle=900, hold=BoxRefused(word))
    assert await code(run(of(client))) == "busy" and not client.ran


@pytest.mark.parametrize("word", ["closed", "other_goal", "bad_request"])
async def test_another_refusal_of_the_hold_is_said(word):
    assert await code(run(of(Client(hold=BoxRefused(word))))) == word


async def test_a_hold_that_was_not_answered_ran_nothing():
    for gone in (BoxDown("x"), BoxLost("x")):
        with pytest.raises(BoxDown):
            await run(of(Client(hold=gone)))


async def test_a_box_that_was_given_up_for_the_goal_is_busy_until_its_time_is_over(monkeypatch):
    box, other = Client("g13", idle=900, hold=BoxRefused("switching")), Client("g14", idle=300)
    p = of(box, other)
    assert await code(run(p)) == "busy"
    box.answers["health"] = BoxDown("x")  # it is starting again
    assert await code(run(p)) == "busy" and not other.held  # no second one is given up for it
    other.answers["health"] = BoxDown("x")
    assert await code(run(p, "g14")) == "busy"  # nor is another goal told that nobody is there
    now = time.monotonic() + places.STARTING_SECONDS + 1
    monkeypatch.setattr(places.time, "monotonic", lambda: now)
    with pytest.raises(BoxDown):
        await run(p)
    other.answers["health"] = None
    assert await code(run(p)) == "busy" and other.held  # now the other one is asked


async def test_a_box_whose_first_checks_run_is_busy_until_its_time_is_over(monkeypatch):
    starting, broken = BoxRefused("closed", ("not_checked",)), BoxRefused("closed", ("not_checked", "work"))
    p = of(client := Client(run=starting))
    assert await code(run(p)) == "busy"
    assert await code((await p.held("g12", IDS["g12"])).keep("f", task=1)) == "busy"
    client.answers["run"] = broken
    assert await code(run(p)) == "closed"
    client.answers["run"] = starting
    now = time.monotonic() + places.STARTING_SECONDS + 1
    monkeypatch.setattr(places.time, "monotonic", lambda: now)
    assert await code(run(p)) == "closed"  # it was asked for again and again: the window does not move


async def test_a_box_that_ended_by_itself_is_waited_for_as_one_that_starts(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(places.time, "monotonic", lambda: now[0])
    p = of(client := Client())
    assert await run(p) == RAN
    now[0] += 3600
    assert await run(p) == RAN
    client.answers["health"], client.goal = BoxDown("x"), ""  # it ended, for want of memory
    for _ in range(2):
        assert await code(run(p)) == "busy"
        now[0] += 1
    client.answers.update(health=None, run=BoxRefused("closed", ("not_checked",)))
    assert await code(run(p)) == "busy"
    client.answers["run"] = None
    assert await run(p) == RAN
    now[0] += 3600
    assert await run(p) == RAN
    client.answers["health"] = BoxDown("x")  # and once more, this time for good
    assert await code(run(p)) == "busy"
    now[0] += places.STARTING_SECONDS - 1
    assert await code(run(p)) == "busy"
    now[0] += 2  # it was asked again and again: the window does not move
    with pytest.raises(BoxDown):
        await run(p)


async def test_a_box_that_came_back_before_anybody_asked_is_waited_for(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(places.time, "monotonic", lambda: now[0])
    p = of(client := Client())
    assert await run(p) == RAN
    now[0] += 3600
    client.goal, client.answers["run"] = "", BoxRefused("closed", ("not_checked",))
    assert await code(run(p)) == "busy"
    now[0] += places.STARTING_SECONDS + 1
    assert await code(run(p)) == "closed"


async def test_a_box_that_never_answered_is_not_waited_for():
    with pytest.raises(BoxDown):
        await run(of(Client("g12", health=BoxDown("x"))))


@pytest.mark.parametrize("word", ["wrong_goal", "switching"])
async def test_a_box_that_was_given_up_after_the_hold_is_busy(word):
    assert await code(run(of(Client(run=BoxRefused(word))))) == "busy"


async def test_a_box_that_goes_away_after_the_hold():
    p = of(client := Client(run=BoxDown("x")))
    assert await code(run(p)) == "busy"  # it was held a moment ago: it may be starting
    client.answers["run"] = BoxLost("x")
    with pytest.raises(BoxLost):  # sent and not answered: not known
        await run(p)


async def test_two_goals_that_come_at_once_get_a_box_each():
    clients = [Client(), Client()]
    p = of(*clients)
    await asyncio.gather(*(run(p, goal) for goal in ("g12", "g13") * 20))
    assert {c.goal for c in clients} == {"g12", "g13"}
    for c in clients:
        assert {goal for _command, goal in c.ran} == {c.goal} and len(c.ran) == 20


# ---- with the real server ---------------------------------------------------------------------------------------


class Container:
    """The server, started again when it ends by itself, as the container is."""

    def __init__(self, tmp: str, work: str, number: int, **told):
        from tests.test_box_server import Box

        self.server = Box(tmp, work, config={"number": number}, **told)
        self.starts, self.stop = 0, threading.Event()
        self.server.start(ready=False)
        self.thread = threading.Thread(target=self.watch)
        self.thread.start()

    def watch(self):
        while not self.stop.is_set():
            if self.server.proc.poll() == 0:
                time.sleep(0.3)
                if not self.stop.is_set():
                    self.starts += 1
                    self.server.start(ready=False)
            time.sleep(0.02)

    def end(self):
        self.stop.set()
        self.thread.join()
        self.server.end()


@pytest.fixture
def boxes():
    made, folders = [], []

    def build(count, work=None, **told):
        work = work or tempfile.mkdtemp(prefix="box", dir="/dev/shm")
        folders.append(work)
        for number in range(1, count + 1):
            folders.append(tempfile.mkdtemp(prefix="box", dir="/tmp"))
            made.append(Container(folders[-1], work, number, **told))
        return made, Places([BoxClient(c.server.sock) for c in made])

    yield build
    for c in made:
        c.end()
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


LIMITS = protocol.Limits(commands=2, floor_mb=0, work_floor_mb=0)


async def patiently(p: Places, goal: str, command: str, seconds: float = 30):
    """A command that asks again while the boxes are busy, and how often that was."""
    end, waits = time.monotonic() + seconds, 0
    while True:
        try:
            held = await p.held(goal, IDS[goal])
            return (await held.run(command, task=1, timeout=20, limits=LIMITS)), waits
        except BoxRefused as exc:
            assert exc.code == "busy", exc.code  # the only word a starting or changing box has
            assert time.monotonic() < end, "it never became free"
        waits += 1
        await asyncio.sleep(0.1)


@linux
async def test_two_goals_take_turns_in_one_box_and_each_runs(boxes):
    made, p = await asyncio.to_thread(boxes, 1, numbers={"HOLD_SECONDS": 0.5})
    said = []

    async def work(goal, times):
        for n in range(times):
            result, _ = await patiently(p, goal, f"echo {goal} {n} >> log; pwd")
            assert result.exit == 0 and f"/{goal}/files" in result.out.head
            said.append(goal)
            await asyncio.sleep(0.8)

    await asyncio.wait_for(asyncio.gather(work("g12", 3), work("g13", 3)), 60)
    assert sorted(said) == ["g12"] * 3 + ["g13"] * 3 and made[0].starts >= 1
    base = made[0].server.base
    assert (base / "g12/files/log").read_text() == "g12 0\ng12 1\ng12 2\n"
    assert (base / "g13/files/log").read_text() == "g13 0\ng13 1\ng13 2\n"


@linux
async def test_three_goals_and_two_boxes_all_run_while_the_first_checks_take_time(boxes, tmp_path):
    made, p = await asyncio.to_thread(boxes, 2, numbers={"HOLD_SECONDS": 0.5}, network_seconds=0.7)
    results = await asyncio.wait_for(
        asyncio.gather(*(patiently(p, goal, "sleep 0.5; pwd", 60) for goal in ("g12", "g13", "g14"))), 90
    )
    assert [r.exit for r, _ in results] == [0, 0, 0]
    assert results[0][1] > 0  # the first one waited for the checks, and was not told that the box is closed
    assert {c.server.place()["box"] for c in made} == {1, 2}


@linux
async def test_a_command_at_work_is_not_ended_for_another_goal(boxes):
    made, p = await asyncio.to_thread(boxes, 1, numbers={"HOLD_SECONDS": 0.1})
    first = asyncio.create_task(patiently(p, "g12", "sleep 2; echo whole"))
    await asyncio.sleep(0.7)
    second, waits = await patiently(p, "g13", "echo second")
    assert (await first)[0].out.head == "whole\n" and second.out.head == "second\n" and waits > 5


@linux
async def test_a_box_that_never_comes_back_is_said_as_that(boxes, monkeypatch):
    made, p = await asyncio.to_thread(boxes, 1, numbers={"HOLD_SECONDS": 0.1})
    assert (await patiently(p, "g12", "true"))[0].exit == 0
    await asyncio.sleep(0.3)
    made[0].stop.set()
    assert await code(run(p, "g13")) == "busy"
    await asyncio.to_thread(made[0].server.proc.wait, 10)
    assert await code(run(p, "g13")) == "busy"
    now = time.monotonic() + places.STARTING_SECONDS + 1
    monkeypatch.setattr(places.time, "monotonic", lambda: now)
    with pytest.raises(BoxDown):
        await run(p, "g13")
