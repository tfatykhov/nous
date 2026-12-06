"""A client of one box's command server.

There is no other way for a command of the box to run: a call that does not reach the server raises, and nothing runs
in its place. What a raise means:

- ``BoxRefused``: the server answered that it did not start the command, and why; also a request that cannot be sent
  (``bad_request``);
- ``BoxDown``: the server was not reached; nothing was sent, so nothing was run;
- ``BoxLost``: the request was sent and no complete answer came (the box went away, the time was up, the answer was
  none of the server's). What the command did is not known.

A call that is cancelled closes its connection at once, which ends the command.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
from collections.abc import Awaitable, Callable, Sequence

from nous.box import protocol

CONNECT_SECONDS = 5.0
SHORT_SECONDS = 30.0  # all but run
BUSY_TRIES, BUSY_SECONDS = 5, 0.1  # a call that has just answered may hold its place a moment longer
GRACE_SECONDS = 20.0  # beyond the command's own time: ending it, and the answer's way back


class BoxError(Exception):
    """A call of the box that gave no result."""


class BoxRefused(BoxError):
    def __init__(self, code: str, why: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.code = code
        self.why = why


class BoxDown(BoxError):
    """The server was not reached. Nothing was run."""


class BoxLost(BoxError):
    """The request was sent and no complete answer came. The outcome is not known."""


async def _frame(reader: asyncio.StreamReader, longest: int) -> bytes:
    size = struct.unpack(">I", await reader.readexactly(4))[0]
    if size > longest:
        raise protocol.ProtocolError("a frame that is too large")
    return await reader.readexactly(size)


class BoxClient:
    def __init__(self, path: str) -> None:
        self._path = path

    async def run(
        self, command: str, *, goal: str, task: int, timeout: int, cwd: str = ".", limits: protocol.Limits | None = None
    ) -> protocol.RunResult:
        """Run one shell command in the box and wait for its end. Raises BoxError."""
        try:
            request = protocol.run_request(
                goal=goal, task=task, command=command, cwd=cwd, timeout=timeout, limits=limits or protocol.Limits()
            )
        except ValueError as exc:
            raise BoxRefused("bad_request") from exc

        async def answer(reader: asyncio.StreamReader) -> protocol.RunResult | protocol.Refused:
            return protocol.read_run(await _frame(reader, protocol.MAX_ANSWER))

        return await self._call(request, answer, timeout + GRACE_SECONDS)

    async def keep(self, path: str, *, goal: str, task: int, sink=None) -> bytes | int:
        """The bytes of one regular file of the box, at most ``protocol.MAX_KEEP``. Raises BoxError."""
        try:
            request = protocol.keep_request(goal=goal, task=task, path=path)
        except ValueError as exc:
            raise BoxRefused("bad_request") from exc

        async def answer(reader: asyncio.StreamReader) -> bytes | protocol.Refused:
            size = protocol.read_keep(await _frame(reader, protocol.MAX_ANSWER))
            if isinstance(size, protocol.Refused):
                return size
            data = bytearray()
            received = 0
            while received < size:
                piece = await _frame(reader, min(protocol.KEEP_PIECE, size - received))
                if not piece:
                    raise protocol.ProtocolError("an empty piece")
                if sink is None:
                    data.extend(piece)
                else:
                    sink.write(piece)
                received += len(piece)
            return bytes(data) if sink is None else received

        return await self._call(request, answer, SHORT_SECONDS)

    async def run_relay(
        self,
        command: str,
        *,
        goal: str,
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
        limits: protocol.Limits | None = None,
    ) -> protocol.RunResult:
        if isinstance(methods, (str, bytes)):
            raise BoxRefused("bad_request")
        methods = tuple(methods)
        if methods and (
            allow_get or len(methods) > 32
            or (methods != ("*",) and (
                not all(map(protocol.relay_http_method, methods)) or len(set(methods)) != len(methods)
            ))
        ):
            raise BoxRefused("bad_request")
        try:
            request = protocol.run_request(
                goal=goal,
                task=task,
                command=command,
                cwd=cwd,
                timeout=timeout,
                limits=limits or protocol.Limits(),
                relay={
                    "id": goal_id,
                    "key_env": key_env,
                    "base_env": base_env,
                    "auth_header": auth_header,
                    **({"allow_get": True} if allow_get else {}),
                    **({"methods": methods} if methods else {}),
                },
            )
        except ValueError as exc:
            raise BoxRefused("bad_request") from exc

        async def relay(reader, writer):
            forwarded = False
            header = await _frame(reader, protocol.MAX_ANSWER)
            while True:
                args = protocol.read_relay_request(header, allow_get=allow_get, methods=methods)
                if args is None:
                    result = protocol.read_run(header)
                    if forwarded and isinstance(result, protocol.Refused):
                        raise BoxLost("relay closed after transmission")
                    return result
                path, size = args[:2]
                body = await _frame(reader, size)
                if len(body) != size:
                    raise protocol.ProtocolError("invalid relay body size")
                if size and not methods:
                    protocol.check_relay_body(body, size)
                forwarded = True
                # The supervisor can end the command while the provider is still answering.
                # Watch the socket concurrently so that its end cancels the pending forward.
                metadata = {"method": args[2], "content_type": args[3]} if methods else {}
                pending = asyncio.ensure_future(forward(path, body or None, **metadata))
                next_frame = asyncio.create_task(_frame(reader, protocol.MAX_ANSWER))
                try:
                    done, _ = await asyncio.wait((pending, next_frame), return_when=asyncio.FIRST_COMPLETED)
                    if next_frame in done:
                        header = next_frame.result()
                        if protocol.read_relay_request(header, allow_get=allow_get, methods=methods) is not None:
                            raise protocol.ProtocolError("overlapping relay requests")
                    else:
                        try:
                            reply = protocol.relay_reply(*pending.result())
                        except Exception:
                            reply = protocol.relay_reply(502, "application/json", b'{"error":"request refused"}')
                        writer.write(reply)
                        await writer.drain()
                        header = await next_frame
                finally:
                    next_frame.cancel()
                    pending.cancel()
                    await asyncio.gather(pending, next_frame, return_exceptions=True)

        return await self._once(request, relay, timeout + GRACE_SECONDS, duplex=True)

    async def hold(self, goal: str, goal_id: str) -> None:
        """Have the box hold ``goal``. Raises BoxError; nothing is run by it."""

        async def answer(reader: asyncio.StreamReader) -> protocol.Refused | None:
            return protocol.read_hold(await _frame(reader, protocol.MAX_ANSWER), goal)

        await self._call(protocol.hold_request(goal=goal, goal_id=goal_id), answer, SHORT_SECONDS)

    async def put(
        self,
        data: bytes,
        *,
        goal: str,
        goal_id: str,
        task: int,
        name: str,
        authorize: Callable[[], Awaitable[None]],
        limits: protocol.Limits | None = None,
    ) -> None:
        """Publish only after the server confirms the upload and the caller rechecks the live grant."""
        try:
            request = protocol.put_request(
                goal=goal,
                goal_id=goal_id,
                task=task,
                name=name,
                size=len(data),
                digest=hashlib.sha256(data).hexdigest(),
                limits=limits or protocol.Limits(),
            )
        except ValueError as exc:
            raise BoxRefused("bad_request") from exc

        async def upload(reader, writer):
            if refused := protocol.read_put(await _frame(reader, 1024), "ready"):
                return refused
            for start in range(0, len(data), protocol.KEEP_PIECE):
                writer.write(protocol.frame(data[start : start + protocol.KEEP_PIECE]))
                await writer.drain()
            if refused := protocol.read_put(await _frame(reader, 1024), "received"):
                return refused
            try:
                await authorize()
            except Exception as exc:
                raise BoxRefused("closed") from exc
            writer.write(protocol.frame(b"commit"))
            await writer.drain()
            if protocol.read_put(await _frame(reader, 1024), "stored"):
                raise BoxLost("service file publication was not confirmed")
            return None

        await self._once(request, upload, SHORT_SECONDS, duplex=True)

    async def health(self) -> protocol.Health:
        """Whether the server takes commands now. Raises BoxError."""

        async def answer(reader: asyncio.StreamReader) -> protocol.Health | protocol.Refused:
            return protocol.read_health(await _frame(reader, protocol.MAX_ANSWER))

        return await self._call(protocol.health_request(), answer, SHORT_SECONDS)

    async def _call(self, request: bytes, answer, seconds: float):
        for _ in range(BUSY_TRIES):
            try:
                return await self._once(request, answer, seconds)
            except BoxRefused as exc:
                if exc.code != "busy":
                    raise
            await asyncio.sleep(BUSY_SECONDS)
        return await self._once(request, answer, seconds)

    async def _once(self, request: bytes, answer, seconds: float, *, duplex: bool = False):
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(self._path), CONNECT_SECONDS)
        except (OSError, TimeoutError) as exc:
            raise BoxDown(type(exc).__name__) from exc
        try:
            async with asyncio.timeout(seconds):
                writer.write(request)
                await writer.drain()
                result = await (answer(reader, writer) if duplex else answer(reader))
        except (OSError, TimeoutError, asyncio.IncompleteReadError, protocol.ProtocolError) as exc:
            raise BoxLost(type(exc).__name__) from exc
        finally:
            writer.transport.abort()
        if isinstance(result, protocol.Refused):
            raise BoxLost("lost") if result.code == "lost" else BoxRefused(result.code, result.why)
        return result
