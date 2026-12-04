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

PATH = "/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
KEY = "sample-provider-credential"


@pytest.fixture
def relay():
    service = SimpleNamespace(
        url="https://provider.example",
        auth_header="x-goog-api-key",
        relay_paths=[PATH],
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
async def test_forwarding(relay, scenario):
    def serve(req):
        assert str(req.url) == "https://provider.example" + PATH and req.headers["x-goog-api-key"] == KEY
        assert req.content == b"{}"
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
    result = await forward_request(*relay, PATH, b"{}", client_factory=provider(serve))
    if scenario == "ok":
        assert result == (200, "text/event-stream", b"data: ok\n\n")
    elif scenario == "quota":
        assert result == DENIED
        relay[1].open_key.assert_not_called()
    elif scenario == "revoked":
        assert result == DENIED
    else:
        assert result == UNAVAILABLE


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
