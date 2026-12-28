"""Ordered delivery. HTTPS requests never run inside a database transaction."""

import asyncio
import logging
import random
import re
import secrets
import time
from collections import deque
from contextlib import suppress
from datetime import timedelta

from sqlalchemy import select
from starlette.responses import JSONResponse

from nous.peers.ledger import active, events, mismatch, now
from nous.peers.pairing import Pairing, digest
from nous.peers.protocol import UPGRADE, WAITING, key, read, wire
from nous.peers.transport import LIMIT, Offline, Refused
from nous.storage.models import Peer, PeerEvent

log = logging.getLogger(__name__)


class Delivery(Pairing):
    def __init__(self, db, settings, guard):
        super().__init__(db, settings, guard)
        self.requests = {}
        self.job = {}
        self.next_probe = {}

    async def endpoint(self, request):
        try:
            status, result = await self.receive(request)
            if status == 200 and request.headers.get("x-nous-operation") == "close" and self.turns:
                await self.turns.refresh()
        except Refused:
            status, result = 400, {}
        except Exception as exc:
            log.warning("Peer request failed (%s)", type(exc).__name__)
            status, result = 503, {}
        return JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})

    async def receive(self, request):
        auth = re.fullmatch(r"Bearer ([a-zA-Z0-9_-]{12,43})", request.headers.get("authorization", ""))
        if not auth or not self.enabled():
            return 403, {}
        token = auth[1]
        connection = key(request.headers.get("x-nous-connection"))
        operation = request.headers.get("x-nous-operation")
        if operation in {"pair", "confirm"}:
            result = await self.pairing_request(request, operation, connection, token)
            if operation == "confirm" and self.turns and result[0] == 200:
                await self.turns.refresh()
            return result

        proof = digest(token)
        async with self.db.session() as s:
            peer = await s.get(Peer, (self.agent, connection))
            if not peer or not peer.incoming or not secrets.compare_digest(peer.incoming, proof):
                return 403, {}
        window = self.requests.setdefault(connection, deque(maxlen=30))
        if len(window) == 30 and time.monotonic() - window[0] < 60 and operation != "close":
            return 429, {}
        window.append(time.monotonic())
        async with asyncio.timeout(5):
            data = await read(request, LIMIT)
        async with self.locked(connection) as (s, root, peer):
            if not secrets.compare_digest(peer.incoming, proof):
                return 403, {}
            if operation == "close":
                await self.forget(s, root, peer)
                return 200, {}
            if peer.state == "paused":
                return 409, {}
            if peer.version != 1:
                return 426, {}
            if operation == "deliver":
                return await self.accept(s, root, peer, data)
            if operation == "probe":
                if data.get("position") != peer.received:
                    return mismatch(peer)
                return 200, {"position": peer.received}
            return 400, {}

    async def disconnect(self, connection):
        async with self.locked(connection) as (s, root, peer):
            # Snapshot the sealed fields for one final call, after both local credentials are gone.
            saved = Peer(**{k: getattr(peer, k) for k in ("agent_id", "id", "origin", "key_id", "nonce", "sealed")})
            await self.forget(s, root, peer)
        with suppress(TimeoutError, Offline, Refused):
            async with asyncio.timeout(3):
                await self.send(saved, "close", {})

    async def dispatch(self, connection):
        async with self.locked(connection) as (s, root, peer):
            if peer.state != "connected" or peer.retry_at and peer.retry_at > now():
                return
            if peer.version != 1:
                peer.notice = UPGRADE
                return
            head = await s.scalar(
                events(peer)
                .where(
                    PeerEvent.outgoing,
                    (PeerEvent.status == "waiting") | ((PeerEvent.status == "approval") & PeerEvent.seq.is_not(None)),
                )
                .order_by(
                    PeerEvent.seq.nulls_last(),
                    PeerEvent.kind != "withdraw",  # a pause that holds a draft does not hold what is taken back
                    PeerEvent.created,
                    PeerEvent.id,
                )
                .limit(1)
            )
            if head:
                if head.status == "approval":
                    return
                if head.kind != "withdraw":
                    if not active(root, peer) or (peer.mode != "auto" and not head.approved):
                        return
                packet = wire(head)
                if packet.digest() != head.digest:
                    mismatch(peer)
                    return
                if head.seq is None:
                    peer.sent += 1
                    head.seq = peer.sent
                    packet = wire(head)
                    head.digest = packet.digest()
                op, payload, expected = "deliver", packet.model_dump(mode="json"), packet.ack()
            else:
                if time.monotonic() < self.next_probe.get(connection, 0) or not active(root, peer):
                    return
                op, payload = "probe", {"position": peer.sent}
                expected = payload
        try:
            status, data = await self.send(peer, op, payload)
        except Offline:
            status, data = 503, {}
        except Refused:
            status, data = 403, {}

        async with self.locked(connection) as (s, root, peer):
            if peer.state != "connected":
                return
            if status == 409:
                mismatch(peer)
                return
            if status == 403:
                peer.state, peer.notice = "paused", "Connection refused. Disconnect and pair again."
                return
            if status != 200 or data != expected:
                peer.failures += 1
                delay = min(900, 2 ** min(peer.failures, 10) + random.uniform(0, 2))
                peer.retry_at = now() + timedelta(seconds=delay)
                peer.notice = {
                    404: UPGRADE,
                    426: UPGRADE,
                    423: "Paused on the other Nous.",
                    429: "Delivery limit reached. Waiting.",
                }.get(status, WAITING)
                return
            peer.failures, peer.retry_at, peer.notice = 0, None, ""
            self.next_probe[connection] = time.monotonic() + 300
            if head:
                row = await s.get(PeerEvent, (self.agent, connection, head.id))
                if row.status in {"approval", "waiting"}:
                    if row.status == "approval":
                        from nous.peers.decisions import expire

                        await expire(s, root, [n for n, v in root.pending.items() if str(row.id) in v.get("ids", [])])
                    row.status = "delivered"
                    if row.kind == "withdraw":
                        target = await s.get(PeerEvent, (self.agent, connection, row.target))
                        target.status = "withdrawn"

    async def tick(self, connection):
        try:
            await self.dispatch(connection)
        except Refused:
            pass  # disconnected during the call
        except Exception as exc:
            log.warning("Peer delivery failed (%s)", type(exc).__name__)

    async def run(self):
        # At most ten independent slots. A stalled address cannot block another person's queue.
        try:
            while True:
                try:
                    self.pending_now()
                    async with self.db.session() as s:
                        queued = select(PeerEvent.peer_id).where(
                            PeerEvent.agent_id == self.agent, PeerEvent.outgoing, PeerEvent.status == "waiting"
                        )
                        current = dict(
                            (await s.execute(self.peers().with_only_columns(Peer.id, Peer.id.in_(queued)))).all()
                        )
                    for old in self.job.keys() - current.keys():
                        if self.job[old].done():
                            del self.job[old]
                            self.requests.pop(old, None)
                            self.next_probe.pop(old, None)
                    for connection, waiting in current.items():
                        if not waiting and time.monotonic() < self.next_probe.get(connection, 0):
                            continue
                        if connection not in self.job or self.job[connection].done():
                            self.job[connection] = asyncio.create_task(self.tick(connection))
                except Exception as exc:
                    log.warning("Peer queue unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(3 if self.job else 15)
        finally:
            for task in self.job.values():
                task.cancel()
            await asyncio.gather(*self.job.values(), return_exceptions=True)
