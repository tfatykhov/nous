import base64
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from nous.integrations.service_credentials import (
    ServiceConfig,
    ServiceConflict,
    ServiceCredentialStore,
    ServiceCredentialUnavailable,
)
from nous.storage.models import SandboxServiceKey, Subtask

CONFIG = dict(
    name="preview",
    url="https://api.example.com/render",
    auth_header="Authorization",
    request_template={"text": "{{input}}"},
    response_path="images.0.data",
    mime_type="image/png",
    extension="png",
    max_bytes=100000,
    timeout_seconds=20,
    enabled=True,
)
KEY = "Bearer example-private-value-2468"


@pytest.fixture
def credentials(db, tmp_path):
    master = tmp_path / "master"
    master.write_bytes(base64.b64encode(b"K" * 32))
    return ServiceCredentialStore(db, SimpleNamespace(agent_id=str(uuid.uuid4()), mcp_client_key_file=str(master)))


@pytest.mark.parametrize(
    "patch",
    [
        {"url": "http://example.com/a"},
        {"url": "https://u:p@example.com/a"},
        {"url": "https://example.com/a?api_key=x"},
        {"url": "https://127.0.0.1/a"},
        {"request_template": {"text": "prefix {{input}}"}},
        {"request_template": {"url": "{{input}}"}},
        {"request_template": {"a": "{{input}}", "b": "{{input}}"}},
        {"request_template": {"text": "{{input}}", "password": "sensitive"}},
        {"response_path": "a..b"},
        {"auth_header": "Host"},
        {"extension": "../../png"},
        {"max_bytes": 10485761},
        {"timeout_seconds": 121},
    ],
)
def test_unsafe_config_refused(patch):
    with pytest.raises(ValidationError):
        ServiceConfig(**(CONFIG | patch))


async def test_service_key_is_write_only_and_rebound_on_change(credentials, db):
    config = ServiceConfig(**CONFIG)
    one = await credentials.save(config, None)
    assert await credentials.get_current(config.name) is None
    two = await credentials.set_key(config.name, KEY, one.revision)
    assert (await credentials.list_active()) == [two]
    assert await credentials.open_key(two) == KEY
    assert KEY not in two.model_dump_json()
    async with db.session() as s:
        row = await s.scalar(select(SandboxServiceKey).where(SandboxServiceKey.service_id == two.id))
        assert KEY.encode() not in row.ciphertext
    with pytest.raises(ValueError):
        await credentials.save(
            config.model_copy(update={"request_template": {"text": "{{input}}", "label": KEY[7:]}}), two.revision
        )
    three = await credentials.set_key(config.name, KEY + "x", two.revision)
    assert three.revision != two.revision
    with pytest.raises(ServiceCredentialUnavailable):
        await credentials.open_key(two)
    with pytest.raises(ServiceConflict):
        await credentials.save(config, one.revision)
    assert (
        await credentials.save(config.model_copy(update={"url": "https://other.example.com/v1"}), three.revision)
    ).has_key is False


async def test_paid_claim_survives_rotation_and_recreation(credentials, db):
    config = ServiceConfig(**CONFIG)
    desc = await credentials.save(config, None)
    desc = await credentials.set_key(config.name, KEY, desc.revision)
    run = Subtask(id=uuid.uuid4(), agent_id=credentials.agent_id, task="preview", status="running")
    async with db.session() as s:
        s.add(run)
        await s.commit()
    assert await credentials.claim_call(run.id, desc)
    assert not await credentials.claim_call(run.id, desc)
    await credentials.remove(config.name, desc.revision)
    other = await credentials.save(config, None)
    other = await credentials.set_key(config.name, KEY, other.revision)
    assert not await credentials.claim_call(run.id, other)


@pytest.mark.postgres_only
async def test_concurrent_dispatch_claims_authorize_only_one_send(credentials, db):
    import asyncio

    config = ServiceConfig(**CONFIG)
    descriptor = await credentials.save(config, None)
    descriptor = await credentials.set_key(config.name, KEY, descriptor.revision)
    run = Subtask(id=uuid.uuid4(), agent_id=credentials.agent_id, task="preview", status="running")
    async with db.session() as session:
        session.add(run)
        await session.commit()
    results = await asyncio.gather(*(credentials.claim_call(run.id, descriptor) for _ in range(4)))
    assert results.count(True) == 1


async def test_owner_routes_hide_keys_and_refresh_grants(credentials):
    import hashlib

    import httpx
    from starlette.applications import Starlette

    from nous.api.owner_guard import OwnerGuard
    from nous.api.service_credential_routes import build_service_credential_routes

    secret = "test owner credential"
    guard = OwnerGuard(SimpleNamespace(owner_route_secret_sha256=hashlib.sha256(secret.encode()).hexdigest()))
    mutations = []

    async def changed():
        mutations.append(True)

    app = Starlette(routes=build_service_credential_routes(store=credentials, guard=guard, on_change=changed))
    base = "/integrations/services"
    path = base + "/preview"
    fields = {k: v for k, v in CONFIG.items() if k != "name"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(base)).status_code == 403
        assert (await client.put(path, json=fields)).status_code == 403
        client.headers["X-Nous-Owner-Secret"] = secret
        saved = (await client.put(path, json=fields)).json()["service"]
        request = {"expected_revision": saved["revision"], "key": KEY}
        stored = await client.put(path + "/key", json=request)
        assert stored.status_code == 200 and KEY not in stored.text
        revision = stored.json()["service"]["revision"]
        assert (await client.put(path + "/key", json=request)).status_code == 409
        listing = await client.get(base)
        assert listing.json()["services"][0]["has_key"] is True and KEY not in listing.text
        assert (await client.get(path + "/key")).status_code == 405
        cleared = await client.request("DELETE", path + "/key", json={"expected_revision": revision})
        rev = cleared.json()["service"]["revision"]
        assert cleared.json()["service"]["has_key"] is False
        assert (await client.request("DELETE", path, json={"expected_revision": rev})).status_code == 200
        assert (await client.get(base)).json() == {"services": [], "can_store_keys": True}
    assert len(mutations) == 4
