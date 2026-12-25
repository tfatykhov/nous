"""Owner chat files through the real routes, dispatcher, ledger and database. No live Telegram calls."""

import hashlib
import io
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image
from sqlalchemy import select
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, OWNER_CHAT, World, ev

from nous.api import chat_files, owner_chat
from nous.api.execution_context import ChatDelivery, ExecutionContext
from nous.api.telegram_tools import register_telegram_tools
from nous.api.tools import ToolDispatcher
from nous.cognitive.claim_verifier import ClaimVerifier
from nous.cognitive.execution_ledger import CHAT_FILE_SHOWN, ExecutionLedger
from nous.cognitive.ledger_store import LedgerStore
from nous.storage.models import ChatFile, ChatMessage, ExecutionLedgerEntry

CASES = json.loads((Path(__file__).parent / "fixtures/chat/files.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[case["input"]["name"] for case in CASES])
def test_shared_cases(case):
    shown = chat_files.part(ChatFile(**case["input"]), case.get("seconds"))
    assert shown == case["part"]
    for files in (True, False):
        assert owner_chat._shown_part("assistant", shown, {}, False, False, files) == (
            shown if files else case["fallback"]
        )


def picture(fmt="PNG"):
    stream = io.BytesIO()
    Image.new("RGB", (30, 20)).save(stream, format=fmt)
    return stream.getvalue()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP"])
def test_picture_headers(fmt):
    assert chat_files._type(picture(fmt)) == (chat_files.IMAGES[fmt], 30, 20)


@pytest.fixture
def world(db, tmp_path):
    w = World(db)
    w.chat = w.app.state.owner_chat
    w.settings.workspace_dir = str(tmp_path)
    w.root = tmp_path / "kept"
    w.chat.files = chat_files.ChatFiles(db, w.settings.agent_id, w.root)
    w.source = tmp_path / "blue.png"
    w.source.write_bytes(picture())
    w.http = AsyncMock()
    w.http.post.return_value = httpx.Response(200, json={"ok": True, "result": {"message_id": 87}})
    return w


def wire(w, token=""):
    w.settings.telegram_bot_token = token
    w.dispatcher = ToolDispatcher()
    register_telegram_tools(w.dispatcher, w.settings, w.http)
    w.runner.set_dispatcher(w.dispatcher)

    async def script(model, last):
        if len(model.calls) % 2:
            yield ev("tool_start", tool_name="send_file", tool_id="file", block_index=0)
            yield ev("tool_input_delta", json.dumps(w.args), block_index=0)
            yield ev("block_stop", block_index=0)
            yield ev("done", stop_reason="tool_use")
        else:
            yield ev("text_delta", "Done.")
            yield ev("done", stop_reason="end_turn")

    w.args = {"file_path": str(w.source), "caption": "Blue glaze"}
    w.model.script = script


async def read(w, path, headers=HEADERS):
    return await _send(w.app, "GET", "/conversation/" + path, headers=headers)


@pytest.mark.asyncio
async def test_tokenless_app_and_access(world):
    w = world
    wire(w)
    w.runner.set_ledger_store(LedgerStore(w.db, w.settings.agent_id))
    w.args["cleanup"] = True
    await w.say("Show it")
    old = (await w.settled())[-1]
    assert old["parts"][0] == {"type": "text", "text": "Picture: " + w.source.name}
    assert not w.source.exists()
    w.http.post.assert_not_called()
    result = w.model.payloads[-1]["messages"][-1]["content"][0]
    assert not result["is_error"] and result["content"] == CHAT_FILE_SHOWN
    saved = (await w.rows())[-1].parts[0]
    assert saved["type"] == "image" and saved["caption"] == "Blue glaze"
    assert (await read(w, "messages?files=1")).json()["messages"][-1]["parts"][0] == saved
    assert (await read(w, "messages?files=true")).json()["messages"][-1]["parts"] == old["parts"]
    key = saved["id"]
    path = "files/" + key
    w.source.write_bytes(b"changed")
    async with w.db.session() as s:
        row = await s.get(ChatFile, UUID(key))
        row.name = 'café "bleu".png'
        await s.commit()
    head = await _send(w.app, "HEAD", "/conversation/" + path, headers=HEADERS)
    assert head.status_code == 200 and not head.content and int(head.headers["content-length"]) == len(picture())
    r = await read(w, path)
    assert r.status_code == 200 and r.content == picture()
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"] == "inline; filename*=UTF-8''caf%C3%A9%20%22bleu%22.png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    download = await read(w, path + "?download=1")
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.headers["content-type"] == chat_files.BINARY
    assert (await read(w, path, {})).status_code == 403
    assert (await read(w, "files/" + str(uuid4()))).status_code == 404
    assert (await read(w, "files/.." + key)).status_code == 404
    assert (await chat_files.ChatFiles(w.db, "another", w.root).serve(key, False)).status_code == 404
    async with w.db.session() as s:
        row = await s.get(ChatFile, UUID(key))
        assert row.message_id == old["id"] and row.sha256 == hashlib.sha256(picture()).hexdigest()
        entry = await s.scalar(select(ExecutionLedgerEntry).where(ExecutionLedgerEntry.agent_id == w.settings.agent_id))
        assert entry.status == "success" and entry.external_ref == f"chat:{key}"
    w.settings.companion_chat_enabled = False
    assert (await read(w, path)).status_code == 404
    w.settings.companion_chat_enabled = True
    (w.root / key).unlink()
    assert (await read(w, path)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("page.png", b"<html>not a photo</html>"),
        ("image.svg", b"<svg/>"),
        ("week.pdf", b"%PDF-1.7"),
        ("clip.mp4", b"just text"),
        ("song.mp3", b"MZ" + bytes(60) + b"PE\0\0"),
        ("page.mp3", b"ID3\x04\0\0\0\0\0\0<html>not a song</html>"),
        ("audio.webm", b"\x1aE\xdf\xa3\x42\x82\x84webmA_OPUS"),
    ],
)
async def test_disguised_download(world, name, data):
    w = world
    w.source = w.source.with_name(name)
    wire(w)
    w.source.write_bytes(data)
    await w.say("Show it")
    await w.settled()
    saved = (await w.rows())[-1].parts[0]
    assert saved["type"] == "file" and saved["width"] is None
    r = await read(w, "files/" + saved["id"])
    assert r.content == data and r.headers["content-type"] == chat_files.BINARY
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "media", "data"),
    [
        ("boat.bin", "video/mp4", b"\0\0\0\x18ftypisom" + bytes(12) + b"hdlr" + bytes(8) + b"vide"),
        ("sail.mov", "video/mp4", b"\0\0\0\x18ftypqt  " + bytes(12) + b"hdlr" + bytes(4) + b"mhlrvide"),
        ("sky.webm", "video/webm", b"\x1aE\xdf\xa3\x42\x82\x84webm\x86\x85V_VP9"),
    ],
)
async def test_inline_video_ranges(world, name, media, data):
    w = world
    w.source = w.source.with_name(name)
    w.source.write_bytes(data)
    wire(w, "test")
    if name.endswith(".mov"):
        await w.telegram("Send", "s")
        assert w.http.post.await_args.args[0].endswith("/sendDocument")
    else:
        await w.say("Show")
    assert (await w.settled())[-1]["parts"][0] == {"type": "text", "text": "Video: " + name}
    video = (await read(w, "messages?files=1")).json()["messages"][-1]["parts"][0]
    assert video["type"] == "video" and video["media_type"] == media
    assert video["width"] is video["height"] is None
    assert "preview" not in video and "seconds" not in video
    path = "files/" + video["id"]
    assert (await read(w, path + "?preview=1")).status_code == 404
    for spec, start, end in [("5-12", 5, 13), ("-5", len(data) - 5, len(data))]:
        r = await read(w, path, {**HEADERS, "Range": "bytes=" + spec})
        assert r.status_code == 206 and r.content == data[start:end]
        assert r.headers["accept-ranges"] == "bytes"
        assert r.headers["content-range"] == f"bytes {start}-{end - 1}/{len(data)}"
        assert r.headers["content-type"] == media
        assert r.headers["content-disposition"].startswith("inline;")
        assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert (await read(w, path, {**HEADERS, "Range": "bytes=99999-"})).status_code == 416
    download = await read(w, path + "?download=1")
    assert download.headers["content-type"] == chat_files.BINARY
    assert download.headers["content-disposition"].startswith("attachment;")
    assert download.content == data


MP3 = (b"\xff\xfb\x90\0" + bytes(413)) * 2  # MPEG-1 Layer III, 128 kbit/s at 44.1 kHz: 417 bytes a frame
SOUNDS = [
    ("page.html", "audio/mpeg", MP3),
    ("tune.mp3", "audio/mpeg", b"ID3\x04\0\0\0\0\x01\x02" + bytes(130) + MP3),
    ("voice.m4a", "audio/mp4", b"\0\0\0\x18ftypM4A " + bytes(12) + b"hdlr" + bytes(8) + b"soun"),
    ("bell.bin", "audio/wav", b"RIFF\x24\0\0\0WAVEfmt " + bytes(28)),
    ("birds.opus", "audio/ogg", b"OggS" + bytes(24) + b"OpusHead" + bytes(11)),
    ("strings.flac", "audio/flac", b"fLaC" + bytes(38)),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "media", "data"), SOUNDS, ids=[sound[0] for sound in SOUNDS])
async def test_audio_plays_inline_and_stays_a_file_part(world, name, media, data):
    w = world
    w.source = w.source.with_name(name)
    w.source.write_bytes(data)
    wire(w, "test")
    if name.endswith(".flac"):
        await w.telegram("Send", "s")
        assert w.http.post.await_args.args[0].endswith("/sendDocument")
    else:
        await w.say("Play")
    assert (await w.settled())[-1]["parts"][0] == {"type": "text", "text": "File: " + name}
    sound = (await read(w, "messages?files=1")).json()["messages"][-1]["parts"][0]
    assert sound["type"] == "file" and sound["media_type"] == media and sound["width"] is None
    path = "files/" + sound["id"]
    whole = await read(w, path)
    part = await read(w, path, {**HEADERS, "Range": "bytes=5-12"})
    assert whole.status_code == 200 and whole.content == data and whole.headers["accept-ranges"] == "bytes"
    assert part.status_code == 206 and part.content == data[5:13]
    assert part.headers["content-range"] == f"bytes 5-12/{len(data)}"
    for r in (whole, part):
        assert r.headers["content-type"] == media
        assert r.headers["content-disposition"].startswith("inline;")
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
        assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert (await read(w, path, {**HEADERS, "Range": "bytes=99999-"})).status_code == 416
    assert (await read(w, path + "?preview=1")).status_code == 404
    download = await read(w, path + "?download=1")
    assert download.headers["content-type"] == chat_files.BINARY and download.content == data
    assert download.headers["content-disposition"].startswith("attachment;")
    # A copy from before audio was recognised keeps its stored type and its download.
    async with w.db.session() as s:
        (await s.get(ChatFile, UUID(sound["id"]))).media_type = chat_files.BINARY
        await s.commit()
    old = await read(w, path)
    assert old.headers["content-type"] == chat_files.BINARY
    assert old.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize(
    "data",
    [
        MP3[:417] + b"<script>",  # one frame, then something else
        MP3[:3],
        b"ID3 is the name of a tag",
        b"ID3\x04\0\0\x7f\x7f\x7f\x7f" + MP3,  # the tag ends beyond the file
        b"\xff\xfe<\0h\0t\0m\0l\0>\0",  # UTF-16 text
        (b"\xff\xf1\x50\x80\x02\x1f\xfc" + bytes(9)) * 3,  # raw AAC
        b"RIFF\x24\0\0\0AVI LIST" + bytes(28),
        b"OggS" + bytes(24) + b"\x80theora" + bytes(40) + b"OggS" + bytes(24) + b"\x01vorbis",
        b"OggS" + bytes(24) + b"fishead\0",
    ],
)
def test_other_bytes_are_not_audio(data):
    assert chat_files._type(data) == (chat_files.BINARY, None, None)


def test_a_track_with_pictures_makes_it_a_video():
    data = b"\0\0\0\x18ftypM4A " + bytes(12) + b"".join(b"hdlr" + bytes(8) + t + bytes(20) for t in (b"soun", b"vide"))
    assert chat_files._type(data)[0] == "video/mp4"


@pytest.mark.asyncio
async def test_telegram_copies_sent_bytes_and_keeps_the_same_prompt(world):
    w = world
    wire(w, "test")
    w.settings.cache_split_system_prompt = True
    w.cognitive.pre_turn.return_value.sections_by_tier = {"static": "Stable", "dynamic": "Here"}

    async def sent(*args, **kw):
        w.source.write_bytes(b"new")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 87}})

    w.http.post.side_effect = sent
    await w.telegram("Send", "s")
    await w.say("Show")
    await w.settled()
    tg, answer, app, app_answer = w.model.payloads
    assert json.dumps(tg["tools"]) == json.dumps(app["tools"])
    assert json.dumps(tg["system"][:-1]) == json.dumps(app["system"][:-1])
    assert "Stable" in str(tg["system"][:-1])
    assert "File sent successfully" in str(answer["messages"][-1])
    assert CHAT_FILE_SHOWN in str(app_answer["messages"][-1])
    w.http.post.assert_awaited_once()
    first, second = [row.parts for row in await w.rows() if row.role == "assistant"]
    assert [p["type"] for p in first] == ["image", "text"]
    assert [p["type"] for p in second] == ["file", "text"]
    assert (w.root / first[0]["id"]).read_bytes() == picture()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["refused", "app-copy", "telegram-copy", "wrong-chat", "explicit", "step"])
async def test_delivery_outcomes(world, scenario):
    w = world
    wire(w, "test")
    w.args["cleanup"] = True
    if scenario == "refused":
        w.http.post.return_value = httpx.Response(400, json={"ok": False, "description": "refused"})
    if scenario.endswith("copy"):
        w.root.write_bytes(b"cannot store here")
    if scenario in ("wrong-chat", "explicit"):
        w.args["chat_id"] = OWNER_CHAT if scenario == "explicit" else "999"
    if scenario == "step":
        w.args["step_id"] = "unbound"
    if scenario in ("refused", "telegram-copy"):
        await w.telegram("Send", "s")
    else:
        await w.say("Send")
    await w.settled()
    result = w.model.payloads[-1]["messages"][-1]["content"][0]
    assert result["is_error"] == (scenario not in ("telegram-copy", "explicit"))
    assert w.http.post.await_count == int(scenario in ("refused", "telegram-copy", "explicit"))
    assert w.source.exists() == (scenario != "explicit")
    parts = (await w.rows())[-1].parts
    assert ("Sent to Telegram" in str(parts)) == (scenario == "telegram-copy")
    if scenario != "explicit":
        assert not any(p["type"] in ("image", "file") for p in parts)
        assert not w.root.is_dir() or not list(w.root.iterdir())


def test_only_app_success_backs_a_claim_about_attaching_here():
    ledger = ExecutionLedger("files")
    verifier = ClaimVerifier()
    claim = "I put the file in the chat."
    ledger.record("send_file", {"destination": "reply"}, "File sent successfully", "success")
    assert not verifier.verify(claim, [], ledger).verified
    ledger.record("send_file", {}, CHAT_FILE_SHOWN, "success")
    result = verifier.verify(claim, [], ledger)
    assert result.verified and result.claims[0].evidence == "exact"


def test_app_attachment_backs_a_send_to_the_owner_only():
    ledger = ExecutionLedger("files")
    verifier = ClaimVerifier()
    claim = "I've sent you the report"
    ledger.record("send_file", {}, CHAT_FILE_SHOWN, "error")
    assert not verifier.verify(claim, [], ledger).verified
    ledger.record("send_file", {}, CHAT_FILE_SHOWN, "success")
    result = verifier.verify(claim, [], ledger)
    assert result.verified and result.claims[0].evidence == "exact"
    for other in ("I emailed you the report.", "I sent the report via Telegram.", "I sent the report to Kim."):
        assert not verifier.verify(other, [], ledger).verified


@pytest.mark.asyncio
@pytest.mark.parametrize("telegram", [True, False])
async def test_refused_before_delivery(world, telegram):
    w = world
    wire(w, "test")
    w.settings.tool_offered_set_enforcement_mode = "enforce"
    w.cognitive.pre_turn.return_value.refuse_active = True
    if telegram:
        await w.telegram("Show", "s")
    else:
        await w.say("Show")
    await w.settled()
    assert not any(t["name"] == "send_file" for t in w.model.payloads[0]["tools"])
    assert w.model.payloads[-1]["messages"][-1]["content"][0]["is_error"]
    assert not w.root.exists()
    w.http.post.assert_not_called()


@pytest.mark.asyncio
async def test_non_chat_dispatch_has_no_injected_destination(world):
    w = world
    wire(w)
    assert not w.dispatcher.is_registered("send_file")
    assert w.dispatcher.is_registered("send_file", owner_chat=True)
    args = {"file_path": str(w.source), "_chat_delivery": "forged"}
    for kind in ("background", "heartbeat_check", "subtask", "interactive"):
        ctx = ExecutionContext(kind=kind)
        assert await w.dispatcher.dispatch("send_file", args, context=ctx) == ("Unknown tool: send_file", True)
    wire(w, "test")
    for kind in ("background", "heartbeat_check", "subtask"):
        ctx = ExecutionContext(kind=kind)
        result, failed = await w.dispatcher.dispatch("send_file", args, context=ctx)
        assert not failed and "File sent successfully" in result
        with pytest.raises(ValueError):
            ExecutionContext(kind=kind, chat_delivery=ChatDelivery(True, AsyncMock()))
    assert w.http.post.await_count == 3 and not w.root.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False])
async def test_unavailable_volume_keeps_file_rows(world, caplog, missing):
    w = world
    turn = await w.chat._begin("companion", "Picture")
    key = await w.chat.delivery(turn).save("blue.png", picture(), None)
    await w.chat.finish(turn, "done")
    async with w.db.session() as s:
        row = await s.get(ChatFile, UUID(key))
        row.created_at = datetime.now(UTC) - timedelta(days=2)
        await s.commit()
    w.root.rename(w.root.with_name("unmounted"))
    if not missing:
        w.root.mkdir()
    with caplog.at_level("WARNING", logger=chat_files.__name__):
        await w.chat.sweep()
    async with w.db.session() as s:
        assert await s.get(ChatFile, UUID(key)) is not None
    assert len([r for r in caplog.records if r.name == chat_files.__name__]) == 1


@pytest.mark.asyncio
async def test_file_database_failure_does_not_stop_message_retention(world, caplog):
    w = world
    async with w.db.session() as s:
        s.add(
            ChatMessage(
                agent_id=w.settings.agent_id,
                role="user",
                origin="companion",
                status="done",
                parts=[],
                created_at=datetime.now(UTC) - timedelta(days=366),
            )
        )
        await s.commit()
    w.chat.files.sweep = AsyncMock(side_effect=RuntimeError("database unavailable"))
    assert await w.chat.sweep() == 1
    assert "Could not sweep chat files (RuntimeError)" in caplog.text


@pytest.mark.asyncio
async def test_sweep_age_cap_orphans_and_running(world):
    w = world
    store = w.chat.files
    store.max_bytes = 8
    now = datetime.now(UTC)
    paths = {}

    async def add(name, age, *, status="done", agent=None):
        async with w.db.session() as s:
            message = ChatMessage(
                agent_id=agent or w.settings.agent_id,
                role="assistant",
                origin="companion",
                status=status,
                parts=[],
                created_at=now - timedelta(days=age),
            )
            s.add(message)
            await s.flush()
            row = store.prepare(message.id, name, b"abc", None)
            row.agent_id = message.agent_id
            row.created_at = message.created_at
            s.add(row)
            paths[name] = w.root / str(row.id)
            os.utime(paths[name], (row.created_at.timestamp(),) * 2)
            await s.commit()

    await add("old", 370)
    await add("running", 371, status="running")
    await add("other", 372, agent="other-" + uuid4().hex)
    await add("evicted", 10)
    await add("new", 4)
    await add("missing", 2)
    await add("grace", 0)
    paths["missing"].unlink()
    paths["grace"].unlink()
    for name in ("orphan", "fresh", "partial"):
        paths[name] = w.root / (str(uuid4()) + (".tmp" if name == "partial" else ""))
        paths[name].write_bytes(b"abc")
        if name != "fresh":
            os.utime(paths[name], ((now - timedelta(days=2)).timestamp(),) * 2)
    # Orphan previews age out by themselves or with the original, even if the preview is new.
    old = (now - timedelta(days=2)).timestamp()
    for name in ("orphan", "other", "missing", "evicted", "running", "old"):
        preview = paths[name].with_suffix(".jpg")
        preview.write_bytes(b"x")
        if name != "orphan":
            os.utime(preview, (old, old))
    loose = w.root / f"{uuid4()}.jpg"
    loose.write_bytes(b"x")
    os.utime(loose, (old, old))
    await w.chat.sweep()
    assert set(w.root.glob("*.jpg")) == {paths[name].with_suffix(".jpg") for name in ("running", "other")}
    assert {name for name, p in paths.items() if p.exists()} == {"running", "new", "fresh", "other"}
    async with w.db.session() as s:
        kept = await s.scalars(select(ChatFile.name).where(ChatFile.agent_id == w.settings.agent_id))
        assert set(kept) == {"running", "new", "grace"}
    assert (await read(w, "files/" + paths["evicted"].name)).status_code == 404


@pytest.mark.asyncio
async def test_file_is_saved_before_stop_and_header_cannot_be_split(world):
    w = world
    turn = await w.chat._begin("companion", "Picture")
    file_id = await w.chat.delivery(turn).save('a"\r\nname.gif', picture("GIF"), None)
    assert (await w.rows())[-1].parts[0]["id"] == file_id
    turn.stopped = True
    await w.chat.finish(turn, "interrupted")
    assert (await w.rows())[-1].parts[0]["id"] == file_id
    assert "%22%0D%0A" in (await read(w, "files/" + file_id)).headers["content-disposition"]


media_tools = pytest.mark.skipif(
    not all(shutil.which(name) for name in ("ffmpeg", "ffprobe", "prlimit")),
    reason="needs the Linux media tools from the runtime image",
)


def _movie(path, source, *, rotate=False, silent_track=False):
    def run(*args):
        subprocess.run(["ffmpeg", "-v", "error", *args], check=True, timeout=15)

    target = path.with_name("original.mp4") if rotate else path
    codec = "aac" if silent_track else "libvpx" if path.suffix == ".webm" else "mpeg4"
    run("-f", "lavfi", "-i", source, "-threads", "1", "-c", codec, str(target))
    if rotate:
        run("-display_rotation:v:0", "90", "-i", str(target), "-c", "copy", str(path))
    return path.read_bytes()


@media_tools
@pytest.mark.asyncio
@pytest.mark.parametrize("rotate", [False, True])
async def test_video_preview_size_rotation_access_and_quota(world, tmp_path, rotate):
    w = world
    data = _movie(tmp_path / "sail.mp4", "testsrc2=size=1600x900:rate=4:duration=2", rotate=rotate)
    turn = await w.chat._begin("companion", "Show it")
    key = await w.chat.delivery(turn).save("sail.mp4", data, "Boat")
    await w.chat.finish(turn, "done")
    video = (await read(w, "messages?files=1")).json()["messages"][-1]["parts"][0]
    assert video["preview"] is True and video["seconds"] == 2 and video["size"] == len(data)
    assert (video["width"], video["height"]) == ((900, 1600) if rotate else (1600, 900))
    assert (await read(w, "messages")).json()["messages"][-1]["parts"] == [{"type": "text", "text": "Video: sail.mp4"}]
    path = "files/" + key
    preview = path + "?preview=1"
    assert (await read(w, preview, {})).status_code == 403
    other = chat_files.ChatFiles(w.db, "another", w.root)
    assert (await other.serve(key, False, preview=True)).status_code == 404
    original = await read(w, path)
    assert original.content == data
    frame = await read(w, preview)
    assert frame.headers["content-type"] == "image/jpeg"
    for header in ("cache-control", "x-content-type-options", "content-security-policy"):
        assert frame.headers[header] == original.headers[header]
    with Image.open(io.BytesIO(frame.content)) as image:
        assert image.format == "JPEG"
        assert image.size == ((720, 1280) if rotate else (1280, 720))
    w.chat.files.max_bytes = len(data) + len(frame.content)
    await w.chat.sweep()
    assert (await read(w, preview)).content == frame.content
    w.chat.files.max_bytes -= 1
    await w.chat.sweep()
    assert not list(w.root.iterdir())
    assert (await read(w, preview)).status_code == 404


@media_tools
@pytest.mark.asyncio
@pytest.mark.parametrize("color", ["black", "white"])
async def test_daily_sweep_backfills_old_webm_and_skips_a_blank_start(world, tmp_path, color):
    w = world
    data = _movie(
        tmp_path / "sun.webm", f"color={color}:s=80x120:r=10:d=2,drawbox=color=red:t=fill:enable='gte(t,0.5)'"
    )
    turn = await w.chat._begin("companion", "Show it")
    with patch.object(w.chat.files, "preview", return_value=None):
        key = await w.chat.delivery(turn).save("sun.webm", data, None)
    turn.write("Done.")
    await w.chat.finish(turn, "done")
    path = "files/" + key + "?preview=1"
    assert (await read(w, path)).status_code == 404
    await w.chat.sweep()
    video, text = (await w.rows())[-1].parts
    assert video["preview"] and video["seconds"] == 2 and text["text"] == "Done."
    assert video["width"] == 80 and video["height"] == 120
    with Image.open(io.BytesIO((await read(w, path)).content)) as image:
        red, green, blue = image.getpixel((40, 60))
        assert red > 210 and max(green, blue) < 30
    with patch.object(w.chat.files, "preview") as again:
        await w.chat.sweep()
        again.assert_not_called()


@media_tools
@pytest.mark.asyncio
async def test_single_frame_clip_discard_and_no_picture_track(world, tmp_path):
    store = world.chat.files
    data = _movie(tmp_path / "short.mp4", "testsrc2=size=64x64:rate=25:duration=0.04")
    row = store.prepare(1, "short.mp4", data, None)
    assert store.preview(row) == 1
    assert len(list(world.root.iterdir())) == 2
    await store.discard(row)
    assert not list(world.root.iterdir())
    audio = _movie(tmp_path / "silent.mp4", "anullsrc=d=0.1", silent_track=True)
    row = store.prepare(1, "silent.mp4", audio, None)
    assert chat_files.part(row)["type"] == "file" and row.media_type == "audio/mp4"
    assert store.preview(row) is None
    assert list(world.root.iterdir()) == [world.root / str(row.id)]


@media_tools
@pytest.mark.parametrize(
    ("name", "media", "options"),
    [
        ("a.mp3", "audio/mpeg", ()),
        ("bare.mp3", "audio/mpeg", ("-write_id3v2", "0", "-write_xing", "0", "-ar", "24000")),
        ("a.m4a", "audio/mp4", ()),
        ("a.wav", "audio/wav", ()),
        ("a.ogg", "audio/ogg", ("-c:a", "libvorbis")),
        ("a.opus", "audio/ogg", ()),
        ("a.flac", "audio/flac", ()),
    ],
)
def test_encoded_audio_is_recognised(tmp_path, name, media, options):
    path = tmp_path / name
    source = ("-f", "lavfi", "-i", "sine=duration=0.5")
    subprocess.run(["ffmpeg", "-v", "error", *source, *options, str(path)], check=True, timeout=15)
    assert chat_files._type(path.read_bytes()) == (media, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("ffmpeg", 3)])
async def test_missing_or_slow_decoder_leaves_video_intact(world, failure):
    data = b"\0\0\0\x18ftypisom" + bytes(12) + b"hdlr" + bytes(8) + b"vide"
    turn = await world.chat._begin("companion", "Clip")
    with patch("nous.api.video_inspection.subprocess.run", side_effect=failure) as run:
        key = await world.chat.delivery(turn).save("clip.mp4", data, None)
    await world.chat.finish(turn, "done")
    assert 0 < run.call_args.kwargs["timeout"] <= 3
    assert (await read(world, "files/" + key)).content == data
    assert (await read(world, "files/" + key + "?preview=1")).status_code == 404
    assert "preview" not in (await world.rows())[-1].parts[0]


@pytest.mark.asyncio
async def test_preview_backfill_failure_does_not_block_quota_or_retention(world, caplog):
    w = world
    turn = await w.chat._begin("companion", "Pictures")
    first = await w.chat.delivery(turn).save("old.png", picture(), None)
    second = await w.chat.delivery(turn).save("recent.png", picture(), None)
    await w.chat.finish(turn, "done")
    async with w.db.session() as s:
        row = await s.get(ChatFile, UUID(first))
        row.created_at = datetime.now(UTC) - timedelta(days=370)
        await s.commit()
    w.chat.files.max_bytes = 0
    with patch.object(w.chat.files, "_backfill", side_effect=RuntimeError("private details")):
        await w.chat.sweep()
    assert not (w.root / first).exists() and not (w.root / second).exists()
    warnings = [r.message for r in caplog.records if r.name == chat_files.__name__]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0] and "private details" not in warnings[0]


@pytest.mark.asyncio
async def test_preview_backfill_takes_newest_fifty_and_does_not_repeat_failures(world):
    w = world
    turn = await w.chat._begin("companion", "Clips")
    await w.chat.finish(turn, "done")
    store = w.chat.files
    now = datetime.now(UTC)
    async with w.db.session() as s:
        for i in range(52):
            row = store.prepare(turn.id, str(i), b"broken", None)
            row.media_type = "video/mp4"
            row.created_at = now - timedelta(minutes=i)
            s.add(row)
        await s.commit()
    with patch.object(store, "preview", return_value=None) as preview:
        await w.chat.sweep()
        assert [c.args[0].name for c in preview.call_args_list] == [str(i) for i in range(50)]
        preview.reset_mock()
        await w.chat.sweep()
        preview.assert_not_called()
        with patch.object(chat_files, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(days=1)
            await w.chat.sweep()
        assert [c.args[0].name for c in preview.call_args_list] == ["50", "51"]
