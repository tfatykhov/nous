"""Validation and display are local. An authorized web_fetch may separately add a picture."""

import json
import socket
from pathlib import Path

import pytest
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, World, ev

from nous.api import chat_media, owner_chat

CASES = json.loads((Path(__file__).parent / "fixtures/chat/web-media.json").read_text())
DATA = CASES[1]["input"]


@pytest.mark.parametrize("case", CASES)
def test_shared_examples_are_only_data(case, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("DNS"))
    part = chat_media.normalize(dict(case["input"], reason="why", site="other", html="bad", type="surface"))
    assert part == case["part"]
    assert chat_media.lines(part) == case["fallback"]


@pytest.mark.parametrize(
    "url",
    [
        None,
        7,
        "https://",
        "/file.png",
        "file:///tmp/f",
        "javascript:void(0)",
        "http://example.org",
        "https://name@a.test",
        "https://:pw@a.test",
        "https://@a.test",
        "https://a.test:99999",
        "https://a.test/\n",
        "https://a.test/\x7f",
        "https://a.test/\u0085",
        "https://a.test/\\test",
        "https://localhost",
        "https://printer/",
        "https://desk.LOCAL./image.jpg",
        "https://nas.lan:8443/clip.mp4",
        "https://camera.home.arpa/",
        "https://files.internal/",
        "https://home.arpa/",
        "https://printer./",
        "https://sub.LOCALHOST.",
        "https://ｌｏｃａｌｈｏｓｔ",
        "https://%6cocalhost",
        "https://10.0.0.1",
        "https://169.254.169.254/",
        "https://[::1]/v.mp4",
        "https://[::ffff:192.168.1.1]",
        "https://[fe80::1%25eth0]",
        "https://０x７f.1",
        "https://0x7f.1.",
        "https://127.1",
        "https://0177.0.0.1",
        "https://2130706433",
        "https://127%2e0.0.1",
        "https://a.test/" + "a" * 2034,
    ],
)
def test_refused_addresses(url):
    with pytest.raises(ValueError, match="HTTPS"):
        chat_media.normalize(dict(DATA, url=url))


def test_public_literals_names_and_limits():
    for host in ("8.8.8.8", "[2606:4700:4700::1111]", "xn--bcher-kva.example"):
        assert chat_media.normalize(dict(DATA, url="https://" + host))["site"] == host.strip("[]")
    assert chat_media.normalize(dict(DATA, url="https://Bücher.example"))["site"] == "xn--bcher-kva.example"
    url = "https://a.test/".ljust(2048, "a")
    assert chat_media.normalize(dict(DATA, url=url))["url"] == url
    for change in [{"kind": "iframe"}, {"title": ""}, {"title": 3}, {"title": "x\ny"}]:
        with pytest.raises(ValueError):
            chat_media.normalize(DATA | change)


@pytest.mark.parametrize("origin", ["companion", "telegram"])
async def test_six_successes_per_reply_even_if_tools_are_rebuilt(db, origin):
    chat = World(db).app.state.owner_chat
    turn = owner_chat.Turn(1, origin, "s")
    tool = chat._tools(turn)["show_web_media"][1]
    assert (await tool(**dict(DATA, url="")))[1]
    for _ in range(6):
        assert await tool(**DATA) == (CASES[1]["fallback"] if origin == "telegram" else "Shown.", False)
    assert (await chat._tools(turn)["show_web_media"][1](**DATA))[1]


async def test_admitted_telegram_and_companion_tools_and_media_opt_in(db):
    w = World(db)

    async def script(model, last):
        if len(model.calls) % 2:
            yield ev("tool_start", tool_name="show_web_media", tool_id="t1", block_index=0)
            yield ev("tool_input_delta", json.dumps(dict(DATA, reason="clip")), block_index=0)
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "More.")
            yield ev("done", stop_reason="end_turn")

    w.model.script = script
    await w.telegram("Show a clip", "s")
    await w.say("Show a clip")
    rows = await w.settled()
    tg, result, app, done = w.model.payloads
    assert tg["tools"] == app["tools"]
    assert any(t["name"] == "show_web_media" and not t.get("defer_loading") for t in app["tools"])
    assert DATA["url"] in str(result["messages"][-1]) and "Shown." in str(done["messages"][-1])
    assert rows[1]["parts"] == [{"type": "text", "text": "More."}]
    assert rows[3]["parts"][0] == {"type": "text", "text": CASES[1]["fallback"]}
    response = await _send(w.app, "GET", "/conversation/messages?media=1", headers=HEADERS)
    assert response.json()["messages"][-1]["parts"] == [CASES[1]["part"], {"type": "text", "text": "More."}]
