"""Use three isolated installation identities and the actual ASGI endpoints. Never contact the network."""

import asyncio
import base64
import json
import secrets
import socket
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete
from starlette.applications import Starlette
from starlette.routing import Route

from nous.api.autonomy_routes import build_autonomy_routes
from nous.api.owner_guard import OwnerGuard
from nous.peers import pairing, transport
from nous.peers.ledger import enqueue, events
from nous.peers.protocol import ORDER, UPGRADE
from nous.peers.transport import Offline, Refused
from nous.sharing import Connections
from nous.storage.models import MemberSharing, Peer, PeerEvent

pytestmark = pytest.mark.postgres_only


@pytest.fixture
async def circle(db, settings, tmp_path, monkeypatch):
    servers = {}
    monkeypatch.setattr(pairing, "command_user", lambda: True)

    async def resolve(*_):
        pass

    async def post(address, op, connection, token, data):
        server = servers[address]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url=address) as client:
            response = await client.post(
                "/peer/v1",
                json=data,
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Nous-Connection": str(connection),
                    "X-Nous-Operation": op,
                },
            )
        return response.status_code, response.json()

    monkeypatch.setattr(transport, "check", resolve)
    monkeypatch.setattr(transport, "post", post)

    def create(label):
        path = tmp_path / label
        path.write_bytes(base64.b64encode(secrets.token_bytes(32)))
        config = settings.model_copy(
            update=dict(
                agent_id=uuid4().hex,
                mcp_client_key_file=str(path),
                owner_route_secret_sha256=secrets.token_hex(32),
                companion_chat_enabled=True,
                companion_proof_required=True,
            )
        )
        guard = OwnerGuard(config)
        node = Connections(db, config, guard)
        node.app = Starlette(
            routes=[
                Route("/peer/v1", node.endpoint, methods=["POST"]),
                *build_autonomy_routes(
                    database=db, settings=config, store=None, dispatcher=None, guard=guard, peers=node
                ),
            ]
        )
        node.address = f"https://{label}.private.test"
        node.label = label
        servers[node.address] = node
        return node

    try:
        yield SimpleNamespace(a=create("blue"), b=create("green"), c=create("amber"), create=create, post=post)
    finally:
        async with db.session() as s, s.begin():
            for table in (PeerEvent, Peer, MemberSharing):
                await s.execute(delete(table).where(table.agent_id.in_([p.agent for p in servers.values()])))


async def pair(a, b, setup="here"):
    offer = await a.change("offer", name=b.label, address=b.address, setup=setup)
    await b.change("join", name=a.label, address=a.address, setup="there", code=offer["code"])
    connection = a.pending.peer.id
    assert connection == b.pending.peer.id
    await a.change("confirm", connection=str(connection))
    return connection


async def queue(a, connection, *, body="Meet at noon?", kind="question", topic=None, target=None, approved=True):
    async with a.locked(connection) as (s, root, peer):
        reason = {"answer": "Answer", "withdraw": "Withdrawal"}.get(kind, "Coordinate a plan")
        event = PeerEvent(
            agent_id=a.agent,
            peer_id=peer.id,
            outgoing=True,
            topic=topic or uuid4(),
            body=body,
            kind=kind,
            reason=reason,
            target=target,
            approved=approved,
        )
        await enqueue(s, root, peer, event)
    return event


async def rows(node, connection):
    async with node.db.session() as s:
        peer = await s.get(Peer, (node.agent, connection))
        return (await s.scalars(events(peer).order_by(PeerEvent.created))).all()


async def test_connection_needs_both_administrators_and_expires(circle):
    a, b = circle.a, circle.b
    offer = await a.change("offer", name=b.label, address=b.address, setup="here")
    for _ in range(5):
        assert (await circle.post(a.address, "pair", uuid4(), "Q" * 12, {}))[0] == 403
    assert a.pending is None
    with pytest.raises(Refused):
        await b.change("join", name=a.label, address=a.address, setup="there", code=offer["code"])
    await a.change("offer", name=b.label, address=b.address, setup="here")
    a.pending.until = 0
    assert (await a.overview())["pending"] is None
    offer = await a.change("offer", name=b.label, address=b.address, setup="here")
    await b.change("join", name=a.label, address=a.address, setup="there", code=offer["code"])
    assert (await a.overview())["people"] == (await b.overview())["people"] == []
    assert (await circle.post(a.address, "pair", uuid4(), offer["code"], {}))[0] == 403
    assert (await circle.post(b.address, "confirm", b.pending.peer.id, "Q" * 43, {}))[0] == 403
    assert offer["code"] not in json.dumps(await a.overview())


async def test_direct_connections_and_dashboard_rules(circle, monkeypatch):
    a, b, c = circle.a, circle.b, circle.c
    ab, ac = await pair(a, b), await pair(a, c, "neither")
    assert {p["mode"] for p in (await a.overview())["people"]} == {"auto", "ask"}
    assert (await b.overview())["people"][0]["mode"] == "ask"
    assert c.label not in json.dumps(await b.overview())
    async with a.locked(ab) as (_, _, peer):
        assert peer.sealed and peer.incoming and peer.nonce
        status, _ = await a.send(peer, "probe", {"position": 0})
        assert status == 200
    with pytest.raises(Refused):
        await a.change("offer", name=c.label.upper(), address="https://other.test", setup="here")
    assert (await circle.post(a.address, "deliver", ab, "x" * 43, {}))[0] == 403
    assert (await circle.post(a.address, "close", ac, "x" * 43, {}))[0] == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a.app), base_url=a.address) as client:
        assert (await client.post("/autonomy/sharing", json={"action": "list"})).status_code == 403
    monkeypatch.setattr(pairing, "command_user", lambda: None)
    assert not a.enabled()


async def test_two_questions_receipt_loss_a_day_offline_and_withdrawal(circle, monkeypatch):
    a, b = circle.a, circle.b
    ab = await pair(a, b)
    q, other = await asyncio.gather(queue(a, ab), queue(b, ab))
    await asyncio.gather(a.dispatch(ab), b.dispatch(ab))
    assert len(await rows(a, ab)) == len(await rows(b, ab)) == 2
    answer = await queue(b, ab, kind="answer", topic=q.topic, target=q.id, body="Noon works.")

    async def lost(*args):
        await circle.post(*args)
        raise Offline

    monkeypatch.setattr(transport, "post", lost)
    await b.dispatch(ab)
    assert (await b.overview())["people"][0]["notice"]
    monkeypatch.setattr(transport, "post", circle.post)
    async with b.locked(ab) as (_, _, peer):
        peer.retry_at -= timedelta(days=1)
    await b.dispatch(ab)
    assert len(await rows(a, ab)) == 3
    assert (await rows(b, ab))[-1].status == "delivered"
    with pytest.raises(Refused):
        await queue(b, ab, kind="answer", topic=q.topic, target=q.id)
    phone = await a.phone("/between 1 green")
    assert "Noon works." in phone and "Answer" in phone and "https" not in phone
    await queue(b, ab, kind="withdraw", topic=answer.topic, target=answer.id, body="")
    await b.dispatch(ab)
    assert "Noon works." not in await a.phone("/between 1 green")
    assert other.body in await a.phone("/between 1 green")


async def test_restore_pauses_only_affected_pair(circle):
    a, b, c = circle.a, circle.b, circle.c
    ab, ac = await pair(a, b), await pair(a, c)
    await queue(a, ab)
    await a.dispatch(ab)
    async with b.locked(ab) as (_, _, peer):
        peer.received = 0
    await queue(a, ab)
    await a.dispatch(ab)
    for node in (a, b):
        entry = next(p for p in (await node.overview())["people"] if p["id"] == str(ab))
        assert entry["notice"] == ORDER
    await queue(a, ac)
    await a.dispatch(ac)
    assert len(await rows(c, ac)) == 1
    await a.disconnect(ab)
    assert (await b.overview())["people"][0]["state"] == "disconnected"
    assert len(await rows(c, ac)) == 1
    new = await pair(a, b)
    assert new != ab and not await rows(b, new)


async def test_version_limits_and_no_starvation(circle):
    a, b, c = circle.a, circle.b, circle.c
    ab, ac = await pair(a, b), await pair(a, c)
    topic = uuid4()
    for _ in range(3):
        await queue(a, ab, topic=topic)
    with pytest.raises(Refused):
        await queue(a, ab, topic=topic)
    for _ in range(17):
        await queue(a, ab)
    with pytest.raises(Refused):
        await queue(a, ab)
    async with b.locked(ab) as (_, _, peer):
        peer.version = 2
    await queue(a, ac)
    await asyncio.gather(a.tick(ab), a.tick(ac))
    assert len(await rows(c, ac)) == 1
    assert not await rows(b, ab)
    assert any(p["notice"] == UPGRADE for p in (await a.overview())["people"])


@pytest.mark.parametrize(
    "address",
    [
        "http://garden.test",
        "https://host.test/path",
        "https://a@host.test",
        "https://host.test#bad",
        "https://127.0.0.1",
        "https://[::1]",
        "https://169.254.169.254",
        "https://1.1.1.1",
        "https://127.1",
        "https://[::ffff:192.168.1.1]",
        "https://host.test?x",
    ],
)
def test_reject_non_private_origins(address):
    with pytest.raises(Refused):
        transport.origin(address)


async def test_every_dns_answer_checked_at_connect_time(monkeypatch):
    ips = ["100.90.1.1", "192.168.1.9"]

    async def answers(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ips]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", answers)
    await transport.check("https://different-tailnet.test")
    ips.append("169.254.169.254")
    with pytest.raises(Refused):
        await transport.check("https://different-tailnet.test")


async def test_ten_direct_connections_and_local_revocation(circle, monkeypatch):
    a = circle.a
    links = [await pair(a, circle.create(f"guest-{i}")) for i in range(10)]
    with pytest.raises(Refused):
        await a.change("offer", name="extra", address=circle.b.address, setup="here")

    async def offline(*_):
        raise Offline

    monkeypatch.setattr(transport, "post", offline)
    await a.disconnect(links[0])
    async with a.db.session() as s:
        peer = await s.get(Peer, (a.agent, links[0]))
        assert peer.incoming is peer.nonce is peer.key_id is peer.sealed is None
        assert len((await s.scalars(a.peers())).all()) == 9
    with pytest.raises(Refused):
        await queue(a, links[0])


async def test_a_slow_connection_cannot_block_a_second(circle, monkeypatch):
    a, b, c = circle.a, circle.b, circle.c
    ab, ac = await pair(a, b), await pair(a, c)
    await queue(a, ab)
    await queue(a, ac)
    gate = asyncio.Event()

    async def hold(address, *args):
        if address == b.address:
            await gate.wait()
        return await circle.post(address, *args)

    monkeypatch.setattr(transport, "post", hold)
    worker = asyncio.create_task(a.run())
    try:
        async with asyncio.timeout(4):
            while not await rows(c, ac):
                await asyncio.sleep(0.05)
        assert not await rows(b, ab)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


async def test_dns_pin_host_tls_name_and_no_redirect(monkeypatch):
    async def answers(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.90.2.7", 444))]

    calls = []

    async def respond(request):
        calls.append((request.url.host, request.url.port, request.headers["Host"], request.extensions["sni_hostname"]))
        return httpx.Response(302, headers={"Location": "https://different.test/"})

    factory = httpx.AsyncClient
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", answers)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(respond), **kw))
    result = await transport.post("https://peer.test:444", "probe", uuid4(), secrets.token_hex(12), {})
    assert result == (302, {}) and calls == [("100.90.2.7", 444, "peer.test:444", "peer.test")]


async def test_untrusted_fields_and_direction_cannot_be_smuggled(circle):
    a, b = circle.a, circle.b
    ab = await pair(a, b)
    event = await queue(a, ab)
    async with a.db.session() as s:
        peer = await s.get(Peer, (a.agent, ab))
    from nous.peers.protocol import wire

    packet = wire(event).model_dump(mode="json")
    for bad in [{"session": "other"}, {"kind": "command"}, {"body": "z" * 2001}]:
        assert (await a.send(peer, "deliver", {**packet, **bad}))[0] == 400
    assert not await rows(b, ab)
    assert (await a.send(peer, "deliver", packet))[0] == 200
    assert (await a.send(peer, "deliver", {**packet, "body": "Changed."}))[0] == 409
    assert len(await rows(b, ab)) == 1
