"""Provider requests from a CLI relay are fixed to the owner grant and bounded at both ends."""

import json
import os
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from nous.integrations.command_relay import DENIED, UNAVAILABLE, forward_request
from nous.integrations.service_credentials import ServiceConfig

PATH = "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
KEY = "sample-provider-credential"


@pytest.fixture
def relay():
    service = SimpleNamespace(
        url="https://provider.example",
        auth_header="x-goog-api-key",
        relay_paths=[PATH],
        relay_allow_get=False,
        max_bytes=8192,
        timeout_seconds=10,
    )
    store = SimpleNamespace(claim_relay_call=AsyncMock(return_value=True), open_key=AsyncMock(return_value=KEY))
    return service, store, uuid4(), AsyncMock()


def provider(handler):
    @asynccontextmanager
    async def client(base, limit, timeout):
        assert base == "https://provider.example"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock:
            yield mock

    return client


@pytest.mark.parametrize(
    "grants,method,body,content_type",
    [
        (["PATCH"], "PATCH", b"[]", "application/json; charset=utf-8"),
        (["PUT"], "PUT", b"\x00\xff", "application/octet-stream"),
        (["*"], "DELETE", None, None),
        (["*"], "HEAD", None, None),
        (["*"], "PROPFIND", None, None),
    ],
)
async def test_explicit_methods_and_body_types(relay, grants, method, body, content_type):
    relay[0].relay_methods = grants

    def serve(req):
        assert req.url.path == "/v2/items/one" and req.url.query == b"view=full"
        assert req.method == method and req.content == (body or b"")
        assert req.headers.get("content-type") == content_type and req.headers["x-goog-api-key"] == KEY
        if body is None:
            return httpx.Response(204)
        return httpx.Response(200, content=b"\x00\xa1", headers={"content-type": "image/png"})

    result = await forward_request(
        *relay,
        "/v2/items/one?view=full",
        body,
        method=method,
        content_type=content_type,
        client_factory=provider(serve),
    )
    assert result == ((200, "image/png", b"\x00\xa1") if body is not None else (204, "application/octet-stream", b""))
    relay[1].claim_relay_call.assert_awaited_once()


@pytest.mark.parametrize(
    "method,path,content_type",
    [
        ("GET", "/x", None),
        ("CONNECT", "/x", None),
        ("TRACE", "/x", None),
        ("TRACK", "/x", None),
        ("PUT", "//other.example/x", None),
        ("PUT", "/%5Fnous/jobs/a", None),
        ("PUT", "/x?%6bey=over", None),
        ("PUT", "/x", "text/plain\r\nAuthorization: bad"),
    ],
)
async def test_explicit_policy_denies_before_claim(relay, method, path, content_type):
    relay[0].relay_methods = ["PUT"] if method == "GET" else ["*"]
    assert await forward_request(*relay, path, None, method=method, content_type=content_type) == DENIED
    relay[1].claim_relay_call.assert_not_called()


@pytest.mark.parametrize(
    "options",
    [
        {"relay_methods": ["CONNECT"]},
        {"relay_methods": ["*", "GET"]},
        {"relay_methods": ["GET", "GET"]},
        {"relay_methods": ["get"]},
        {"relay_methods": ["HEAD"], "relay_allow_get": True},
        {"relay_methods": ["POST"], "relay_paths": ["/v1"]},
        {
            "relay_methods": ["GET", "POST"],
            "job": {
                "launch_path": "/v1",
                "id_path": "name",
                "poll_path": "/v1/{id}",
                "done_path": "done",
                "result_path": "out",
            },
        },
        {
            "relay_methods": ["PUT"],
            "job": {"id_path": "name", "poll_path": "/v1/{id}", "done_path": "done", "result_path": "out"},
        },
    ],
)
def test_invalid_grants_rejected(options):
    with pytest.raises(ValueError):
        ServiceConfig(
            name="relay",
            url="https://provider.example",
            auth_header="Authorization",
            mode="relay",
            relay_key_env="TEST_API_KEY",
            relay_base_env="TEST_BASE_URL",
            **options,
        )


@pytest.mark.parametrize("path", ["/v1beta/interactions/job-42", "/v1beta/files/id:download?alt=media"])
async def test_get_polls_or_downloads_only_after_opt_in(relay, path):
    hits = []

    def serve(req):
        hits.append(req)
        assert req.method == "GET" and req.content == b""
        assert req.url.raw_path.decode() == path and req.headers["x-goog-api-key"] == KEY
        return httpx.Response(200, content=b"sample", headers={"Content-Type": "video/mp4"})

    client = provider(serve)
    assert await forward_request(*relay, path, None, client_factory=client) == DENIED
    relay[0].relay_allow_get = True
    assert await forward_request(*relay, path, None, client_factory=client) == (200, "video/mp4", b"sample")
    assert await forward_request(*relay, path, b"{}", client_factory=client) == DENIED
    relay[1].claim_relay_call.assert_awaited_once()
    assert len(hits) == 1


@pytest.mark.parametrize(
    "path",
    [
        "https://other.example/download",
        "//other.example/a",
        "/a#fragment",
        "/a?%6bey=override",
        "/a?ACCESS_TOKEN=override",
    ],
)
async def test_get_cannot_override_origin_or_authentication(relay, path):
    relay[0].relay_allow_get = True
    assert await forward_request(*relay, path, None) == DENIED
    relay[1].claim_relay_call.assert_not_called()


@pytest.mark.parametrize(
    "path,body",
    [
        ("//other.example", b"{}"),
        (PATH + "&key=extra", b"{}"),
        (PATH, b"not JSON"),
        (PATH, b"[]"),
        (PATH, bytes(1024 * 1024 + 1)),
    ],
    ids=["other-origin", "query", "invalid", "array", "oversize"],
)
async def test_refused_before_claim(relay, path, body):
    assert await forward_request(*relay, path, body) == DENIED
    relay[1].claim_relay_call.assert_not_called()


@pytest.mark.parametrize("scenario", ["ok", "quota", "redirect", "echo", "revoked", "oversize"])
@pytest.mark.parametrize("method", ["POST", "GET"])
async def test_forwarding(relay, scenario, method):
    relay[0].relay_allow_get = method == "GET"
    body = None if method == "GET" else b"{}"

    def serve(req):
        assert str(req.url) == "https://provider.example" + PATH and req.headers["x-goog-api-key"] == KEY
        assert req.method == method and req.content == (body or b"")
        if scenario == "redirect":
            return httpx.Response(307, headers={"Location": "https://other.example/"})
        if scenario == "revoked":
            relay[-1].side_effect = ValueError("expired")
        if scenario == "oversize":
            return httpx.Response(200, content=bytes(8193), headers={"Content-Type": "application/json"})
        return httpx.Response(
            200, text=KEY if scenario == "echo" else "data: ok\n\n", headers={"Content-Type": "text/event-stream"}
        )

    relay[1].claim_relay_call.return_value = scenario != "quota"
    result = await forward_request(*relay, PATH, body, client_factory=provider(serve))
    if scenario == "ok":
        assert result == (200, "text/event-stream", b"data: ok\n\n")
    elif scenario == "quota":
        assert result == DENIED
        relay[1].open_key.assert_not_called()
    elif scenario == "revoked":
        assert result == DENIED
    else:
        assert result == UNAVAILABLE


@pytest.mark.parametrize("status,expected", [(400, 400), (404, 404), (429, 429), (500, 502), (503, 502)])
async def test_a_provider_refusal_reaches_the_command_and_its_failure_does_not(relay, status, expected):
    error = json.dumps({"error": {"code": status, "message": "each text part needs speech_metadata.speaker"}})

    def serve(req):
        return httpx.Response(status, text=error, headers={"Content-Type": "application/json"})

    result = await forward_request(*relay, PATH, b'{"contents": []}', client_factory=provider(serve))
    assert result == ((status, "application/json", error.encode()) if expected == status else UNAVAILABLE)


async def test_a_provider_refusal_that_echoes_the_key_is_withheld(relay):
    def serve(req):
        return httpx.Response(400, text=f"bad key {KEY}", headers={"Content-Type": "application/json"})

    assert await forward_request(*relay, PATH, b'{"contents": []}', client_factory=provider(serve)) == UNAVAILABLE


@pytest.mark.skipif(os.environ.get("NOUS_TEST_GEMINI_CLI") != "1", reason="requires the isolated CLI fixture")
async def test_gemini_cli_with_local_provider(relay):
    import shutil
    import tempfile

    from test_box_server import GOAL, ID, Box

    from nous.box.client import BoxClient
    from nous.box.protocol import Limits

    root = tempfile.mkdtemp(dir="/tmp")
    work = tempfile.mkdtemp(dir="/dev/shm")
    box = Box(root, work)
    requests = []

    def serve(req):
        requests.append(req.url.raw_path.decode())
        assert req.headers["x-goog-api-key"] == KEY
        event = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "RELAY_OK"}]}, "finishReason": "STOP"}]
        }
        return httpx.Response(
            200, content=("data: " + json.dumps(event) + "\n\n").encode(), headers={"Content-Type": "text/event-stream"}
        )

    async def forward(path, body):
        return await forward_request(*relay, path, body, client_factory=provider(serve))

    try:
        box.start()
        box.hold()
        result = await BoxClient(box.sock).run_relay(
            "mkdir -p ~/.gemini && "
            """printf '%s' '{"security":{"auth":{"selectedType":"gemini-api-key"}}}' > ~/.gemini/settings.json && """
            "GEMINI_CLI_TRUST_WORKSPACE=true /opt/cli/node-linux "
            "/opt/cli/node_modules/@google/gemini-cli/bundle/gemini.js -m gemini-2.5-flash -p 'Reply with RELAY_OK'",
            goal=GOAL,
            goal_id=ID,
            task=1,
            cwd=".",
            timeout=70,
            key_env="GEMINI_API_KEY",
            base_env="GOOGLE_GEMINI_BASE_URL",
            auth_header="X-Goog-Api-Key",
            forward=forward,
            limits=Limits(floor_mb=0, work_floor_mb=0),
        )
        assert result.exit == 0 and "RELAY_OK" in result.out.head, (result, requests)
        assert requests and all(target == PATH for target in requests)
    finally:
        box.end()
        shutil.rmtree(root)
        shutil.rmtree(work)


async def test_an_exact_target_relay_withholds_a_key_hidden_by_json_escapes(relay):
    escaped = r'{"echo": "\u0073' + KEY[1:] + '"}'
    assert KEY.encode() not in escaped.encode()

    def serve(req):
        return httpx.Response(200, text=escaped, headers={"Content-Type": "application/json"})

    assert await forward_request(*relay, PATH, b'{"contents": []}', client_factory=provider(serve)) == UNAVAILABLE
