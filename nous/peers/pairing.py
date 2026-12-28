"""A single short-lived invitation, scoped to the exact address each administrator entered."""

import asyncio
import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from uuid import uuid4

from nous.peers import transport
from nous.peers.ledger import Ledger
from nous.peers.protocol import key, read
from nous.peers.transport import Offline, Refused
from nous.security.credential_cipher import KeyFile, SecretUnavailable, aad_fields
from nous.storage.models import Peer
from nous.utils import command_user

RESTART = "Start pairing again on both dashboards."


def digest(secret):
    return hashlib.sha256(secret.encode()).digest()


def fields(peer):
    return aad_fields(peer.agent_id, str(peer.id), peer.origin, "peer-v1-outgoing")


@dataclass
class Pair:
    peer: Peer
    until: float
    stage: str
    code: bytes | None = None
    attempts: int = 0


class Pairing(Ledger):
    def __init__(self, db, settings, guard):
        super().__init__(db, settings)
        self.guard = guard
        self.keys = KeyFile(settings.mcp_client_key_file)
        self.pending = None
        self.pair_lock = asyncio.Lock()

    def enabled(self):
        try:
            return bool(
                not self.settings.member_mode
                and self.settings.a2ui_enabled
                and self.settings.companion_proof_required
                and self.guard.configured
                and self.keys.box()
                and command_user()
            )
        except (OSError, KeyError):
            return False

    def pending_now(self):
        if self.pending and self.pending.until <= time.monotonic():
            self.pending = None
        return self.pending

    def seal(self, peer, credential):
        if not isinstance(credential, str) or not re.fullmatch("[A-Za-z0-9_-]{43}", credential):
            raise Refused(RESTART)
        peer.key_id, peer.nonce, peer.sealed = self.keys.box().seal(fields(peer), credential.encode())

    async def send(self, peer, op, payload):
        try:
            token = self.keys.box().open(fields(peer), peer.key_id, peer.nonce, peer.sealed)
        except SecretUnavailable:
            raise Refused("Credential unavailable. Disconnect and pair again.") from None
        return await transport.post(peer.origin, op, peer.id, token.decode(), payload)

    async def start_pair(self, name, address, setup, code=None):
        if setup not in {"here", "there", "neither"}:
            raise Refused("Choose who set up the other Nous.")
        address = transport.origin(address)
        await transport.check(address)
        async with self.pair_lock:
            if self.pending_now():
                raise Refused("Cancel the current invitation first.")
            async with self.db.session() as s:
                await self.available(s, name, address)
            peer = Peer(
                agent_id=self.agent,
                name=name,
                origin=address,
                mode="auto" if setup == "here" else "ask",
                invited=setup != "here",
                id=uuid4(),
            )
            until = time.monotonic() + 300
            if code is None:
                code = secrets.token_hex(6).upper()
                self.pending = Pair(peer, until, "offer", digest(code))
                return {"code": code}
            code = code.strip().upper()
            if not re.fullmatch("[0-9A-F]{12}", code):
                raise Refused("Check the twelve characters on the other dashboard.")
            secret = secrets.token_urlsafe(32)
            peer.incoming = digest(secret)
            status, data = await transport.post(address, "pair", peer.id, code, {"credential": secret})
            if status != 200:
                raise Refused("The other Nous did not accept the code.")
            self.seal(peer, data.get("credential"))
            self.pending = Pair(peer, until, "waiting")
            return {}

    async def pairing_request(self, request, operation, connection, token):
        async with self.pair_lock:
            pending = self.pending_now()
            if not pending:
                return 403, {}
            peer = pending.peer
            if operation == "pair" and pending.stage == "offer":
                pending.attempts += 1
                if not secrets.compare_digest(digest(token), pending.code):
                    if pending.attempts >= 5:
                        self.pending = None
                    return 403, {}
                pending.code = None
                pending.stage = "used"
                async with asyncio.timeout(3):
                    data = await read(request, 512)
                if self.pending_now() is not pending:
                    raise Refused(RESTART)
                peer.id = connection
                self.seal(peer, data.get("credential"))
                secret = secrets.token_urlsafe(32)
                peer.incoming = digest(secret)
                pending.stage = "confirm"
                return 200, {"credential": secret}
            if (
                operation == "confirm"
                and pending.stage == "waiting"
                and peer.id == connection
                and secrets.compare_digest(peer.incoming, digest(token))
            ):
                await self.connect(peer)
                self.pending = None
                return 200, {"confirmed": str(connection)}
            return 403, {}

    async def finish_pair(self, connection):
        async with self.pair_lock:
            pending = self.pending_now()
            if not pending or pending.peer.id != key(connection):
                raise Refused(RESTART)
            if pending.stage != "confirm" or pending.until - time.monotonic() < 10:
                raise Refused(RESTART)
            peer = pending.peer
            try:
                status, result = await self.send(peer, "confirm", {})
                if status != 200 or result.get("confirmed") != str(peer.id):
                    raise Refused(RESTART)
                await self.connect(peer)
            except Offline:
                raise Refused("Could not confirm the private address. Check both dashboards.") from None
            finally:
                self.pending = None
