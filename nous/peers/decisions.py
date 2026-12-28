"""Phone decisions bind a single-use server card to the displayed text and current connection."""

import hashlib
import json
import time
from uuid import uuid4

from sqlalchemy import update

from nous.a2ui.builders.approval import approval_gate
from nous.peers.ledger import enqueue, events, mismatch, require
from nous.peers.protocol import key
from nous.peers.transport import Refused
from nous.storage.models import A2uiSurface, Peer, PeerEvent

PREFIX = "between:"
STALE = "This card is no longer current."
MODES = {"auto": "Decides itself", "ask": "Asks me first", "off": "Off"}


def preview(peer, action, rows):
    row = rows[0]
    if action == "answer":
        return (
            f"Question from {peer.name}’s Nous",
            f"{row.body}\n\nOr send /answer {row.id.hex} followed by your answer.",
        )
    if action == "withdraw":
        return f"Take back from {peer.name}?", row.body
    if action == "resend":
        return f"Share these notes again with {peer.name}?", "\n\n".join(
            f"{i}. {v.body}" for i, v in enumerate(rows, 1)
        )
    sources = row.context.get("sources", [])
    prefix = "Includes information from " + ", ".join(sources) + ".\n\n" if sources else ""
    return f"Send to {peer.name}?", prefix + row.body


def signature(peer, title, summary, rows):
    binding = [[str(e.id), str(e.topic), e.kind, str(e.target), e.body, e.reason] for e in rows]
    return hashlib.sha256(json.dumps([str(peer.id), title, summary, binding]).encode()).hexdigest()


def reserve(root, peer, action, rows):
    title, summary = preview(peer, action, rows)
    stamp = time.time()
    pending = {n: v for n, v in root.pending.items() if v.get("until", 0) > stamp}
    if len(pending) >= 100:
        raise Refused("Review waiting cards first.")
    nonce = uuid4().hex
    pending[nonce] = dict(
        connection=str(peer.id),
        action=action,
        ids=[str(r.id) for r in rows],
        signature=signature(peer, title, summary, rows),
        until=stamp + 86400,
    )
    root.pending = pending
    return nonce, title, summary, action


async def push(surfaces, card):
    if not surfaces:
        raise Refused("Phone cards are unavailable. Nothing was sent.")
    nonce, title, summary, action = card
    options = (
        {"yes": "Yes", "no": "No", "skip": "Skip"}
        if action == "answer"
        else {"yes": "Take back" if action == "withdraw" else "Send", "no": "Cancel"}
    )
    view = approval_gate(
        dict(
            title=title,
            summary=summary,
            owner_draft=True,
            recommend_first=False,
            options=[{"id": k, "label": label} for k, label in options.items()],
        )
    )
    await surfaces.push_built(view, dedup_key=PREFIX + nonce, reserved_key_ok=True, telegram_ping=False, notify=True)


async def expire(s, root, nonces):
    if not nonces:
        return
    root.pending = {k: v for k, v in root.pending.items() if k not in nonces}
    await s.execute(
        update(A2uiSurface)
        .where(
            A2uiSurface.agent_id == root.agent_id,
            A2uiSurface.dedup_key.in_([PREFIX + n for n in nonces]),
            A2uiSurface.status == "live",
        )
        .values(status="expired")
    )


async def decide(turns, surface, option):
    network = turns.net
    nonce = surface.dedup_key.removeprefix(PREFIX)
    answer = None
    async with network.locked() as (s, root, _):
        pending = root.pending.get(nonce)
        if not pending or pending["until"] <= time.time():
            raise Refused(STALE)
        action = pending["action"]
        peer = await s.scalar(network.peers().where(Peer.id == key(pending["connection"])))
        if not peer or peer.state != "connected":
            raise Refused(STALE)
        if action != "withdraw":
            require(root, peer)
        rows = [await s.get(PeerEvent, (root.agent_id, peer.id, key(i))) for i in pending["ids"]]
        if not all(rows) or pending["signature"] != signature(peer, surface.title, surface.data_model["summary"], rows):
            raise Refused(STALE)
        root.pending = {k: v for k, v in root.pending.items() if k != nonce}
        row = rows[0]
        if action == "answer":
            if row.status != "question" or not row.body or option not in {"yes", "no", "skip"}:
                raise Refused(STALE)
            row.status = "done"
            if option != "skip":
                answer = (peer, row, "Yes." if option == "yes" else "No.")
        elif action == "withdraw":
            if option == "yes":
                await enqueue(
                    s,
                    root,
                    peer,
                    PeerEvent(
                        agent_id=root.agent_id,
                        peer_id=peer.id,
                        outgoing=True,
                        kind="withdraw",
                        target=row.id,
                        topic=row.topic,
                        body="",
                        reason="Withdrawal",
                        approved=True,
                    ),
                )
        else:
            for draft in rows:
                if draft.status != "approval":
                    raise Refused(STALE)
                if option == "yes":
                    draft.approved = True
                    if draft.seq is None:
                        await enqueue(s, root, peer, draft)
                        await s.flush()
                    else:
                        draft.status = "waiting"
                else:
                    draft.status = "declined"
                    if draft.seq is not None:
                        mismatch(peer)  # a lost acknowledgement cannot safely be skipped
    if answer:
        return await turns.answer(*answer)
    return "Queued." if option == "yes" else "Cancelled."


async def change_mode(turns, connection, mode, phone):
    net, updates = turns.net, turns.updates
    cards = []
    async with net.locked(connection) as (s, root, peer):
        if peer:
            if mode not in MODES:
                raise Refused("Choose a sending mode.")
            if mode == peer.mode:
                return
            if not phone and peer.invited and mode == "auto":
                raise Refused("Only the paired person can enable automatic sending in the app.")
            description = f"{peer.name} · {MODES[peer.mode]} → {MODES[mode]}"
            peer.mode = mode
            if mode == "ask":
                for row in await s.scalars(
                    events(peer).where(PeerEvent.outgoing, PeerEvent.status == "waiting", ~PeerEvent.approved)
                ):
                    row.status = "approval"
                    cards.append(reserve(root, peer, "send", [row]))
        else:
            if mode not in {"pause", "resume"}:
                raise Refused("Choose pause or resume.")
            if root.paused == (mode == "pause"):
                return
            root.paused = mode == "pause"
            description = "All connections paused." if root.paused else "Connections resumed."
        if not phone and not net.settings.companion_chat_enabled:
            raise Refused("Enable phone Updates before changing these settings from the dashboard.")
        notice = await updates._insert(
            s,
            "between-mode:" + uuid4().hex,
            "Between the Nouses",
            "Changed in the app" if phone else "Changed on the dashboard",
            description,
            "warning",
            None,
        )
    updates._committed(*notice)
    for card in cards:
        await push(turns.surfaces, card)
    await turns.refresh()
