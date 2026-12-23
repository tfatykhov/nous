"""Pictures of a computer that Nous uses through a connected service, for the owner's chat (F127).

The pictures a call's result brings are kept. After a call that brought none, the service is asked once for its
screen, beside the turn: the turn never waits for it, a call of Nous goes first, and a picture that fails is a line in
the debug log. Nothing here reaches the model, the tool-call record or the ledger. The pictures lie beside the chat's
attachments, in a folder of their own outside the workspace.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)

EVERY_SECONDS = 2.0  # between two pictures the service is asked for
ASK_SECONDS = 5.0  # how long one may take
PAUSE_SECONDS = 30.0  # after one that failed: the service can still be busy with it
PER_REPLY = 60
KEEP_DAYS = 7
JPEG_QUALITY = 60
_FOLDER = re.compile(r"screen-[0-9a-f]{12}")


class GaveWay(Exception):
    """A call of Nous ended the picture."""


class Lost(Exception):
    """The connection ended while the picture was taken."""


@dataclass
class _Row:
    """One row of pictures in the steps: its folder and how many it holds."""

    run: str
    count: int = 0


@dataclass
class _Screen:
    row: _Row | None = None
    due: bool = False  # a call has run since the last picture
    next: float = 0.0
    off: bool = False  # no more are asked for in this reply
    task: asyncio.Task[None] | None = None


@dataclass
class Screens:
    """The pictures of one reply. ``place`` gives the run a call's pictures go to, ``view`` hears of each picture and
    ``live`` says whether the reply is still being made."""

    root: Path
    place: Callable[[str | None], str | None]
    view: Callable[[str, int, tuple[int, int]], None]
    live: Callable[[], bool]
    may_ask: Callable[[str], bool] = lambda tool: False  # whether this turn may call the tool; the runner sets it
    _screens: dict[str, _Screen] = field(default_factory=dict)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)
    _writing: asyncio.Lock = field(default_factory=asyncio.Lock)
    _kept: int = 0
    _broken: bool = False  # they cannot be stored: no more in this reply

    def begin(self, service: str) -> None:
        """A call to ``service`` starts."""
        screen = self._screens.setdefault(service, _Screen())
        run = self.place(screen.row and screen.row.run)
        if run and (screen.row is None or screen.row.run != run):
            screen.row = _Row(run)

    def end(
        self,
        service: str,
        pictures: list[str],
        ask: Callable[[], Awaitable[str | None]],
        idle: asyncio.Event,
        *,
        lost_element: bool = False,
    ) -> None:
        """The call has ended with ``pictures`` (base64). ``ask`` takes one, None when there is none to be had;
        ``idle`` is set while no call to the service runs or waits. ``lost_element``: it failed because the service
        does not know an element any more, which a picture asked for before may have caused."""
        screen = self._screens[service]
        screen.off = screen.off or (lost_element and screen.next > 0)
        if screen.row is None:
            return
        screen.due = not pictures
        if pictures:
            self._start(self._keep(screen.row, pictures))
        elif screen.task is None or screen.task.done():
            screen.task = self._start(self._follow(screen, ask, idle))

    def _start(self, work: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _follow(
        self, screen: _Screen, ask: Callable[[], Awaitable[str | None]], idle: asyncio.Event
    ) -> None:
        clock = asyncio.get_running_loop().time
        while screen.due and not screen.off and not self._broken and self._kept < PER_REPLY and self.live():
            if (early := screen.next - clock()) > 0:
                await asyncio.sleep(early)
                continue
            if not idle.is_set():
                await idle.wait()
                continue
            screen.due, screen.next, row = False, clock() + EVERY_SECONDS, screen.row
            try:
                picture = await ask()
            except GaveWay:
                screen.due = True
            except Lost:
                logger.debug("no picture of a computer: the connection ended")
                screen.off = True  # the picture may be why
            except Exception as exc:
                logger.debug("no picture of a computer (%s)", type(exc).__name__)
                screen.due, screen.next = True, clock() + PAUSE_SECONDS
            else:
                if picture and row:
                    await self._keep(row, [picture])

    async def _keep(self, row: _Row, pictures: list[str]) -> None:
        async with self._writing:  # in the order they were taken
            for picture in pictures:
                if self._broken or self._kept >= PER_REPLY:
                    return
                try:
                    size = await asyncio.to_thread(_write, self.root / row.run, row.count + 1, picture)
                except OSError as exc:
                    self._broken = True
                    logger.warning("Pictures of a computer cannot be stored (%s)", type(exc).__name__)
                    return
                except Exception as exc:
                    logger.debug("a picture of a computer was not kept (%s)", type(exc).__name__)
                    continue
                row.count += 1
                self._kept += 1
                self.view(row.run, row.count, size)


def _write(folder: Path, n: int, picture: str) -> tuple[int, int]:
    """Keep the picture. Its width and height."""
    from PIL import Image

    out = io.BytesIO()
    # Encoded by nous.mcp_client.images: a PNG or JPEG of at most 1568 pixels a side.
    image = Image.open(io.BytesIO(base64.b64decode(picture))).convert("RGB")
    image.save(out, format="JPEG", quality=JPEG_QUALITY)
    # The folder above them is the volume: when it is missing, that is an error here.
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    (folder / f"view-{n:03d}.jpg").write_bytes(out.getvalue())
    return image.size


def new_run() -> str:
    """The name of a new row of pictures. A browser run's has no "screen-": `prune_runs` cleans those up."""
    return f"screen-{uuid4().hex[:12]}"


def sweep(root: Path) -> None:
    """Delete the rows of pictures older than KEEP_DAYS."""
    cutoff = time.time() - KEEP_DAYS * 86_400
    try:
        folders = [p for p in root.iterdir() if _FOLDER.fullmatch(p.name) and p.is_dir() and not p.is_symlink()]
    except OSError:  # no pictures yet
        return
    for folder in folders:
        try:
            old = folder.stat().st_mtime < cutoff
        except OSError:
            continue
        if old:
            shutil.rmtree(folder, ignore_errors=True)
