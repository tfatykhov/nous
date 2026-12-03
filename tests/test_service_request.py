"""Credentialed fixed requests with a local HTTP transport. No provider calls."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import struct
import subprocess
import sys
import wave
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from nous.integrations.service_request import ServiceRequestError, request_output
from nous.security import guarded_http as transport


def descriptor(**overrides):
    values = {
        "url": "https://synth.example.test/render",
        "auth_header": "Authorization",
        "request_template": {"contents": [{"parts": [{"text": "{{input}}"}]}], "format": "wav"},
        "response_path": "",
        "extension": "wav",
        "mime_type": "audio/wav",
        "max_bytes": 2048,
        "timeout_seconds": 2,
    }
    return SimpleNamespace(**(values | overrides))


KEY = "Bearer test-secret-token-4321"
INPUT = 'line 1\n"quoted" {{input}}'


def client(handler):
    @asynccontextmanager
    async def factory(url, limit, timeout):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
            yield http

    return factory


def wav():
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        stream.writeframes(
            b"".join(struct.pack("<h", round(8000 * math.sin(2 * math.pi * 440 * n / 8000))) for n in range(800))
        )
    return out.getvalue()


@pytest.mark.parametrize("mode", ["raw", "json", "data_uri"])
async def test_playable_audio_from_fixed_requests(mode):
    audio = wav()
    encoded = base64.b64encode(audio).decode("ascii")
    service = descriptor(response_path="" if mode == "raw" else "candidates.0.content.parts.0.inlineData.data")

    def reply(request):
        assert request.method == "POST" and str(request.url) == service.url
        assert request.headers["Authorization"] == KEY
        assert json.loads(request.content) == {"contents": [{"parts": [{"text": INPUT}]}], "format": "wav"}
        if mode == "raw":
            return httpx.Response(200, headers={"Content-Type": "audio/wav; x=1"}, content=audio)
        data = encoded if mode == "json" else "data:audio/wav;base64," + encoded
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": data}}]}}]},
        )

    result = await request_output(service, KEY, INPUT, client_factory=client(reply))
    assert result == audio
    with wave.open(io.BytesIO(result), "rb") as media:
        assert media.getnframes() == 800 and media.getframerate() == 8000
    assert service.request_template["contents"][0]["parts"][0]["text"] == "{{input}}"


@pytest.mark.parametrize(
    ("path", "response"),
    [
        ("", httpx.Response(302, headers={"location": "https://elsewhere.example.test/"})),
        ("", httpx.Response(403, content=KEY)),
        ("", httpx.Response(200, headers={"Content-Type": "text/plain"}, content=b"wrong format")),
        ("", httpx.Response(200, headers={"Content-Type": "audio/wav"}, content=b"x" * 2049)),
        ("", httpx.Response(200, headers={"Content-Type": "audio/wav"}, content=KEY.encode())),
        ("part.0.data", httpx.Response(200, json={"part": [{"data": "bad*base64"}]})),
        ("part.2.data", httpx.Response(200, json={"part": [{"data": "eA=="}]})),
        ("data", httpx.Response(200, json={"data": "data:text/plain;base64,eA=="})),
        ("data", httpx.Response(200, json={"mimeType": "text/html", "data": "eA=="})),
        ("data", httpx.Response(200, json={"data": base64.b64encode(KEY.split()[1].encode()).decode()})),
        ("data", httpx.Response(200, json={"data": base64.b64encode(bytes(2049)).decode()})),
        ("data", httpx.Response(200, json={"data": "eA==", "junk": "y" * 80000})),
    ],
)
async def test_refusals_never_return_service_or_input_text(path, response):
    calls = []

    def reply(request):
        calls.append(request.url)
        return response

    with pytest.raises(ServiceRequestError) as exc:
        await request_output(descriptor(response_path=path), KEY, INPUT, client_factory=client(reply))
    assert len(calls) == 1
    assert KEY not in str(exc.value) and INPUT not in str(exc.value)
    assert exc.value.__context__ is None


async def test_deadline_includes_opening_the_client():
    @asynccontextmanager
    async def slow(url, limit, timeout):
        await asyncio.sleep(1)
        yield None

    with pytest.raises(ServiceRequestError, match="timed out"):
        await request_output(descriptor(timeout_seconds=0.01), KEY, INPUT, client_factory=slow)


async def test_input_byte_limit_precedes_network_access():
    def unexpected(*args):
        pytest.fail("over-limit input opened a connection")

    with pytest.raises(ServiceRequestError):
        await request_output(descriptor(), KEY, "\u00e9" * 2049, client_factory=unexpected)


@pytest.mark.parametrize("url", ["http://public.example.test/file", "https://private.example.test/file"])
async def test_public_service_factory_refuses_unsafe_endpoints_locally(monkeypatch, url):
    async def resolve(*args):
        return ["127.0.0.1"]

    monkeypatch.setattr(transport, "_resolve", resolve)
    with pytest.raises(transport.BlockedAddress):
        async with transport.public_service_client(url, 1024, 1):
            pytest.fail("unsafe destination admitted")


async def test_public_service_client_pins_origin_and_withholds_debug_response_headers(monkeypatch, caplog):
    url = "https://synth.example.test/output"

    async def resolve(_host, _port):
        return ["93.184.216.34"]

    def open_client(allow, limit, *, origin, timeout):
        assert allow == frozenset() and origin == url and limit == 2048 and timeout == 2
        return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200)))

    monkeypatch.setattr(transport, "_resolve", resolve)
    monkeypatch.setattr(transport, "guarded_client", open_client)
    with caplog.at_level(logging.DEBUG, logger="httpcore.http11"):
        async with transport.public_service_client(url, 2048, 2):
            logging.getLogger("httpcore.http11").debug("provider response header %s", KEY)
        logging.getLogger("httpcore.http11").debug("outside the credentialed call")
    assert KEY not in caplog.text and "outside the credentialed call" in caplog.text


def test_service_transport_imports_without_mcp_sdk():
    # A fresh interpreter exercises the no-SDK installation even when the suite has imported MCP elsewhere.
    source = (
        "import sys; sys.modules['mcp'] = None; "
        "from nous.security.guarded_http import public_service_client; "
        "from nous.integrations.service_request import request_output; "
        "assert 'nous.mcp_client' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", source], check=True, timeout=30)
