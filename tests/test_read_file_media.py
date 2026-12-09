"""read_file on a workspace image or PDF: an image reaches the model as F112 sends one (decoded and encoded again by
images.prepare_image), a PDF as its text; a text file reads as before.

Fixture images and PDFs are made here (Pillow, hand-written PDF bytes): no binary file is committed. The last test
drives the real tool loop over the real dispatcher and recorder and reads its ``tool_call_log`` row in Postgres.
"""

from __future__ import annotations

import base64
import copy
import io
import subprocess
import sys
import types
import uuid
from pathlib import Path
from typing import Any

import pytest

from nous.api import builtin_tools
from nous.api.builtin_tools import _READ_FILE_PDF_MAX_PAGES, read_file_tool
from nous.api.call_outcome import CallOutcome
from nous.api.tools import ToolDispatcher
from nous.mcp_client.images import IMAGE_TYPES, LONG_EDGE, PIXELS_MAX, SOURCE_MAX_BYTES

Image = pytest.importorskip("PIL.Image")
from PIL import PngImagePlugin  # noqa: E402

MARK = b"NOUS-WORKSPACE-MARK-41f2"  # metadata a file carried beside its pixels: it must never reach the model


def _png(size: tuple[int, int] = (40, 30), *, mark: bool = True) -> bytes:
    info = PngImagePlugin.PngInfo()
    if mark:
        info.add_text("Comment", MARK.decode())
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, format="PNG", pnginfo=info)
    return out.getvalue()


def _jpeg(size: tuple[int, int] = (40, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (30, 200, 30)).save(out, format="JPEG", comment=MARK)
    return out.getvalue()


def _pdf(*pages: str) -> bytes:
    """A PDF whose pages show ``pages`` in Helvetica (an empty string: a page with no text, as a scan has)."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, words in enumerate(pages):
        stream = f"BT /F1 10 Tf 20 700 Td ({words}) Tj ET".encode() if words else b""
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {5 + 2 * i} 0 R >>".encode()
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


SENTENCE = "The quarterly report shows revenue of 4200 units across the northern region this year"


async def _read(tmp_path: Path, name: str, data: bytes, **kwargs: Any) -> dict[str, Any]:
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return await read_file_tool(name, _workspace_dir=str(tmp_path), **kwargs)


def _image_bytes(result: dict[str, Any]) -> tuple[str, bytes]:
    assert not result.get("is_error"), result
    text, block = result["content"]
    assert block["type"] == "image" and block["source"]["type"] == "base64"
    return text["text"], base64.b64decode(block["source"]["data"])


# --- images ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "data", "media_type", "line"),
    [
        ("shot.png", _png(), "image/png", "[image: PNG 40x30]"),
        ("photo.jpg", _jpeg(), "image/jpeg", "[image: JPEG 40x30]"),
        ("no-extension", _png(), "image/png", "[image: PNG 40x30]"),  # by content, not name
    ],
    ids=["png", "jpeg", "png-without-extension"],
)
async def test_a_workspace_image_is_an_image_block_encoded_again(tmp_path, name, data, media_type, line):
    result = await _read(tmp_path, name, data)
    text, raw = _image_bytes(result)
    assert text == line
    assert result["content"][1]["source"]["media_type"] == media_type
    assert MARK in data and MARK not in raw  # the file's metadata stayed behind: the bytes were made here
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.size == (40, 30)


async def test_a_large_image_is_scaled_to_the_long_edge(tmp_path):
    result = await _read(tmp_path, "big.png", _png((LONG_EDGE * 2, 100), mark=False))
    _text, raw = _image_bytes(result)
    with Image.open(io.BytesIO(raw)) as decoded:
        assert max(decoded.size) == LONG_EDGE


async def test_a_file_named_png_that_is_text_reads_as_text_with_a_note(tmp_path):
    result = await _read(tmp_path, "fake.png", b"hello\nworld\n")
    assert not result.get("is_error") and len(result["content"]) == 1
    note = "[read_file: named .png but its content is not one; read as text.]"
    assert result["content"][0]["text"] == f"hello\nworld\n{note}"


async def test_a_damaged_png_is_refused_with_why(tmp_path):
    data = _png()
    result = await _read(tmp_path, "broken.png", data[:40] + b"\x00" * 50)
    assert result["is_error"] and len(result["content"]) == 1
    assert result["content"][0]["text"] == "The image was not shown: it could not be read as an image."


async def test_an_image_over_the_source_limit_is_refused_before_it_is_read(tmp_path):
    data = _png() + b"\x00" * (SOURCE_MAX_BYTES + 1)
    result = await _read(tmp_path, "huge.png", data)
    assert result["is_error"] and "Image too large" in result["content"][0]["text"]


async def test_a_decompression_bomb_is_refused_by_its_header(tmp_path):
    # A small file whose pixels would unpack to far more than PIXELS_MAX: one colour compresses to almost nothing.
    side = 6000
    assert side * side > PIXELS_MAX
    out = io.BytesIO()
    Image.new("L", (side, side), 0).save(out, format="PNG", optimize=True)
    assert len(out.getvalue()) < SOURCE_MAX_BYTES
    result = await _read(tmp_path, "bomb.png", out.getvalue())
    assert result["is_error"]
    assert result["content"][0]["text"] == "The image was not shown: it has too many pixels."


@pytest.mark.parametrize(
    ("data", "kind"),
    [(b"GIF89a" + b"\x00" * 20, "GIF"), (b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 20, "WebP")],
    ids=["gif", "webp"],
)
async def test_gif_and_webp_are_refused_with_a_note(tmp_path, data, kind):
    result = await _read(tmp_path, "pic.img", data)
    assert result["is_error"] and len(result["content"]) == 1
    assert f"is a {kind} image: read_file shows PNG and JPEG images only" in result["content"][0]["text"]


async def test_a_browser_task_screenshot_is_not_shown(tmp_path):
    result = await _read(tmp_path, "browser-task/run-1/final.png", _png())
    assert result["is_error"] and len(result["content"]) == 1
    assert "browser_task screenshots" in result["content"][0]["text"]


@pytest.mark.parametrize("path", ["../outside.png", "OUTSIDE_ABS"])
async def test_an_image_outside_the_workspace_is_still_refused(tmp_path, path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "outside.png").write_bytes(_png())
    if path == "OUTSIDE_ABS":
        path = str(tmp_path / "outside.png")
    result = await read_file_tool(path, _workspace_dir=str(workspace))
    assert result["is_error"] and len(result["content"]) == 1
    assert "outside workspace" in result["content"][0]["text"]


# --- text, unchanged ---------------------------------------------------------------------------------------------


async def test_a_text_file_reads_as_it_did(tmp_path):
    # Not UTF-8 throughout, CRLF and a bare CR: what read_text(errors="replace") makes of it, unchanged.
    data = b"line one\r\nbad byte \xff here\rthird\n%PDF is not at the start\n"
    result = await _read(tmp_path, "notes.txt", data)
    assert result == {
        "content": [{"type": "text", "text": (tmp_path / "notes.txt").read_text(encoding="utf-8", errors="replace")}]
    }


# --- PDFs ----------------------------------------------------------------------------------------------------------


async def test_a_pdf_gives_its_text(tmp_path):
    pytest.importorskip("pypdf")
    result = await _read(tmp_path, "report.pdf", _pdf(SENTENCE, "Second page " + SENTENCE))
    assert not result.get("is_error") and len(result["content"]) == 1
    text = result["content"][0]["text"]
    assert text.startswith("[read_file: PDF of 2 pages; the text of every page follows.]\n")
    assert SENTENCE in text and "Second page" in text


async def test_a_pdf_with_no_text_says_it_is_probably_scanned(tmp_path):
    pytest.importorskip("pypdf")
    result = await _read(tmp_path, "scan.pdf", _pdf("", ""))
    assert not result.get("is_error")
    assert result["content"][0]["text"].startswith(
        "[read_file: PDF of 2 pages with 0 characters of text: it is probably scanned"
    )


async def test_a_damaged_pdf_is_refused(tmp_path):
    pytest.importorskip("pypdf")
    result = await _read(tmp_path, "broken.pdf", b"%PDF-1.4\nnot a pdf at all")
    assert result["is_error"]
    assert result["content"][0]["text"].startswith("This file starts like a PDF but could not be read as one")


async def test_only_the_first_pages_of_a_long_pdf_are_read(tmp_path, monkeypatch):
    """With pypdf replaced, so the page cap is checked where pypdf is not installed (CI)."""
    read: list[int] = []
    _fake_pypdf(monkeypatch, [f"page {i} {SENTENCE}" for i in range(_READ_FILE_PDF_MAX_PAGES + 30)], read)
    result = await _read(tmp_path, "long.pdf", b"%PDF-1.7\n")
    text = result["content"][0]["text"]
    assert text.startswith(
        f"[read_file: PDF of {_READ_FILE_PDF_MAX_PAGES + 30} pages; the text of pages 1–{_READ_FILE_PDF_MAX_PAGES} "
        "follows.]"
    )
    assert len(read) == _READ_FILE_PDF_MAX_PAGES
    assert f"page {_READ_FILE_PDF_MAX_PAGES - 1} " in text and f"page {_READ_FILE_PDF_MAX_PAGES} " not in text


def _fake_pypdf(monkeypatch, texts: list[str], read: list[int] | None = None) -> None:
    """pypdf replaced by a reader whose pages give ``texts`` (and note in ``read`` which were extracted)."""

    class Page:
        def __init__(self, number: int) -> None:
            self.number = number

        def extract_text(self) -> str:
            if read is not None:
                read.append(self.number)
            return texts[self.number]

    class Reader:
        def __init__(self, _path: Any) -> None:
            self.pages = [Page(i) for i in range(len(texts))]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=Reader))


async def test_pages_stop_being_read_past_the_char_budget(tmp_path, monkeypatch):
    read: list[int] = []
    page = "x" * 150_000
    _fake_pypdf(monkeypatch, [page] * 5, read)
    result = await _read(tmp_path, "big.pdf", b"%PDF-1.7\n")
    assert read == [0, 1, 2]  # 450,000 characters after the third: past 400,000, so the fourth is never extracted
    assert result["content"][0]["text"].startswith("[read_file: PDF of 5 pages; the text of pages 1–3 follows.]")


async def test_a_pdf_over_its_size_limit_is_refused_unread(tmp_path, monkeypatch):
    read: list[int] = []
    _fake_pypdf(monkeypatch, [SENTENCE], read)
    data = b"%PDF-1.7\n" + b"0" * builtin_tools._READ_FILE_PDF_MAX_BYTES
    result = await _read(tmp_path, "huge.pdf", data)
    assert result["is_error"] and result["content"][0]["text"].startswith("PDF too large")
    assert read == []


async def test_a_pdfs_text_is_paged_with_offset_and_limit(tmp_path, monkeypatch):
    _fake_pypdf(monkeypatch, ["\n".join(f"line {i} {SENTENCE}" for i in range(10))])
    result = await _read(tmp_path, "doc.pdf", b"%PDF-1.7\n", offset=3, limit=2)
    text = result["content"][0]["text"]
    # Line 0 is the PDF's head line, so offset 3 is the text's third line.
    assert text.startswith(f"line 2 {SENTENCE}\nline 3 {SENTENCE}\n[read_file: showing lines 4–5 of 11.")


def test_the_mirrored_image_limits_are_images_own():
    assert builtin_tools._READ_FILE_IMAGE_TYPES == tuple(IMAGE_TYPES)
    assert builtin_tools._READ_FILE_IMAGE_MAX_BYTES == SOURCE_MAX_BYTES


def test_reading_an_image_loads_neither_the_mcp_clients_manager_nor_the_sdk(tmp_path):
    """NOUS_MCP_CLIENT_ENABLED off means nothing of the client is imported at boot (F112); read_file's first image
    loads ``nous.mcp_client.images`` alone, never the manager, the SDK or the transport's logging filters."""
    (tmp_path / "shot.png").write_bytes(_png())
    code = (
        "import asyncio, sys\n"
        "from nous.api.builtin_tools import read_file_tool\n"
        "assert not [m for m in sys.modules if m.startswith('nous.mcp_client')]\n"
        f"r = asyncio.run(read_file_tool('shot.png', _workspace_dir={str(tmp_path)!r}))\n"
        "assert r['content'][1]['type'] == 'image', r\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] == 'mcp' or m.startswith('nous.mcp_client')))\n"
    )
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.strip().splitlines()[-1] == "['nous.mcp_client', 'nous.mcp_client.images']"


async def test_without_pypdf_a_pdf_says_so(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)  # import fails
    result = await _read(tmp_path, "report.pdf", b"%PDF-1.7\n")
    assert result["is_error"]
    assert result["content"][0]["text"] == "This file is a PDF, and no PDF library is installed here to read its text."


# --- the dispatcher and the tool loop ----------------------------------------------------------------------------


def _builtin_dispatcher(workspace: Path) -> ToolDispatcher:
    from test_runner_authorization import _settings

    from nous.api.builtin_tools import register_builtin_tools

    d = ToolDispatcher()
    register_builtin_tools(d, _settings(workspace_dir=str(workspace)))
    return d


async def test_dispatch_hands_read_files_image_to_the_outcome_and_returns_only_its_line(tmp_path):
    (tmp_path / "shot.png").write_bytes(_png())
    outcome = CallOutcome()
    text, is_error = await _builtin_dispatcher(tmp_path).dispatch("read_file", {"path": "shot.png"}, outcome=outcome)
    assert (text, is_error) == ("[image: PNG 40x30]", False)
    assert outcome.images is not None and len(outcome.images) == 1 and outcome.images[0]["type"] == "image"


@pytest.mark.postgres_only
async def test_the_tool_loop_sends_the_image_and_the_log_row_keeps_only_its_line(tmp_path, db):
    from sqlalchemy import text as sql
    from test_runner_authorization import _run_loop
    from test_runner_authorization import _settings as _runner_settings
    from test_runner_background import _MockBrain, _MockCognitive, _MockHeart

    from nous.api.models import ApiResponse
    from nous.api.runner import AgentRunner
    from nous.observability.recording import BoundedWriter
    from nous.observability.tool_calls import ToolCallRecorder

    (tmp_path / "shot.png").write_bytes(_png())
    agent = f"test-readfile-media-{uuid.uuid4().hex[:12]}"
    runner = AgentRunner(_MockCognitive(), _MockBrain(), _MockHeart(), _runner_settings())
    runner.set_dispatcher(_builtin_dispatcher(tmp_path))
    writer = BoundedWriter("test")
    runner.set_tool_call_recorder(ToolCallRecorder(writer, db, agent, _runner_settings()))
    requests: list[list[dict[str, Any]]] = []
    use = {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "shot.png"}}

    async def call_api(system_prompt, messages, tools=None, **_kwargs):
        requests.append(copy.deepcopy(messages))
        if len(requests) == 1:
            return ApiResponse(content=[use], stop_reason="tool_use")
        return ApiResponse(content=[{"type": "text", "text": "done"}], stop_reason="end_turn")

    runner._call_api = call_api
    try:
        _text, tool_results, _usage, _thinking = await _run_loop(runner)
        await writer.drain(5.0)
        result = next(b for b in requests[1][-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_result")
        assert result["is_error"] is False
        line, block = result["content"]
        assert line == {"type": "text", "text": "[image: PNG 40x30]"} and block["type"] == "image"
        data = block["source"]["data"]
        assert MARK not in base64.b64decode(data)
        assert tool_results[0].result == "[image: PNG 40x30]"
        async with db.engine.connect() as conn:
            rows = (
                (await conn.execute(sql("SELECT * FROM nous_system.tool_call_log WHERE agent_id = :a"), {"a": agent}))
                .mappings()
                .all()
            )
        assert len(rows) == 1 and rows[0]["tool_name"] == "read_file"
        assert rows[0]["result_preview"] == "[image: PNG 40x30]"
        assert all(data[:40] not in str(value) for value in rows[0].values())
    finally:
        async with db.engine.begin() as conn:
            await conn.execute(sql("DELETE FROM nous_system.tool_call_log WHERE agent_id = :a"), {"a": agent})
