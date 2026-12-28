"""Short local transactions. No HTTPS or model call may hold the per-installation lock."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from nous.peers.protocol import ORDER, Packet, wire
from nous.peers.transport import Refused
from nous.storage.models import MemberSharing, Peer, PeerEvent


def now():
    return datetime.now(UTC)


def events(peer):
    return select(PeerEvent).where(PeerEvent.agent_id == peer.agent_id, PeerEvent.peer_id == peer.id)


def active(root, peer):
    return peer and peer.state == "connected" and peer.version == 1 and not root.paused and peer.mode != "off"


def require(root, peer):
    if not active(root, peer):
        raise Refused("This connection is not available.")


def allow_name(name):
    if (
        not name
        or len(name) > 60
        or not all(c.isalnum() or c in " '-()" for c in name)
        or not any(c.isalnum() for c in name)
    ):
        raise Refused("Give the person a short name using letters or numbers.")


def clean(peer):
    peer.state = "disconnected"
    peer.incoming = peer.key_id = peer.nonce = peer.sealed = None
    peer.notice = ""


def mismatch(peer):
    peer.state = "paused"
    peer.notice = ORDER
    return 409, {}


async def limits(s, peer, event):
    """Account separately in each direction. Withdrawals do not consume the conversation allowance."""
    if event.kind == "withdraw":
        return
    base = (
        select(func.count())
        .select_from(PeerEvent)
        .where(
            PeerEvent.agent_id == peer.agent_id,
            PeerEvent.outgoing == event.outgoing,
            PeerEvent.kind != "withdraw",
            PeerEvent.seq.is_not(None) | (PeerEvent.status == "waiting"),
        )
    )
    today = base.where(PeerEvent.created >= now().replace(hour=0, minute=0, second=0, microsecond=0))
    if (
        await s.scalar(today) >= 60
        or await s.scalar(today.where(PeerEvent.peer_id == peer.id)) >= 20
        or await s.scalar(base.where(PeerEvent.peer_id == peer.id, PeerEvent.topic == event.topic)) >= 3
    ):
        raise Refused("Message limit reached for today or this topic.")


async def target_of(s, peer, event):
    if not event.target:
        return None
    target = await s.get(PeerEvent, (peer.agent_id, peer.id, event.target))
    if target and target.topic == event.topic and target.body:
        if event.kind == "withdraw" and event.outgoing == target.outgoing and target.kind != "withdraw":
            return target
        if event.kind == "answer" and event.outgoing != target.outgoing and target.kind == "question":
            if not await s.scalar(
                events(peer).where(
                    PeerEvent.target == target.id,
                    PeerEvent.kind == "answer",
                    PeerEvent.seq.is_not(None) | (PeerEvent.status == "waiting"),
                )
            ):
                return target
    raise Refused("That message is no longer available.")


async def enqueue(s, root, peer, event):
    """Called under the same lock as the decision to send. No user-supplied transport fields."""
    if event.kind != "withdraw":
        require(root, peer)
        if peer.mode != "auto" and not event.approved:
            raise Refused("Approval required.")
    elif peer.state != "connected" or not event.approved:
        raise Refused("Cannot take this back.")
    if event.peer_id != peer.id or event.agent_id != peer.agent_id or not event.outgoing or event.seq is not None:
        raise Refused("Invalid draft.")
    target = await target_of(s, peer, event)
    if target and event.kind == "withdraw":
        if target.status != "delivered":
            raise Refused("Wait until this item has been delivered.")
        target.status = "withdrawing"
    pending = events(peer).where(PeerEvent.outgoing, PeerEvent.status == "waiting")
    if await s.scalar(select(func.count()).select_from(pending.subquery())) >= (
        150 if event.kind == "withdraw" else 100
    ):
        raise Refused("The delivery queue is full.")
    await limits(s, peer, event)
    event.id = event.id or uuid4()
    # A switch to Ask can still cancel a queued draft. Assign its sequence at first dispatch.
    event.digest = wire(event).digest()
    event.status = "waiting"
    event.created = now()
    s.add(event)


class Ledger:
    def __init__(self, db, settings):
        self.db = db
        self.settings = settings
        self.agent = settings.agent_id

    @asynccontextmanager
    async def locked(self, connection=None):
        async with self.db.session() as s, s.begin():
            await s.execute(insert(MemberSharing).values(agent_id=self.agent).on_conflict_do_nothing())
            root = await s.get(MemberSharing, self.agent, with_for_update=True)
            peer = None
            if connection:
                peer = await s.get(Peer, (self.agent, connection))
                if not peer or peer.state == "disconnected":
                    raise Refused("No such connection.")
            yield s, root, peer

    def peers(self):
        return select(Peer).where(Peer.agent_id == self.agent, Peer.state != "disconnected").order_by(Peer.created)

    async def available(self, s, name, address):
        allow_name(name)
        current = (await s.scalars(self.peers())).all()
        if len(current) >= 10:
            raise Refused("Ten people are connected already.")
        if any(p.origin == address or p.name.casefold() == name.casefold() for p in current):
            raise Refused("This name or address is already connected. Use a distinct name for each person.")

    async def connect(self, peer):
        async with self.locked() as (s, _, _):
            await self.available(s, peer.name, peer.origin)
            if await s.get(Peer, (self.agent, peer.id)):
                raise Refused("Start a new connection.")
            previous = await s.scalar(
                select(Peer)
                .where(Peer.agent_id == self.agent, Peer.origin == peer.origin)
                .order_by(Peer.created.desc())
            )
            if previous:
                peer.mode, peer.invited = previous.mode, previous.invited
            s.add(peer)

    async def forget(self, s, root, peer):
        clean(peer)
        from nous.peers.decisions import expire

        await expire(s, root, [n for n, v in root.pending.items() if v.get("connection") == str(peer.id)])
        match = (PeerEvent.agent_id == self.agent, PeerEvent.peer_id == peer.id)
        await s.execute(update(PeerEvent).where(*match).values(remembered=False))
        await s.execute(
            update(PeerEvent)
            .where(*match, PeerEvent.status.in_(["waiting", "received", "processing", "approval"]))
            .values(status="cancelled")
        )

    async def accept(self, s, root, peer, data):
        if type(data.get("version")) is not int or data["version"] != 1 or peer.version != 1:
            return 426, {}
        try:
            packet = Packet.model_validate(data)
        except ValueError:
            return 400, {}
        existing = await s.get(PeerEvent, (self.agent, peer.id, packet.id))
        if existing:
            if existing.outgoing or existing.digest != packet.digest():
                return mismatch(peer)
            return 200, packet.ack()
        if packet.seq != peer.received + 1:
            return mismatch(peer)
        if not active(root, peer) and packet.kind != "withdraw":
            return 423, {}
        event = PeerEvent(
            agent_id=self.agent,
            peer_id=peer.id,
            outgoing=False,
            status="received",
            digest=packet.digest(),
            **packet.model_dump(exclude={"version"}),
        )
        try:
            target = await target_of(s, peer, event)
        except Refused:
            return mismatch(peer)
        try:
            await limits(s, peer, event)
        except Refused:
            return 429, {}
        if packet.kind == "withdraw":
            from nous.peers.decisions import expire

            await expire(s, root, [n for n, v in root.pending.items() if str(target.id) in v.get("ids", [])])
            target.body, target.remembered, target.status = "", False, "withdrawn"
            await s.execute(
                update(PeerEvent)
                .where(
                    PeerEvent.agent_id == self.agent,
                    PeerEvent.peer_id == peer.id,
                    PeerEvent.target == target.id,
                    (PeerEvent.status == "approval") | ((PeerEvent.status == "waiting") & PeerEvent.seq.is_(None)),
                )
                .values(status="cancelled")
            )
            event.status = "done"
        s.add(event)
        peer.received = packet.seq
        return 200, packet.ack()
