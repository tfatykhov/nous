"""The local owner's view. No dashboard operation can send text to a peer."""

from sqlalchemy import select

from nous.peers import decisions
from nous.peers.delivery import Delivery
from nous.peers.ledger import events
from nous.peers.protocol import key
from nous.peers.transport import Refused
from nous.storage.models import MemberSharing, Peer, PeerEvent


async def history(s, peer, page):
    if not 1 <= page <= 100000:
        raise Refused("Choose a page from the list.")
    rows = (
        await s.scalars(
            events(peer).order_by(PeerEvent.created.desc(), PeerEvent.id.desc()).offset((page - 1) * 5).limit(6)
        )
    ).all()
    return {
        "page": page,
        "older": len(rows) > 5,
        "items": [
            dict(
                id=str(row.id),
                topic=str(row.topic),
                outgoing=row.outgoing,
                kind=row.kind,
                time=row.created.isoformat(),
                text=row.body,
                reason=row.reason,
                status=row.status,
                tokens=row.tokens,
            )
            for row in rows[:5]
        ],
    }


class Connections(Delivery):
    turns = None

    async def overview(self, connection=None, page=1):
        pending = self.pending_now()
        current = None
        if pending:
            current = dict(
                id=str(pending.peer.id), name=pending.peer.name, address=pending.peer.origin, stage=pending.stage
            )
        async with self.db.session() as s:
            root = await s.get(MemberSharing, self.agent)
            people = []
            for peer in await s.scalars(select(Peer).where(Peer.agent_id == self.agent).order_by(Peer.created.desc())):
                selected = connection == peer.id
                data = (
                    await history(s, peer, page if selected else 1) if selected or peer.state != "disconnected" else {}
                )
                people.append(
                    dict(
                        id=str(peer.id),
                        name=peer.name,
                        state=peer.state,
                        notice=peer.notice,
                        mode=peer.mode,
                        version=peer.version,
                        invited=peer.invited,
                        date=peer.created.isoformat(),
                        **data,
                    )
                )
            return dict(people=people, pending=current, paused=bool(root and root.paused))

    async def change(self, action, *, connection=None, name="", address="", setup="", code=None, page=1, mode=""):
        if not self.enabled():
            raise Refused("Check phone proof, dashboard login, credential key and command user.")
        extra = {}
        if action == "offer" or action == "join":
            if action == "join" and not code:
                raise Refused("Enter the code from the other dashboard.")
            extra = await self.start_pair(name.strip(), address.strip(), setup, code if action == "join" else None)
        elif action == "confirm":
            await self.finish_pair(connection)
        elif action == "cancel":
            async with self.pair_lock:
                if self.pending and self.pending.peer.id == key(connection):
                    self.pending = None
        elif action == "disconnect":
            await self.disconnect(key(connection))
        elif action == "retry":
            async with self.locked(key(connection)) as (_, _, peer):
                peer.retry_at = None
                self.next_probe.pop(peer.id, None)
        elif action == "mode" and self.turns:
            await decisions.change_mode(self.turns, key(connection) if connection else None, mode, False)
        elif action != "list":
            raise Refused("Choose a connection action.")
        if self.turns:
            await self.turns.refresh()
        return {**await self.overview(key(connection) if connection else None, page), **extra}

    async def phone(self, text):
        try:
            return await self._command(text)
        except Refused as exc:
            return str(exc)

    async def _command(self, text):
        """Parsed only from a direct message with phone chat permission."""
        if not self.enabled():
            return "Connections are unavailable."
        parts = text.split(maxsplit=2)
        title = "Between the Nouses"
        if parts == ["/between", "past"]:
            async with self.db.session() as s:
                old = await s.scalars(
                    select(Peer)
                    .where(Peer.agent_id == self.agent, Peer.state == "disconnected")
                    .order_by(Peer.created.desc())
                )
                return "\n\n".join([title, *(f"{p.name} · {p.created.date()}\n/between 1 ~{p.id}" for p in old)])
        if self.turns and (parts[0] == "/answer" or len(parts) > 1 and not parts[1].isdigit()):
            return await self.turns.command(parts)
        async with self.db.session() as s:
            if len(parts) == 1:
                people = (await s.scalars(self.peers())).all()
                if not people:
                    return title + "\n\nNo active connections. Send /between past for earlier connections."
                return "\n\n".join(
                    [
                        title,
                        "Open a list by sending its command. Use /between past for earlier connections.",
                        "Use /between pause or /between resume for all.",
                        "Use /between ask, /between off or /between auto followed by the name. "
                        "Automatic checks can miss private details.",
                        *(f"{p.name} · {p.state} · {decisions.MODES[p.mode]}\n/between 1 {p.name}" for p in people),
                    ]
                )
            if len(parts) != 3 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 5:
                return "Send /between for your connections."
            if parts[2].startswith("~"):
                peer = await s.get(Peer, (self.agent, key(parts[2][1:])))
            else:
                peer = await s.scalar(self.peers().where(Peer.name == parts[2]))
            if not peer:
                return "No such connection. Send /between for the list."
            page = int(parts[1])
            if not page:
                return "Page numbers start at 1."
            data = await history(s, peer, page)
            lines = [title + " · " + peer.name, "Review earlier notes with /between reshare " + peer.name]
            if not data["items"]:
                lines.append("No messages on this page.")
            for item in data["items"]:
                side = "To" if item["outgoing"] else "From"
                lines.append(
                    f"{side} {peer.name} · {item['time'][:16]} UTC · {item['status']}\n"
                    f"{item['reason']} · topic {item['topic'][:8]} · {item['tokens']} tokens\n\n"
                    + "\n".join("    " + line for line in (item["text"] or "(taken back)").splitlines())
                )
                if (
                    peer.state == "connected"
                    and item["outgoing"]
                    and item["status"] == "delivered"
                    and item["kind"] != "withdraw"
                ):
                    lines.append("/between withdraw " + item["id"])
            if data["older"]:
                lines.append(f"Earlier messages\n/between {page + 1} {parts[2]}")
            return "\n\n".join(lines)
