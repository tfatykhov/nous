"""The check that a request carries the owner's or the proxy's secret (``nous/api/owner_guard.py``). No database."""

from __future__ import annotations

import hashlib
import logging
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse

from nous.api.owner_guard import (
    CARD_DECISION,
    CHAT,
    CHAT_NOT_ALLOWED,
    COMPANION,
    DEVICE_TOKEN_HEADER,
    DEVICE_TOKEN_REJECTED,
    DEVICE_TOKEN_UNCHECKED,
    GRANTS,
    OWNER,
    OWNER_SECRET_HEADER,
    PROXY_SECRET_HEADER,
    Caller,
    OwnerGuard,
)

OWNER_VALUE = "owner-only-test-value"
PROXY_VALUE = "proxy-only-test-value"
OWNER_DIGEST = hashlib.sha256(OWNER_VALUE.encode()).hexdigest()
PROXY_DIGEST = hashlib.sha256(PROXY_VALUE.encode()).hexdigest()


def _settings(owner: object = OWNER_DIGEST, proxy: object = PROXY_DIGEST) -> SimpleNamespace:
    return SimpleNamespace(owner_route_secret_sha256=owner, mcp_client_ui_secret_sha256=proxy)


class _Counter:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, request: Request) -> JSONResponse:
        self.calls += 1
        return JSONResponse({"ok": True})


def _app(guard: OwnerGuard, handler: _Counter) -> Starlette:
    return Starlette(routes=[guard.route("/x", handler, methods=["GET", "POST"])])


async def _post(app: Starlette, **kwargs: object) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        return await client.post("/x", **kwargs)


async def _get(app: Starlette, **kwargs: object) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        return await client.get("/x", **kwargs)


def _request(method: str = "POST", headers: dict[str, str] | None = None) -> Request:
    raw = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in (headers or {}).items()]
    return Request({"type": "http", "method": method, "path": "/a2ui/action", "headers": raw, "query_string": b""})


DEVICE = SimpleNamespace(id="00000000-0000-4000-8000-000000000001", name="Pixel 7", installation_id="inst-1")
TOKEN = "nd1_" + "A" * 43  # token-shaped


class _Devices:
    """A device store stand-in: ``verify`` answers ``DEVICE`` when ``result`` (else None), or raises ``error``, and
    counts its calls."""

    def __init__(self, result: bool = True, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls = 0

    async def verify(self, token: str | None) -> SimpleNamespace | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return DEVICE if self.result else None


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {OWNER_SECRET_HEADER: "wrong-owner-value"},
        {PROXY_SECRET_HEADER: "wrong-proxy-value"},
        {PROXY_SECRET_HEADER: OWNER_VALUE},
        {OWNER_SECRET_HEADER: PROXY_VALUE},
    ],
    ids=["none", "wrong-owner", "wrong-proxy", "owner-value-in-proxy-header", "proxy-value-in-owner-header"],
)
async def test_a_call_with_neither_secret_is_403_and_the_handler_never_runs(headers: dict[str, str]) -> None:
    handler = _Counter()
    response = await _post(_app(OwnerGuard(_settings()), handler), json={}, headers=headers)
    assert response.status_code == 403
    assert response.json() == {"error": "forbidden"}
    assert handler.calls == 0


async def test_either_secret_lets_the_call_through() -> None:
    handler = _Counter()
    app = _app(OwnerGuard(_settings()), handler)
    owner = await _post(app, json={}, headers={OWNER_SECRET_HEADER: OWNER_VALUE})
    proxy = await _post(app, json={}, headers={PROXY_SECRET_HEADER: PROXY_VALUE})
    assert (owner.status_code, proxy.status_code) == (200, 200)
    assert handler.calls == 2


@pytest.mark.parametrize("settings", [SimpleNamespace(), _settings(owner="", proxy="")], ids=["no-attrs", "empty"])
async def test_with_no_digest_set_every_call_is_refused(settings: SimpleNamespace) -> None:
    guard = OwnerGuard(settings)
    assert guard.configured is False
    handler = _Counter()
    app = _app(guard, handler)
    for headers in ({OWNER_SECRET_HEADER: OWNER_VALUE}, {PROXY_SECRET_HEADER: PROXY_VALUE}, {OWNER_SECRET_HEADER: ""}):
        response = await _post(app, json={}, headers=headers)
        assert response.status_code == 403
    assert handler.calls == 0


@pytest.mark.parametrize(
    "raw", ["abc", "z" * 64, "é" * 64, 5, None], ids=["short", "not-hex", "non-ascii", "int", "none"]
)
async def test_a_value_that_is_not_a_digest_counts_as_unset(raw: object) -> None:
    guard = OwnerGuard(_settings(owner=raw, proxy=raw))
    assert guard.configured is False
    handler = _Counter()
    app = _app(guard, handler)
    for value in (OWNER_VALUE, PROXY_VALUE, "abc", "z" * 64):
        response = await _post(app, json={}, headers={OWNER_SECRET_HEADER: value})
        assert response.status_code == 403
        response = await _post(app, json={}, headers={PROXY_SECRET_HEADER: value})
        assert response.status_code == 403
    assert handler.calls == 0


@pytest.mark.parametrize(
    "settings",
    [SimpleNamespace(), _settings(owner="", proxy=""), _settings(owner=OWNER_DIGEST, proxy=""), _settings(proxy="")],
    ids=["no-attrs", "both-empty", "owner-only", "proxy-empty"],
)
@pytest.mark.parametrize("header", [OWNER_SECRET_HEADER, PROXY_SECRET_HEADER])
async def test_an_empty_header_never_matches_an_unset_digest(settings: SimpleNamespace, header: str) -> None:
    """An empty value in either header proves nothing, whichever digest is unset: an empty header must never equal
    an empty digest."""
    guard = OwnerGuard(settings)
    request = _request(headers={header: "", "content-type": "application/json"})
    assert guard.proof(request) is None
    assert guard.allows(request) is False
    assert await guard.grants(request, OWNER) is False
    assert await guard.grants(request, CARD_DECISION) is False
    handler = _Counter()
    response = await _post(_app(guard, handler), json={}, headers={header: ""})
    assert response.status_code == 403
    assert handler.calls == 0


@pytest.mark.parametrize("raw", [f"{OWNER_DIGEST}  -", OWNER_DIGEST.upper()], ids=["sha256sum", "upper"])
async def test_sha256sum_output_is_accepted(raw: str) -> None:
    guard = OwnerGuard(_settings(owner=raw, proxy=""))
    assert guard.configured is True
    response = await _post(_app(guard, _Counter()), json={}, headers={OWNER_SECRET_HEADER: OWNER_VALUE})
    assert response.status_code == 200


async def test_a_settings_object_with_only_one_digest_works() -> None:
    guard = OwnerGuard(SimpleNamespace(owner_route_secret_sha256=OWNER_DIGEST))
    app = _app(guard, _Counter())
    assert (await _post(app, json={}, headers={OWNER_SECRET_HEADER: OWNER_VALUE})).status_code == 200
    assert (await _post(app, json={}, headers={PROXY_SECRET_HEADER: PROXY_VALUE})).status_code == 403


async def test_a_proxy_call_must_be_json() -> None:
    handler = _Counter()
    app = _app(OwnerGuard(_settings()), handler)
    proxy = {PROXY_SECRET_HEADER: PROXY_VALUE}
    plain = await _post(app, content=b"{}", headers={**proxy, "content-type": "text/plain"})
    smuggled = await _post(app, content=b"{}", headers={**proxy, "content-type": "text/plain; application/json"})
    assert (plain.status_code, smuggled.status_code) == (415, 415)
    assert plain.json() == {"error": "Content-Type must be application/json"}
    assert handler.calls == 0
    charset = await _post(app, content=b"{}", headers={**proxy, "content-type": "application/json; charset=utf-8"})
    assert charset.status_code == 200
    read = await _get(app, headers=proxy)
    assert read.status_code == 200


async def test_an_owner_call_is_not_held_to_the_json_rule() -> None:
    app = _app(OwnerGuard(_settings()), _Counter())
    response = await _post(app, content=b"{}", headers={OWNER_SECRET_HEADER: OWNER_VALUE, "content-type": "text/plain"})
    assert response.status_code == 200


async def test_the_refusal_logs_the_header_names_and_never_a_value(caplog: pytest.LogCaptureFixture) -> None:
    sent = "a-wrong-value-that-must-not-be-logged"
    caplog.set_level(logging.DEBUG)
    app = _app(OwnerGuard(_settings()), _Counter())
    response = await _post(app, json={}, headers={OWNER_SECRET_HEADER: sent})
    assert response.status_code == 403
    assert OWNER_SECRET_HEADER in caplog.text
    assert PROXY_SECRET_HEADER in caplog.text
    for record in caplog.records:
        assert sent not in record.getMessage()
        assert sent not in repr(record.args)


async def test_the_refusal_logs_the_route_template_and_never_the_callers_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    handler = _Counter()
    app = Starlette(routes=[OwnerGuard(_settings()).route("/things/{id}", handler, methods=["POST"])])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        response = await client.post("/things/caller-chosen-segment", json={})
    assert response.status_code == 403
    assert handler.calls == 0
    refusals = [record.getMessage() for record in caplog.records if "refused" in record.getMessage()]
    assert refusals == [f"refused POST /things/{{id}}: no valid {OWNER_SECRET_HEADER} or {PROXY_SECRET_HEADER}"]
    for record in caplog.records:
        if record.name.startswith("nous"):  # the server's records; the test client logs its own request line
            assert "caller-chosen-segment" not in record.getMessage() + repr(record.args)


def test_the_wrapper_is_marked() -> None:
    async def handler(request: Request) -> JSONResponse:
        return JSONResponse({})

    wrapped = OwnerGuard(_settings()).protect(handler, "/x")
    assert wrapped.owner_guarded is True
    assert wrapped.__name__ == "handler"
    route = OwnerGuard(_settings()).route("/x", handler, methods=["POST"])
    assert (route.path, route.methods, route.endpoint.owner_guarded) == ("/x", {"POST"}, True)


def test_the_proxy_header_name_is_the_mcp_routes_name() -> None:
    from nous.api import mcp_client_routes

    assert PROXY_SECRET_HEADER == mcp_client_routes.PROXY_SECRET_HEADER


def test_the_grants_table_is_the_rule() -> None:
    assert GRANTS == {
        "owner": frozenset({OWNER, CARD_DECISION, COMPANION, CHAT}),
        "proxy": frozenset({OWNER, CARD_DECISION, COMPANION, CHAT}),
        "device": frozenset({CARD_DECISION, COMPANION, CHAT}),  # chat: only a device the owner allowed
    }
    assert (OWNER, CARD_DECISION, COMPANION, CHAT, DEVICE_TOKEN_HEADER) == (
        "owner",
        "card_decision",
        "companion",
        "chat",
        "X-Nous-Device-Token",
    )


async def test_a_device_token_grants_the_card_decision_and_the_companion_and_nothing_else() -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    headers = {DEVICE_TOKEN_HEADER: TOKEN, "content-type": "application/json"}
    assert await guard.grants(_request(headers=headers), CARD_DECISION) is True
    assert await guard.grants(_request(headers=headers), COMPANION) is True
    assert devices.calls == 2
    assert await guard.grants(_request(headers=headers), OWNER) is False
    assert devices.calls == 2  # the owner capability never looks a device up
    handler = _Counter()
    response = await _post(_app(guard, handler), json={}, headers={DEVICE_TOKEN_HEADER: TOKEN})
    assert response.status_code == 403
    assert handler.calls == 0
    assert devices.calls == 2


async def test_with_no_device_store_a_device_header_grants_nothing() -> None:
    guard = OwnerGuard(_settings())
    request = _request(headers={DEVICE_TOKEN_HEADER: "a-device-token", "content-type": "application/json"})
    assert await guard.grants(request, CARD_DECISION) is False
    assert await guard.decide(request, CARD_DECISION) == (False, None)


async def test_a_proxy_proof_without_json_grants_no_capability() -> None:
    guard = OwnerGuard(_settings())
    proxy = {PROXY_SECRET_HEADER: PROXY_VALUE}
    smuggled = _request(headers={**proxy, "content-type": "text/plain; application/json"})
    assert await guard.grants(smuggled, CARD_DECISION) is False
    assert await guard.grants(smuggled, OWNER) is False
    charset = _request(headers={**proxy, "content-type": "application/json; charset=utf-8"})
    assert await guard.grants(charset, CARD_DECISION) is True
    owner_plain = _request(headers={OWNER_SECRET_HEADER: OWNER_VALUE, "content-type": "text/plain"})
    assert await guard.grants(owner_plain, CARD_DECISION) is True
    assert await guard.grants(_request("GET", headers=proxy), OWNER) is True


async def test_a_store_error_is_an_unchecked_token_and_not_a_rejected_one(caplog: pytest.LogCaptureFixture) -> None:
    token = "nd1_" + "L" * 43  # token-shaped, so the store is asked
    caplog.set_level(logging.DEBUG)
    devices = _Devices(error=RuntimeError(f"boom {token}"))
    guard = OwnerGuard(_settings(), devices=devices)
    request = _request(headers={DEVICE_TOKEN_HEADER: token, "content-type": "application/json"})
    assert await guard.decide(request, CARD_DECISION) == (False, DEVICE_TOKEN_UNCHECKED)
    assert devices.calls == 1
    assert "RuntimeError" in caplog.text
    for record in caplog.records:
        assert token not in record.getMessage()
        assert token not in repr(record.args)
        assert record.exc_info is None


async def test_a_token_no_live_device_has_is_a_rejected_token() -> None:
    devices = _Devices(result=False)
    guard = OwnerGuard(_settings(), devices=devices)
    request = _request(headers={DEVICE_TOKEN_HEADER: TOKEN, "content-type": "application/json"})
    assert await guard.decide(request, CARD_DECISION) == (False, "device_token_rejected")
    assert devices.calls == 1


async def test_an_oversize_device_header_is_refused_without_a_lookup() -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    request = _request(headers={DEVICE_TOKEN_HEADER: "x" * 201, "content-type": "application/json"})
    assert await guard.decide(request, CARD_DECISION) == (False, None)
    assert devices.calls == 0


# ---- resolve: who the caller is ---------------------------------------------------------------------------------

JSON_TYPE = {"content-type": "application/json"}


@pytest.mark.parametrize("capability", [CARD_DECISION, COMPANION])
async def test_resolve_names_each_caller(capability: str) -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    owner = await guard.resolve(_request(headers={OWNER_SECRET_HEADER: OWNER_VALUE}), capability)
    proxy = await guard.resolve(_request(headers={PROXY_SECRET_HEADER: PROXY_VALUE, **JSON_TYPE}), capability)
    device = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE}), capability)
    nobody = await guard.resolve(_request(headers=JSON_TYPE), capability)
    assert owner == Caller(True, None, "owner", None) and owner.key == "owner"
    assert proxy == Caller(True, None, "proxy", None) and proxy.key == "proxy"
    assert device == Caller(True, None, "device", DEVICE) and device.key == f"device:{DEVICE.id}"
    assert nobody == Caller(False, None, None, None) and nobody.key == "anonymous"
    assert devices.calls == 1  # only the device call looked one up


async def test_resolve_holds_the_owner_capability_back_from_a_device() -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    caller = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE}), OWNER)
    assert caller == Caller(False, None, None, None)
    assert caller.key == "anonymous"
    assert devices.calls == 0
    owner = await guard.resolve(_request(headers={OWNER_SECRET_HEADER: OWNER_VALUE}), OWNER)
    assert owner.granted is True


@pytest.mark.parametrize(
    "wrong",
    [{OWNER_SECRET_HEADER: "a-wrong-value"}, {PROXY_SECRET_HEADER: "a-wrong-value"}, {OWNER_SECRET_HEADER: ""}],
    ids=["wrong-owner", "wrong-proxy", "empty-owner"],
)
async def test_a_wrong_secret_plus_a_valid_token_is_refused_by_resolve_and_by_decide(
    wrong: dict[str, str],
) -> None:
    """A request that presents a secret and fails it is not rescued by a device token: ``resolve`` and ``decide``
    refuse it, with no lookup."""
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    request = _request(headers={**wrong, DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE})
    caller = await guard.resolve(request, CARD_DECISION)
    assert caller == Caller(False, None, None, None)
    assert await guard.decide(request, CARD_DECISION) == (False, None)
    assert await guard.grants(request, CARD_DECISION) is False
    assert devices.calls == 0


@pytest.mark.parametrize("capability", [OWNER, CARD_DECISION, COMPANION])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {OWNER_SECRET_HEADER: OWNER_VALUE},
        {PROXY_SECRET_HEADER: PROXY_VALUE, **JSON_TYPE},
        {PROXY_SECRET_HEADER: PROXY_VALUE, "content-type": "text/plain"},
        {DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE},
        {DEVICE_TOKEN_HEADER: "K7QM-2XRD", **JSON_TYPE},
        {DEVICE_TOKEN_HEADER: "nd1_" + "A" * 197, **JSON_TYPE},
        {OWNER_SECRET_HEADER: "a-wrong-value", DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE},
        {PROXY_SECRET_HEADER: "a-wrong-value", DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE},
    ],
    ids=[
        "none",
        "owner",
        "proxy",
        "proxy-text",
        "device",
        "code",
        "oversize",
        "wrong-owner+device",
        "wrong-proxy+device",
    ],
)
@pytest.mark.parametrize("live", [True, False], ids=["live", "not-live"])
async def test_decide_is_resolves_answer_as_a_pair(headers: dict[str, str], capability: str, live: bool) -> None:
    """One rule: ``decide`` answers ``(granted, refusal)`` exactly as ``resolve`` does, for every proof."""
    guard = OwnerGuard(_settings(), devices=_Devices(result=live))
    caller = await guard.resolve(_request(headers=headers), capability)
    assert await guard.decide(_request(headers=headers), capability) == (caller.granted, caller.refusal)


async def test_a_wrong_owner_secret_beside_the_right_proxy_secret_is_the_proxy() -> None:
    """The rule is about a secret that fails with no secret that matches: ``proof`` still finds the proxy's."""
    guard = OwnerGuard(_settings(), devices=_Devices(result=True))
    request = _request(headers={OWNER_SECRET_HEADER: "a-wrong-value", PROXY_SECRET_HEADER: PROXY_VALUE, **JSON_TYPE})
    assert await guard.resolve(request, CARD_DECISION) == Caller(True, None, "proxy", None)


@pytest.mark.parametrize(
    "token",
    [
        "a-device-token",
        "K7QM-2XRD",
        "K7QM2XRD",
        "nd2_" + "A" * 43,
        "nd1_" + "A" * 42,
        "nd1_" + "A" * 44,
        "nd1_" + "A" * 42 + "=",
    ],
    ids=["free-text", "pairing-code", "pairing-code-bare", "wrong-prefix", "short", "long", "padding"],
)
async def test_a_malformed_token_is_rejected_with_no_lookup(token: str) -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    caller = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: token, **JSON_TYPE}), CARD_DECISION)
    assert caller == Caller(False, DEVICE_TOKEN_REJECTED, None, None)
    assert caller.key == "anonymous"
    assert devices.calls == 0


async def test_an_oversize_or_empty_token_is_a_plain_refusal_with_no_lookup() -> None:
    devices = _Devices(result=True)
    guard = OwnerGuard(_settings(), devices=devices)
    for token in ("nd1_" + "A" * 197, ""):
        caller = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: token, **JSON_TYPE}), CARD_DECISION)
        assert caller == Caller(False, None, None, None)
    assert devices.calls == 0


async def test_resolve_a_token_no_live_device_has_is_rejected() -> None:
    devices = _Devices(result=False)
    guard = OwnerGuard(_settings(), devices=devices)
    caller = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE}), COMPANION)
    assert caller == Caller(False, DEVICE_TOKEN_REJECTED, None, None)
    assert devices.calls == 1


async def test_resolve_a_store_error_is_an_unchecked_token_logged_by_class(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    devices = _Devices(error=RuntimeError(f"boom {TOKEN}"))
    guard = OwnerGuard(_settings(), devices=devices)
    caller = await guard.resolve(_request(headers={DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE}), CARD_DECISION)
    assert caller == Caller(False, DEVICE_TOKEN_UNCHECKED, None, None)
    assert "RuntimeError" in caplog.text
    for record in caplog.records:
        assert TOKEN not in record.getMessage() + repr(record.args)
        assert record.exc_info is None


async def test_resolve_with_no_store_grants_a_device_nothing() -> None:
    caller = await OwnerGuard(_settings()).resolve(
        _request(headers={DEVICE_TOKEN_HEADER: TOKEN, **JSON_TYPE}), CARD_DECISION
    )
    assert caller == Caller(False, None, None, None)


async def test_resolve_holds_a_proxy_call_to_the_json_rule() -> None:
    guard = OwnerGuard(_settings())
    proxy = {PROXY_SECRET_HEADER: PROXY_VALUE}
    smuggled = await guard.resolve(
        _request(headers={**proxy, "content-type": "text/plain; application/json"}), COMPANION
    )
    assert smuggled == Caller(False, None, "proxy", None)
    assert smuggled.key == "anonymous"  # an unproven caller never has a window of its own
    read = await guard.resolve(_request("GET", headers=proxy), COMPANION)
    assert read == Caller(True, None, "proxy", None)


# ---- the chat capability: a device holds it only when the owner has allowed it -----------------------------------


class _ChatDevices(_Devices):
    def __init__(self, allowed: bool, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.device = SimpleNamespace(**{**vars(DEVICE), "chat_allowed": allowed})

    async def verify(self, token: str | None) -> SimpleNamespace | None:
        return self.device if await super().verify(token) else None


async def test_a_device_holds_chat_only_when_the_owner_allowed_it() -> None:
    headers = {DEVICE_TOKEN_HEADER: TOKEN}
    allowed = await OwnerGuard(_settings(), devices=_ChatDevices(True)).resolve(_request(headers=headers), CHAT)
    assert (allowed.granted, allowed.refusal, allowed.proof) == (True, None, "device")
    refused = await OwnerGuard(_settings(), devices=_ChatDevices(False)).resolve(_request(headers=headers), CHAT)
    assert (refused.granted, refused.refusal, refused.proof) == (False, CHAT_NOT_ALLOWED, "device")
    assert refused.device is not None and refused.key == "anonymous"
    # the flag changes nothing for the other capabilities, which every live device holds
    for capability in (CARD_DECISION, COMPANION):
        got = await OwnerGuard(_settings(), devices=_ChatDevices(False)).resolve(_request(headers=headers), capability)
        assert got.granted is True
    # a device that is not a real flag (None, a string, a mock) is not allowed
    for flag in (None, "yes", 1):
        guard = OwnerGuard(_settings(), devices=_ChatDevices(flag))  # type: ignore[arg-type]
        assert (await guard.resolve(_request(headers=headers), CHAT)).granted is False
    # and never owner
    guard = OwnerGuard(_settings(), devices=_ChatDevices(True))
    assert (await guard.resolve(_request(headers=headers), OWNER)).granted is False


async def test_a_store_fault_is_told_from_a_refusal_for_chat_too() -> None:
    headers = {DEVICE_TOKEN_HEADER: TOKEN}
    guard = OwnerGuard(_settings(), devices=_ChatDevices(True, error=RuntimeError(f"boom {TOKEN}")))
    assert await guard.resolve(_request(headers=headers), CHAT) == Caller(False, DEVICE_TOKEN_UNCHECKED)
    assert await guard.resolve(_request(headers=headers), COMPANION) == Caller(False, DEVICE_TOKEN_UNCHECKED)


async def test_the_owner_and_the_proxy_hold_chat_with_no_lookup() -> None:
    devices = _ChatDevices(False)
    guard = OwnerGuard(_settings(), devices=devices)
    proxy = {PROXY_SECRET_HEADER: PROXY_VALUE, "content-type": "application/json"}
    for headers in ({OWNER_SECRET_HEADER: OWNER_VALUE}, proxy):
        assert (await guard.resolve(_request(headers={**headers, DEVICE_TOKEN_HEADER: TOKEN}), CHAT)).granted is True
    assert devices.calls == 0


async def test_a_refused_chat_call_is_logged_once_a_minute_per_method_path_code_and_device(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    now = [0.0]
    guard = OwnerGuard(_settings(), devices=_ChatDevices(False), clock=lambda: now[0])

    async def refuse(method: str, path: str, headers: dict[str, str]) -> int:
        request = _request(method, headers=headers)
        guard.chat_refusal(request, await guard.resolve(request, CHAT), path)
        return sum(record.getMessage().startswith("refused ") for record in caplog.records)

    phone = {DEVICE_TOKEN_HEADER: TOKEN}
    assert [await refuse("GET", "/a", phone) for _ in range(3)] == [1, 1, 1]
    assert await refuse("POST", "/a", phone) == 2  # another method
    assert await refuse("GET", "/b", phone) == 3  # another path
    assert await refuse("GET", "/a", {}) == 4  # another code, no device
    guard._devices.device = SimpleNamespace(**{**vars(guard._devices.device), "id": "another"})
    assert await refuse("GET", "/a", phone) == 5  # another device
    now[0] = 59.9
    assert await refuse("GET", "/a", phone) == 5
    now[0] = 60.0
    assert await refuse("GET", "/a", phone) == 6
    assert len(guard._chat_logged) == 1  # what is past its minute is forgotten
