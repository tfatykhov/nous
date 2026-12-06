"""The boxes of this server, and the one a goal's call goes to.

A box holds one goal at a time (``box/server.py``). ``Places.held`` finds the one that holds the goal, or has one take
it: an empty one first, else the one that was idle longest, which gives up what it held and starts again. Until that is
done the caller is told ``busy``, as while all places are taken, and asks again: in each of these cases nothing was
started. The same goes for a box that ended by itself, for the goal it held. A box that does not come back, or whose
checks do not pass, is said as that after ``STARTING_SECONDS``.

What a raise means is as in ``client.py``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from nous.box import protocol
from nous.box.client import BoxClient, BoxDown, BoxLost, BoxRefused

STARTING_SECONDS = 60.0
HEALTH_SECONDS = 5.0
NOT_CHECKED = ("not_checked",)


@dataclass
class _Box:
    client: BoxClient
    goal: str = ""  # the last one that was held here, or for which another was given up
    began: float = 0.0  # when that was first so, or when the box was last seen to start again
    up: bool = False  # whether it answered when it was last asked

    def starts(self, goal: str | None = None) -> bool:
        """Whether this box may still be starting, for ``goal`` when one is named."""
        return bool(self.goal) and goal in (None, self.goal) and time.monotonic() - self.began < STARTING_SECONDS

    def note(self, goal: str, fresh: bool = False) -> None:
        """It is ``goal``'s. ``fresh``: it held none, so it may have started just now."""
        if fresh or self.goal != goal:
            self.goal, self.began = goal, time.monotonic()

    def seen(self, up: bool) -> None:
        """It answered, or did not: one that no longer does may be starting again."""
        if self.up and not up:
            self.began = time.monotonic()
        self.up = up


@dataclass(frozen=True)
class Held:
    """A box that holds a goal, for one call."""

    box: _Box
    goal: str

    async def run(
        self, command: str, *, task: int, timeout: int, cwd: str = ".", limits: protocol.Limits | None = None
    ) -> protocol.RunResult:
        """``BoxClient.run`` for the goal."""
        call = self.box.client.run(command, goal=self.goal, task=task, timeout=timeout, cwd=cwd, limits=limits)
        return await self._called(call)

    async def keep(self, path: str, *, task: int, sink=None) -> bytes | int:
        """``BoxClient.keep`` for the goal."""
        return await self._called(
            self.box.client.keep(path, goal=self.goal, task=task, **({"sink": sink} if sink is not None else {}))
        )

    async def run_relay(
        self,
        command: str,
        *,
        task: int,
        timeout: int,
        cwd: str,
        goal_id: str,
        key_env: str,
        base_env: str,
        auth_header: str,
        forward: Callable[..., Awaitable[tuple[int, str, bytes]]],
        allow_get: bool = False,
        methods: Sequence[str] = (),
    ) -> protocol.RunResult:
        return await self._called(
            self.box.client.run_relay(
                command,
                goal=self.goal,
                task=task,
                timeout=timeout,
                cwd=cwd,
                goal_id=goal_id,
                key_env=key_env,
                base_env=base_env,
                auth_header=auth_header,
                forward=forward,
                allow_get=allow_get,
                **({"methods": methods} if methods else {}),
            )
        )

    async def put(
        self, data: bytes, *, goal_id: str, task: int, name: str, authorize: Callable[[], Awaitable[None]]
    ) -> None:
        await self._called(
            self.box.client.put(data, goal=self.goal, goal_id=goal_id, task=task, name=name, authorize=authorize)
        )

    async def _called[T](self, call: Awaitable[T]) -> T:
        try:
            return await call
        except BoxRefused as exc:
            starting = exc.code == "closed" and exc.why == NOT_CHECKED and self.box.starts(self.goal)
            if starting or exc.code in ("switching", "wrong_goal"):  # it was given up since it was held
                raise BoxRefused("busy") from exc
            raise
        except BoxDown as exc:
            if self.box.starts(self.goal):
                raise BoxRefused("busy") from exc
            raise


class Places:
    """The boxes, one client each. The lock covers the choice and ``hold``, not the length of a call."""

    def __init__(self, clients: Sequence[BoxClient]) -> None:
        self._boxes = [_Box(client) for client in clients]
        self._lock = asyncio.Lock()

    async def held(self, goal: str, goal_id: str) -> Held:
        """A box that holds ``goal``. Raises BoxError; ``busy`` when the caller may ask again."""
        async with self._lock:
            box, fresh = await self._choose(goal)
            try:
                await box.client.hold(goal, goal_id)
            except BoxRefused as exc:
                if exc.code == "switching":
                    box.note(goal)
                if exc.code in ("switching", "taken"):
                    raise BoxRefused("busy") from exc
                raise
            except (BoxDown, BoxLost) as exc:  # to hold a goal runs nothing
                if box.starts(goal):
                    raise BoxRefused("busy") from exc
                raise BoxDown("hold") from exc
            box.note(goal, fresh)
            return Held(box, goal)

    async def _choose(self, goal: str) -> tuple[_Box, bool]:
        """The box to ask, and whether it holds no goal."""
        seen = await asyncio.gather(*(self._health(box) for box in self._boxes))
        there = [(box, health) for box, health in zip(self._boxes, seen, strict=True) if health is not None]
        for box, health in there:
            if health.goal == goal:
                return box, False
        if any(health is None and box.starts(goal) for box, health in zip(self._boxes, seen, strict=True)):
            raise BoxRefused("busy")  # one was given up for this goal and comes back in a moment
        if not there:
            raise BoxRefused("busy") if any(box.starts() for box in self._boxes) else BoxDown("no box")
        free = [(box, health) for box, health in there if not health.goal]
        if free:
            return min(free, key=lambda pair: not pair[1].open)[0], True
        idle = [(box, health) for box, health in there if not health.commands]
        if not idle:
            raise BoxRefused("busy")
        return max(idle, key=lambda pair: pair[1].idle)[0], False

    async def _health(self, box: _Box) -> protocol.Health | None:
        try:
            async with asyncio.timeout(HEALTH_SECONDS):
                health = await box.client.health()
        except (BoxDown, BoxLost, BoxRefused, TimeoutError):
            health = None
        box.seen(health is not None)
        return health
