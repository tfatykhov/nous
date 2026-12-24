"""Real chat turns and proof checks. Only the remote network is simulated."""

import asyncio
import io
import json
import logging
import os
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import test_companion_proof as proofs
from fetch_support import FakeServerBackend, fake_network, http_response
from PIL import Image
from test_companion_proof import GOOD, OWN, app_, call
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, World, ev

from nous.api import media_previews as mp
from nous.api import safe_fetch
from nous.api.tools import ToolDispatcher
from nous.api.web_tools import register_web_tools
from nous.cognitive.execution_ledger import classify_side_effect

BASE = "/companion/previews/"
YT = "youtube-aBc_12-Def0"
VIMEO = "vimeo-123456789012"
PICTURE = {"kind": "picture", "url": "https://example.org/garden.png", "title": "Garden"}
DEVICE = {"X-Nous-Device-Token": GOOD}


def image(fmt="PNG", size=(32, 18)):
    stream = io.BytesIO()
    Image.new("RGB", size, "red").save(stream, fmt)
    return stream.getvalue() + b"private trailer"


@pytest.fixture
def cache(db, tmp_path, monkeypatch):
    chat = World(db).app.state.owner_chat
    chat.files.root = tmp_path
    monkeypatch.setattr(safe_fetch, "_resolve_host", lambda host: ["8.8.8.8"])
    return chat.previews


@pytest.mark.parametrize("mode", ["allowed", "unoffered", "gate", "private", "invalid", "telegram"])
async def test_picture_in_real_turn(db, tmp_path, monkeypatch, mode):
    w = World(db)
    w.app.state.owner_chat.files.root = tmp_path
    dispatcher = ToolDispatcher()
    if mode != "unoffered":
        register_web_tools(dispatcher, w.settings, MagicMock())
    w.runner.set_dispatcher(dispatcher)
    w.runner._tool_call_recorder = recorder = MagicMock()
    w.settings.outside_content_tagging_mode = "on"
    w.cognitive.note_tool_dispatch = MagicMock()
    if mode == "gate":

        async def check(name, *args, **kw):
            return SimpleNamespace(approved=name != "web_fetch", reason="test", suggestion=None)

        w.settings.action_gating_mode = "enforce"
        w.runner._action_gate = SimpleNamespace(check=check)
    monkeypatch.setattr(safe_fetch, "_resolve_host", lambda host: ["10.0.0.2" if mode == "private" else "8.8.8.8"])

    async def script(model, last):
        if len(model.calls) == 1:
            yield ev("tool_start", tool_name="show_web_media", tool_id="t1", block_index=0)
            yield ev(
                "tool_input_delta", json.dumps(dict(PICTURE, reason="look", preview={"key": "fake"})), block_index=0
            )
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "Done.")
            yield ev("done", stop_reason="end_turn")

    w.model.script = script
    network = FakeServerBackend(lambda *a: http_response(body=b"not an image" if mode == "invalid" else image()))
    with fake_network(network):
        if mode == "telegram":
            picture = MagicMock(wraps=w.app.state.owner_chat.previews.picture)
            monkeypatch.setattr(w.app.state.owner_chat.previews, "picture", picture)
            await w.telegram("Show a picture", "test")
            await w.settled()
            assert PICTURE["url"] in str(w.model.payloads[-1]["messages"][-1])
            assert [c.args[0].tool_name for c in recorder.record.call_args_list] == ["show_web_media"]
            picture.assert_not_called()
            assert not network.requests
            return
        await w.say("Show a picture")
        await w.settled()
        assert "Shown." in str(w.model.payloads[-1]["messages"][-1])
        response = await _send(w.app, "GET", "/conversation/messages?media=1", headers=HEADERS)
        part = response.json()["messages"][-1]["parts"][0]
        assert part["url"] == PICTURE["url"]
        calls = [c.args[0] for c in recorder.record.call_args_list]
        assert [c.tool_name for c in calls] == ["show_web_media", "web_fetch"]
        assert calls[0].turn_id == calls[1].turn_id
        actions = w.runner._ledgers[calls[1].session_id].actions
        assert [(a.tool_name, a.status) for a in actions] == [
            ("show_web_media", "success"),
            ("web_fetch", {"gate": "blocked", "unoffered": "blocked", "allowed": "success"}.get(mode, "error")),
        ]
        assert actions[1].side_effect_type == classify_side_effect("web_fetch")
        assert calls[1].refused_by == {"gate": "action_gate", "unoffered": "offered_set"}.get(mode)
        assert calls[1].outcome == {"gate": "gated", "unoffered": "refused", "allowed": "ran"}.get(mode, "error")
        if mode == "allowed":
            preview = part["preview"]
            assert mp.PICTURE.fullmatch(preview["key"])
            assert (preview["width"], preview["height"]) == (32, 18)
            w.cognitive.note_tool_dispatch.assert_any_call(calls[1].session_id, "web_fetch", {"url": PICTURE["url"]})
            saved = await _send(w.app, "GET", BASE + preview["key"], headers=HEADERS)
            assert saved.status_code == 200 and saved.content.startswith(b"\xff\xd8")
        else:
            assert "preview" not in part
        assert len(network.requests) == (1 if mode in ("allowed", "invalid") else 0)


async def test_permissions_and_switches(cache, monkeypatch):
    app, settings, *_ = app_(monkeypatch, True)
    settings.companion_chat_enabled = True
    app.state.owner_chat.previews = cache
    network = FakeServerBackend(lambda *a: http_response(body=image()))
    with fake_network(network):
        picture = BASE + (await cache.picture(PICTURE["url"]))["key"]
        for path in [picture, BASE + YT]:
            assert (await call(app, "GET", path)).status_code == 403
        assert (await call(app, "GET", picture, headers=DEVICE)).status_code == 403
        assert (await call(app, "GET", BASE + YT, headers=DEVICE)).status_code == 200
        monkeypatch.setattr(proofs, "DEV", replace(proofs.DEV, chat_allowed=True))
        assert (await call(app, "GET", picture, headers=DEVICE)).status_code == 200
        assert (await call(app, "GET", BASE + "picture-" + "a" * 32, headers=OWN)).status_code == 404
        settings.companion_chat_enabled = False
        assert (await call(app, "GET", picture, headers=OWN)).status_code == 404
        assert (await call(app, "GET", BASE + YT, headers=DEVICE)).status_code == 200
        settings.a2ui_enabled = False
        assert (await call(app, "GET", BASE + YT, headers=DEVICE)).status_code == 503
        assert len(network.requests) == 2


async def test_fixed_hosts_fallback_concurrency_and_cache(cache, caplog):
    def respond(address, line, headers):
        assert not {"cookie", "referer", "authorization"} & headers.keys()
        if line.endswith(("maxresdefault.jpg HTTP/1.1", "sddefault.jpg HTTP/1.1")):
            return http_response(404)
        if headers["host"] == "vimeo.com":
            return http_response(body=b'{"thumbnail_url":"https://i.vimeocdn.com/pic.jpg","author":"unused"}')
        return http_response(body=image("JPEG", (1600, 900)))

    network = FakeServerBackend(respond)
    caplog.set_level(logging.INFO)
    with fake_network(network):
        answers = await asyncio.gather(cache.video(YT), cache.video(YT), cache.video(VIMEO))
        for answer in answers:
            assert answer.status_code == 200
            assert answer.headers["content-type"] == "image/jpeg"
            assert answer.headers["cache-control"] == "private"
            assert answer.headers["x-content-type-options"] == "nosniff"
            assert b"private trailer" not in answer.body
            assert Image.open(io.BytesIO(answer.body)).size == (1280, 720)
        assert (await cache.video(YT)).body == answers[0].body
        assert (await cache.video(VIMEO)).body == answers[-1].body
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in cache.root.iterdir())
        assert sorted((h["host"], line.split()[1]) for _, line, h in network.requests) == sorted(
            [
                ("i.ytimg.com", "/vi/aBc_12-Def0/maxresdefault.jpg"),
                ("i.ytimg.com", "/vi/aBc_12-Def0/sddefault.jpg"),
                ("i.ytimg.com", "/vi/aBc_12-Def0/mqdefault.jpg"),
                ("vimeo.com", "/api/oembed.json?url=https%3A%2F%2Fvimeo.com%2F123456789012"),
                ("i.vimeocdn.com", "/pic.jpg"),
            ]
        )
        assert "aBc_12-Def0" not in caplog.text and "8.8.8.8" not in caplog.text


@pytest.mark.parametrize("available", ["maxresdefault", "sddefault", "mqdefault"])
async def test_only_youtube_sd_is_cropped_to_the_middle(cache, available):
    picture = Image.new("RGB", (640, 480), "black")
    picture.paste("red", (0, 60, 640, 420))
    raw = io.BytesIO()
    picture.save(raw, "JPEG")

    def respond(address, line, headers):
        if line.endswith(f"/{available}.jpg HTTP/1.1"):
            return http_response(body=raw.getvalue())
        return http_response(404)

    network = FakeServerBackend(respond)
    with fake_network(network):
        result = await cache.video(YT)
        assert result.status_code == 200
        assert (await cache.video(YT)).body == result.body
    with Image.open(io.BytesIO(result.body)) as saved:
        if available == "sddefault":
            assert saved.size == (640, 360)
            assert min(saved.getpixel((320, y))[0] for y in (0, 359)) > 180
            assert len(network.requests) == 2
        else:
            assert saved.size == (640, 480)
            assert saved.getpixel((320, 0))[0] < 10


async def test_keys_and_fixed_host_no_redirect(cache):
    network = FakeServerBackend(lambda *a: http_response(302, {"Location": "https://other.example/test"}))
    with fake_network(network):
        for key in [YT + "a", YT[:-1], YT[:-1] + ".", VIMEO + "0", "vimeo-١", "../a", "picture-" + "a" * 32]:
            assert (await cache.video(key)).status_code == 404
        assert not network.requests
        assert (await cache.video(YT)).status_code == 404
        assert (await cache.video(YT)).status_code == 404
        assert len(network.requests) == 1
        assert 3500 < cache._misses[YT] - time.monotonic() <= 3600


@pytest.mark.parametrize(
    "bad", ["http://i.vimeocdn.com/a", "https://i.vimeocdn.com.example.org/a", "https://i.vimeocdn.com@evil.example/a"]
)
async def test_vimeo_rejects_untrusted_thumbnail(cache, bad):
    network = FakeServerBackend(lambda *a: http_response(body=json.dumps({"thumbnail_url": bad}).encode()))
    with fake_network(network):
        assert (await cache.video(VIMEO)).status_code == 404
        assert len(network.requests) == 1


async def test_four_slots_and_network_miss(cache, monkeypatch):
    active = peak = 0

    async def unavailable(*a, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        raise safe_fetch.FetchUnavailable("offline")

    monkeypatch.setattr(safe_fetch, "fetch_checked", unavailable)
    await asyncio.gather(*(cache.video(f"vimeo-{i}") for i in range(9)))
    assert peak == 4
    assert 55 < cache._misses["vimeo-0"] - time.monotonic() <= 60


async def test_picture_limits_and_redirects(cache):
    for data in (b"invalid", image("BMP"), image() + b"x" * 10_000_000, image("PNG", (4097, 4096))):
        with fake_network(FakeServerBackend(lambda *a: http_response(body=data))):
            assert await cache.picture(PICTURE["url"]) is None
    assert not cache.root.exists()
    for fmt in ("GIF", "WEBP", "JPEG", "PNG"):

        def respond(addr, line, headers):
            if "garden" in line:
                return http_response(302, {"Location": "https://other.example/file"})
            return http_response(body=image(fmt, (2000, 1000)))

        with fake_network(FakeServerBackend(respond)):
            p = await cache.picture(PICTURE["url"])
            assert (p["width"], p["height"]) == (1568, 784)
    with fake_network(FakeServerBackend(lambda *a: http_response(302, {"Location": "https://127.0.0.1/file"}))):
        assert await cache.picture(PICTURE["url"]) is None


async def test_combined_sweep(cache, monkeypatch):
    now = time.time()
    cache.root.mkdir()
    for name, days in [("vimeo-1", 31), ("picture-old", 366), ("picture-fresh", 50), ("vimeo-2", 10)]:
        path = cache.root / (name + ".jpg")
        path.write_bytes(b"123456")
        ts = now - days * 86400
        os.utime(path, (ts, ts))
    cache.sweep(now - 365 * 86400)
    assert {p.stem for p in cache.root.iterdir()} == {"picture-fresh", "vimeo-2"}
    monkeypatch.setattr(mp, "CACHE_BYTES", 10)
    cache.sweep(now - 365 * 86400)
    assert [p.stem for p in cache.root.iterdir()] == ["vimeo-2"]
