"""An invented issuer, local callback and isolated owner volume. Never contact OpenAI."""

import asyncio
import base64
import hashlib
import json
import multiprocessing
import secrets
import threading
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from nous.llm import plan_session as plan
from scripts import nous_chatgpt as login

CLIENT = "issued-for-this-test"
TOKEN = "fake-access-for-testing"
REFRESH = "fake-refresh-for-testing"
KEYS = plan.ISSUER + "/keys"
REVOKE = plan.ISSUER + "/revoke"


def record(**kwargs):
    return dict(
        dict(access_token=TOKEN, refresh_token=REFRESH, token_type="Bearer", scope=login.SCOPE, expires_in=3600),
        **kwargs,
    )


class Issuer:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.revoked = []
        self.models = [
            {"slug": "zeta", "visibility": "list", "display_name": "Zeta"},
            {"slug": "other", "visibility": "hidden"},
            {"visibility": "list"},
            {"slug": "alpha", "visibility": "list", "display_name": "A"},
        ]
        self.replacement = httpx.Response(200, json=record(access_token="rotated", refresh_token="next"))
        self.revocation_status = 200

    def sign(self, nonce, **claims):
        body = dict(
            iss=plan.ISSUER, aud=CLIENT, sub="owner", email="same@example.org", exp=int(time.time()) + 60, nonce=nonce
        )
        body.update(claims)
        return jwt.encode(body, self.key, algorithm="RS256", headers={"kid": "test"})

    def handle(self, req):
        url = str(req.url)
        if url == plan.ISSUER + "/.well-known/openid-configuration":
            return httpx.Response(200, json=dict(issuer=plan.ISSUER, jwks_uri=KEYS, revocation_endpoint=REVOKE))
        if url == KEYS:
            key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return httpx.Response(200, json={"keys": [dict(key, kid="test", alg="RS256")]})
        if url == plan.RESOURCE + "/models":
            assert req.headers["Authorization"] == "Bearer " + TOKEN
            return httpx.Response(200, json={"models": self.models})
        form = parse_qs(req.content.decode())
        if url == REVOKE:
            self.revoked.append(form)
            return httpx.Response(self.revocation_status)
        assert url == plan.AUTH + "/oauth/token"
        assert form == dict(
            client_id=[CLIENT], grant_type=["refresh_token"], refresh_token=[REFRESH], resource=[plan.RESOURCE]
        )
        return self.replacement

    @asynccontextmanager
    async def connect(self, *args):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handle)) as client:
            yield client

    async def register(self, client=CLIENT, ref=None, claims=None, **kwargs):
        nonce = secrets.token_urlsafe(32)
        pending = await plan.command(dict(action="prepare", nonce=nonce, account=ref))
        token = self.sign(nonce, **{"aud": client, **(claims or {})})
        data = dict(action="import", client=client, ticket=pending["ticket"], record=record(id_token=token, **kwargs))
        return await plan.command(data)


@pytest.fixture
def issuer(monkeypatch, tmp_path):
    fake = Issuer()
    monkeypatch.setenv(plan.DIRECTORY, str(tmp_path))
    monkeypatch.setenv("NOUS_COMMAND_USER", "nobody")
    monkeypatch.setattr(plan, "public_service_client", fake.connect)
    return fake


async def manage(action, **extra):
    state = plan.summary()
    data = dict(action=action, account=state["active"], revision=state["revision"])
    return await plan.manage({**data, **extra})


@pytest.mark.parametrize("claims", [{"aud": [CLIENT]}, {"aud": [CLIENT, "other"], "azp": CLIENT}, {"aud": CLIENT}])
async def test_the_audience_may_be_a_list_as_openai_sends_it(issuer, claims):
    assert (await issuer.register(claims=dict(claims, iat=int(time.time()) + 3)))["enabled"]


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": ["other"]},
        {"aud": []},
        {"aud": [CLIENT, "other"]},
        {"aud": [CLIENT, "other"], "azp": "other"},
        {"aud": CLIENT, "azp": "other"},
    ],
)
async def test_a_list_for_somebody_else_is_refused(issuer, claims):
    with pytest.raises((ValueError, jwt.InvalidTokenError)):
        await issuer.register(claims=claims)
    assert not plan.summary()["accounts"]


async def test_isolation_is_required(issuer, monkeypatch):
    monkeypatch.delenv("NOUS_COMMAND_USER")
    assert not plan.summary()["available"]
    with pytest.raises(OSError):
        await issuer.register()


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": 1},
        {"aud": "another-client"},
        {"iss": "https://other.invalid"},
        {"nonce": "wrong"},
        {"sub": ""},
    ],
)
async def test_nonce_and_oidc_before_custody(issuer, claims):
    nonce = secrets.token_urlsafe(32)
    pending = await plan.command(dict(action="prepare", nonce=nonce))
    fields = {"nonce": nonce, **claims}
    data = dict(action="import", client=CLIENT, ticket=pending["ticket"], record=record(id_token=issuer.sign(**fields)))
    with pytest.raises((jwt.PyJWTError, ValueError)):
        await plan.command(data)
    with pytest.raises(KeyError):
        await plan.command(data)
    assert plan.summary()["accounts"] == []


async def test_signature_mismatch_and_protected_files(issuer, caplog):
    assert await issuer.register() == {"enabled": True}
    info = plan.summary()
    files = plan.volume()
    assert files.key.stat().st_mode & 0o777 == files.login.stat().st_mode & 0o777 == 0o600
    nonce = secrets.token_urlsafe(32)
    pending = await plan.command(dict(action="prepare", nonce=nonce, account=info["active"]))
    assert pending["client"] == CLIENT
    forged = Issuer().sign(nonce)
    with pytest.raises(jwt.PyJWTError):
        await plan.command(
            dict(action="import", client=CLIENT, ticket=pending["ticket"], record=record(id_token=forged))
        )
    with pytest.raises(ValueError):
        await issuer.register(ref=info["active"], claims={"sub": "someone else"})
    assert plan.summary()["accounts"] == info["accounts"]
    for value in (TOKEN, REFRESH, CLIENT, forged, "id_token"):
        assert value not in caplog.text + files.login.read_text() + json.dumps(info)
    files.login.chmod(0o644)
    assert not plan.summary()["available"]


async def test_labels_consent_welcome_and_catalog_isolation(issuer):
    assert await issuer.register(scope="openid offline_access") == {"enabled": False}
    assert plan.summary()["accounts"][0]["status"] == "limited"
    with pytest.raises(plan.PlanError):
        await manage("models")
    ref = plan.summary()["active"]
    assert await issuer.register(ref=ref) == {"enabled": True}
    assert plan.summary()["accounts"][0]["welcome"]
    await manage("welcome")
    await issuer.register(ref=ref)
    assert not plan.summary()["accounts"][0]["welcome"]
    await manage("models")
    assert plan.summary()["models"] == [{"slug": "zeta", "name": "Zeta"}, {"slug": "alpha", "name": "A"}]
    await manage("consent", group="checks", allow=True)
    await issuer.register("distinct-client")
    first, other = plan.summary()["accounts"]
    assert first["label"] != other["label"] and first["grants"] == ["checks"] and not other["grants"]
    assert plan.summary()["active"] == first["id"]
    issuer.models.pop(0)
    await manage("select", account=other["id"])
    assert plan.summary()["models"] == [{"slug": "alpha", "name": "A"}]
    assert plan.summary()["active"] == other["id"]


@pytest.mark.parametrize("status", [200, 503])
async def test_disconnect_stops_local_access_and_retains_issued_id(issuer, status):
    await issuer.register()
    issuer.revocation_status = status
    notice = await manage("disconnect")
    assert bool(notice) == (status != 200)
    assert issuer.revoked == [dict(token=[REFRESH], token_type_hint=["refresh_token"], client_id=[CLIENT])] * (
        1 if status == 200 else 2
    )
    async with plan.locked() as v:
        assert "tokens" not in v.current()
        assert v.current()["client"] == CLIENT
    assert plan.summary()["accounts"][0]["status"] == "offline"


async def test_remove_cancels_pending_sign_in_without_activating_another_account(issuer):
    await issuer.register()
    first = plan.summary()["active"]
    await issuer.register("another-client")
    await manage("disconnect")
    pending = await plan.command(dict(action="prepare", nonce=secrets.token_urlsafe(32), account=first))
    await manage("remove")
    remaining = plan.summary()
    assert remaining["active"] is None and not remaining["models"]
    [other] = remaining["accounts"]
    async with plan.locked() as vault:
        assert pending["ticket"] not in vault.data["pending"] and first not in vault.accounts
    await manage("select", account=other["id"])
    assert plan.summary()["models"]
    await manage("remove")
    assert plan.summary()["accounts"] == [] and len(issuer.revoked) == 2


async def test_expired_rotating_credentials_and_interrupted_replacement(issuer, monkeypatch):
    await issuer.register(expires_in=30)
    files = plan.volume()
    old = files.login.read_bytes()
    with monkeypatch.context() as m:

        def interrupted(*args):
            raise OSError()

        m.setattr(plan.os, "replace", interrupted)
        async with plan.locked() as v:
            with pytest.raises(OSError):
                await plan.refresh(v, v.current())
    assert files.login.read_bytes() == old
    for response in [httpx.Response(503, json={}), httpx.Response(200, json={"access_token": "partial"})]:
        issuer.replacement = response
        async with plan.locked() as v:
            with pytest.raises((httpx.HTTPError, KeyError)):
                await plan.refresh(v, v.current())
        assert files.login.read_bytes() == old
    issuer.replacement = httpx.Response(400, json={"error": "invalid_grant"})
    with pytest.raises(plan.PlanError, match="Sign in"):
        await manage("models")
    async with plan.locked() as v:
        assert "tokens" not in v.current()
    await issuer.register(ref=plan.summary()["active"])
    async with plan.locked() as v:
        v.current()["renew_until"] = 1
        v.save()
    assert plan.summary()["accounts"][0]["status"] == "offline"


def renew(barrier, calls):
    async def run():
        async def respond(req):
            with calls.get_lock():
                calls.value += 1
            await asyncio.sleep(0.15)
            return httpx.Response(200, json=record(access_token="replacement", refresh_token="replacement2"))

        plan.public_service_client = lambda *a: httpx.AsyncClient(transport=httpx.MockTransport(respond))
        barrier.wait(20)
        async with plan.locked() as v:
            await plan.refresh(v, v.current())
            assert v.current()["tokens"]["access_token"] == "replacement"

    asyncio.run(run())


@pytest.mark.parametrize("extra", [{}, {"token_type": "Bearer", "expires_in": 86400}, {"expires_in": "3600"}])
async def test_a_renewal_keeps_its_new_tokens_whatever_else_it_says(issuer, extra):
    await issuer.register(expires_in=30, scope="openid offline_access chatgpt.tokens.use.direct")
    issuer.replacement = httpx.Response(200, json=dict(access_token="rotated", refresh_token="next", **extra))
    async with plan.locked() as v:
        await plan.refresh(v, v.current())
    async with plan.locked() as v:
        account = v.current()
    assert account["tokens"]["refresh_token"] == "next" and plan.status(account) == "ready"
    assert 3500 < account["expires"] - time.time() <= 3600


async def test_two_processes_refresh_only_once(issuer):
    await issuer.register(expires_in=30)
    ctx = multiprocessing.get_context("spawn")
    barrier, calls = ctx.Barrier(2), ctx.Value("i", 0)
    workers = [ctx.Process(target=renew, args=(barrier, calls)) for _ in range(2)]
    for worker in workers:
        worker.start()
    try:
        for worker in workers:
            worker.join(30)
            assert worker.exitcode == 0
        assert calls.value == 1
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.kill()
                worker.join()


def test_browser_callback_and_ssh_stdin_only(monkeypatch, capsys):
    calls = []
    params = {}
    results = []
    threads = []

    def ssh(args, **kwargs):
        assert kwargs["check"] is True and "StrictHostKeyChecking=yes" in args
        assert TOKEN not in str(args) and "env" not in kwargs
        calls.append(json.loads(kwargs["input"]))
        if len(calls) == 1:
            result = dict(client=None, host="urn:uuid:28c08aa5-6a48-41c9-86b2-613452bc898e", ticket="invented")
        else:
            result = {"enabled": True}
        return login.subprocess.CompletedProcess(args, 0, stdout=json.dumps(result).encode())

    def browser(url):
        assert url.startswith(login.AUTH + "/authorize?")
        params.update({k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})

        def request():
            with httpx.Client(trust_env=False) as client:
                for state in ("wrong", params["state"]):
                    query = urlencode(dict(code="test-code", state=state, client_id=CLIENT))
                    results.append(client.get(params["redirect_uri"] + "?" + query).status_code)

        thread = threading.Thread(target=request)
        threads.append(thread)
        thread.start()
        return True

    def exchange(form):
        assert form["redirect_uri"] == params["redirect_uri"]
        assert form["client_id"] == CLIENT
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == params["code_challenge"]
        return record()

    monkeypatch.setattr(login.subprocess, "run", ssh)
    monkeypatch.setattr(login.webbrowser, "open", browser)
    monkeypatch.setattr(login, "exchange", exchange)
    monkeypatch.setattr(login.uuid, "getnode", lambda: 1)
    assert login.connect("user@server")["enabled"]
    assert (login.AUTH, login.RESOURCE) == (plan.AUTH, plan.RESOURCE)
    assert params["client_id"] == "dynamic_agent_client" and params["agent_name_hint"] == "Nous"
    assert params["nonce"] == calls[0]["nonce"] and params["scope"] == login.SCOPE
    assert params["redirect_uri"].startswith("http://127.0.0.1:")
    assert calls[-1]["record"] == record()
    threads[0].join(5)
    assert results == [400, 200]
    assert not capsys.readouterr().err
    with pytest.raises(ValueError):
        login.connect("-oProxyCommand=anything")
