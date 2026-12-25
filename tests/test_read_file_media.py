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


@pytest.mark.parametrize(
    ("name", "data"), [("final.png", None), ("view-001.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 20)]
)
async def test_a_browser_task_screenshot_is_not_shown(tmp_path, name, data):
    result = await _read(tmp_path, f"browser-task/run-1/{name}", data or _png())
    assert result["is_error"] and len(result["content"]) == 1
    assert "browser agent's screenshots" in result["content"][0]["text"]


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


# ---------------------------------------------------------------------------------------------------------------------
# A question about the file: another model reads it and only its answer comes back
# ---------------------------------------------------------------------------------------------------------------------

_LISTED = ("claude-haiku-5-5", "claude-sonnet-5-5", "gpt-listed")


_READER_USAGE = {
    "input_tokens": 120,
    "cache_creation_input_tokens": 30,
    "cache_read_input_tokens": 5,
    "output_tokens": 9,
}


class _Reader:
    """A model client that records what it was sent and answers ``answer``."""

    supports_call_context = True

    def __init__(self, answer: str = "A red square.", stop: str = "end_turn") -> None:
        self.answer, self.stop = answer, stop
        self.sent: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def call(self, payload: dict[str, Any], **kwargs: Any) -> Any:
        self.sent.append((copy.deepcopy(payload), kwargs))
        return types.SimpleNamespace(
            content=[{"type": "text", "text": self.answer}], stop_reason=self.stop, usage=dict(_READER_USAGE)
        )


def _owner(model: str = "claude-haiku-5-5") -> Any:
    return types.SimpleNamespace(file_analysis_model=model, worker_models=_LISTED, model="m", background_model="b")


async def _ask(tmp_path: Path, name: str, data: bytes, reader: Any = None, **kwargs: Any) -> dict[str, Any]:
    reader = _Reader() if reader is None else reader
    return await _read(tmp_path, name, data, _settings=kwargs.pop("_settings", _owner()), _client=reader, **kwargs)


def _sent_blocks(reader: _Reader) -> list[dict[str, Any]]:
    [(payload, _kwargs)] = reader.sent
    [message] = payload["messages"]
    return message["content"]


async def test_a_question_about_an_image_goes_to_the_owners_model_and_only_the_answer_comes_back(tmp_path):
    reader = _Reader()
    result = await _ask(tmp_path, "shot.png", _png(), reader, question="What colour is it?")
    [(payload, kwargs)] = reader.sent
    assert payload["model"] == "claude-haiku-5-5"
    assert kwargs["call_context"].purpose == "file_analysis"
    image, asked = _sent_blocks(reader)
    assert MARK not in _image_bytes({"content": [{"type": "text", "text": ""}, image]})[1]  # sanitized, as shown
    assert asked == {"type": "text", "text": "The file: shot.png\n\nThe question: What colour is it?"}
    assert result == {
        "content": [
            {"type": "text", "text": "[read_file: claude-haiku-5-5 read shot.png and answered:]\nA red square."}
        ]
    }


async def test_the_model_the_call_names_reads_the_file(tmp_path):
    reader = _Reader()
    await _ask(tmp_path, "shot.jpg", _jpeg(), reader, question="What is it?", model="claude-sonnet-5-5")
    assert reader.sent[0][0]["model"] == "claude-sonnet-5-5"


async def test_a_model_alone_asks_for_a_description(tmp_path):
    reader = _Reader()
    await _ask(tmp_path, "shot.png", _png(), reader, model="claude-sonnet-5-5")
    assert _sent_blocks(reader)[-1]["text"].endswith(builtin_tools._ANALYSIS_ASKED)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-never-listed"])
async def test_a_model_off_the_owners_list_is_refused_and_nothing_is_sent(tmp_path, model):
    reader = _Reader()
    result = await _ask(tmp_path, "shot.png", _png(), reader, question="What?", model=model)
    assert result["is_error"] and reader.sent == []
    assert "not on the owner's model list" in result["content"][0]["text"]
    assert all(listed in result["content"][0]["text"] for listed in _LISTED)


async def test_a_listed_model_that_is_not_claude_is_refused(tmp_path):
    reader = _Reader()
    result = await _ask(tmp_path, "shot.png", _png(), reader, question="What?", model="gpt-listed")
    assert result["is_error"] and reader.sent == []
    assert "only Claude models" in result["content"][0]["text"]


async def test_a_question_with_no_model_client_is_refused(tmp_path):
    result = await _read(tmp_path, "notes.txt", b"hello", question="What?")
    assert result["is_error"] and "No model is set up here" in result["content"][0]["text"]


async def test_the_owners_refusals_still_hold_for_a_question(tmp_path):
    reader = _Reader()
    gif = await _ask(tmp_path, "a.gif", b"GIF89a" + b"\0" * 20, reader, question="What?")
    shot = await _ask(tmp_path, "browser-task/s.png", _png(), reader, question="What?")
    assert gif["is_error"] and shot["is_error"] and reader.sent == []


async def test_a_question_about_a_text_file_sends_the_whole_text_not_a_page(tmp_path, monkeypatch):
    monkeypatch.setattr(builtin_tools, "_ANALYSIS_MAX_CHARS", 30)
    reader = _Reader()
    await _ask(tmp_path, "notes.txt", ("line\n" * 10).encode(), reader, question="How many?", offset=5, limit=1)
    text = _sent_blocks(reader)[0]["text"]
    assert text == "line\n" * 6 + "\n[read_file: the file goes on; only its first 30 characters are here.]"


async def test_a_question_about_a_pdf_sends_its_text(tmp_path, monkeypatch):
    _fake_pypdf(monkeypatch, ["Invoice total: 120 EUR " * 10])
    reader = _Reader()
    await _ask(tmp_path, "bill.pdf", b"%PDF-1.4 fake", reader, question="The total?")
    sent = _sent_blocks(reader)[0]
    assert sent["type"] == "text" and "Invoice total: 120 EUR" in sent["text"]


async def test_the_answer_says_which_pages_of_a_long_pdf_the_model_read(tmp_path, monkeypatch):
    _fake_pypdf(monkeypatch, ["Invoice line " * 20] * (_READ_FILE_PDF_MAX_PAGES + 30))
    result = await _ask(tmp_path, "bill.pdf", b"%PDF-1.4 fake", question="The total?")
    text = result["content"][0]["text"]
    assert text.endswith(f"A red square.\n[read_file: the model read pages 1–{_READ_FILE_PDF_MAX_PAGES} of 80.]")


async def test_the_answer_says_how_much_of_a_long_text_the_model_read(tmp_path, monkeypatch):
    monkeypatch.setattr(builtin_tools, "_ANALYSIS_MAX_CHARS", 30)
    result = await _ask(tmp_path, "notes.txt", b"x" * 50, question="What?")
    assert result["content"][0]["text"].endswith("\n[read_file: the model read the first 30 of 50 characters.]")
    whole = await _ask(tmp_path, "short.txt", b"x" * 30, question="What?")
    assert whole["content"][0]["text"].endswith("answered:]\nA red square.")


async def test_at_most_two_pdfs_are_read_at_a_time(tmp_path, monkeypatch):
    import threading
    import time

    lock, now, most = threading.Lock(), [0], [0]

    class Reader:
        def __init__(self, _path: Any) -> None:
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.2)
            with lock:
                now[0] -= 1
            self.pages = [types.SimpleNamespace(extract_text=lambda: "text " * 40)]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=Reader))
    names = [f"p{i}.pdf" for i in range(4)]
    for name in names:
        (tmp_path / name).write_bytes(b"%PDF-1.4 fake")
    import asyncio

    results = await asyncio.gather(*(read_file_tool(n, _workspace_dir=str(tmp_path)) for n in names))
    assert not any(r.get("is_error") for r in results) and most[0] == 2


def test_the_text_of_a_file_analysis_is_never_kept_with_the_model_calls():
    from nous.observability.model_calls import PURPOSES, CallContext, ModelCallRecorder, ModelCallScope

    recorder = ModelCallRecorder(types.SimpleNamespace(), None, "a", types.SimpleNamespace())
    recorder._text = object()  # the text store is on
    payload = {"model": "m", "messages": []}
    scope = ModelCallScope(recorder, payload, CallContext(purpose="file_analysis"), "call")
    assert "file_analysis" in PURPOSES and scope._text_payload is None


async def test_dispatch_hands_the_analysis_calls_usage_to_the_outcome(tmp_path):
    dispatcher = ToolDispatcher()
    settings = _owner()
    settings.workspace_dir = str(tmp_path)
    builtin_tools.register_builtin_tools(dispatcher, settings, _Reader())
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    outcome = CallOutcome()
    await dispatcher.dispatch("read_file", {"path": "notes.txt", "question": "What?"}, outcome=outcome)
    assert outcome.usage == _READER_USAGE and outcome.images is None
    direct = CallOutcome()
    await dispatcher.dispatch("read_file", {"path": "notes.txt"}, outcome=direct)
    assert direct.usage is None


async def test_the_tool_loop_counts_the_analysis_calls_tokens_in_the_runs(tmp_path):
    """What a team task's token cap and the session's spend read: the run's own calls plus read_file's."""
    from test_runner_authorization import _run_loop
    from test_runner_authorization import _settings as _runner_settings
    from test_runner_background import _MockBrain, _MockCognitive, _MockHeart

    from nous.api.models import ApiResponse
    from nous.api.runner import AgentRunner

    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    dispatcher = ToolDispatcher()
    builtin_tools.register_builtin_tools(dispatcher, _runner_settings(workspace_dir=str(tmp_path)), _Reader())
    runner = AgentRunner(_MockCognitive(), _MockBrain(), _MockHeart(), _runner_settings())
    runner.set_dispatcher(dispatcher)
    use = {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "notes.txt", "question": "What?"}}
    calls: list[int] = []

    async def call_api(system_prompt, messages, tools=None, **_kwargs):
        calls.append(1)
        usage = {"input_tokens": 1000, "output_tokens": 10}
        if len(calls) == 1:
            return ApiResponse(content=[use], stop_reason="tool_use", usage=usage)
        return ApiResponse(content=[{"type": "text", "text": "done"}], stop_reason="end_turn", usage=usage)

    runner._call_api = call_api
    _text, tool_results, usage, _thinking = await _run_loop(runner)
    assert tool_results[0].result.endswith("answered:]\nA red square.")
    assert (usage["input_tokens"], usage["output_tokens"]) == (1000 + 1000 + 120 + 30, 10 + 10 + 9)


async def test_a_question_about_a_scanned_pdf_sends_the_pages_and_the_answer_holds_no_data(tmp_path, monkeypatch):
    _fake_pypdf(monkeypatch, ["", ""])
    data = b"%PDF-1.4 scanned " + MARK
    reader = _Reader()
    result = await _ask(tmp_path, "scan.pdf", data, reader, question="What does it say?")
    document = _sent_blocks(reader)[0]
    assert document == {
        "type": "document",
        "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(data).decode()},
    }
    assert result["content"] == [
        {"type": "text", "text": "[read_file: claude-haiku-5-5 read scan.pdf and answered:]\nA red square."}
    ]


async def test_a_scanned_pdf_over_the_page_cap_is_not_sent(tmp_path, monkeypatch):
    _fake_pypdf(monkeypatch, [""] * (_READ_FILE_PDF_MAX_PAGES + 1))
    reader = _Reader()
    result = await _ask(tmp_path, "scan.pdf", b"%PDF-1.4 scanned", reader, question="What does it say?")
    assert result["is_error"] and reader.sent == []
    assert f"scanned PDF of {_READ_FILE_PDF_MAX_PAGES + 1} pages" in result["content"][0]["text"]
    _fake_pypdf(monkeypatch, [""] * _READ_FILE_PDF_MAX_PAGES)
    assert not (await _ask(tmp_path, "scan.pdf", b"%PDF-1.4 scanned", reader, question="What?")).get("is_error")
    assert len(reader.sent) == 1


async def test_an_answer_cut_at_its_length_says_so(tmp_path):
    result = await _ask(tmp_path, "shot.png", _png(), _Reader(stop="max_tokens"), question="What?")
    assert "answered, cut at its length limit:]" in result["content"][0]["text"]


async def test_registration_hands_the_settings_and_the_client_to_read_file(tmp_path):
    reader = _Reader()
    dispatcher = ToolDispatcher()
    settings = _owner("claude-sonnet-5-5")
    settings.workspace_dir = str(tmp_path)
    builtin_tools.register_builtin_tools(dispatcher, settings, reader)
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    args = {"path": "notes.txt", "question": "What?", "_session_id": "forged"}
    _text, is_error = await dispatcher.dispatch("read_file", args, session_id="s-7")
    [(payload, kwargs)] = reader.sent
    assert not is_error and payload["model"] == "claude-sonnet-5-5"
    assert kwargs["call_context"].session_id == "s-7"  # the turn's session, never one the model sent


@pytest.mark.postgres_only
async def test_the_analysis_call_is_logged_with_its_tokens_and_no_file_data(db, tmp_path, monkeypatch):
    """The real client (its HTTP stubbed) and the real recorder: one model_call_log row, purpose file_analysis, with
    the model and the tokens; neither it nor its attempt holds the image's data."""
    from test_client_model_call_recording import _USAGE, _Api, _attempts, _client, _delete, _ok_call, _recorder, _rows

    agent = f"test-readfile-{uuid.uuid4().hex[:12]}"
    writer, recorder = _recorder(db, agent)
    api = _Api(call=[_ok_call()])
    client = await _client("httpx", api, monkeypatch, recorder)
    try:
        result = await _read(
            tmp_path,
            "shot.png",
            _png(),
            question="What?",
            model="claude-sonnet-5-5",
            _settings=_owner(),
            _client=client,
        )
        assert result["content"][0]["text"].endswith("answered:]\nHello")
        [body] = api.bodies
        [image] = [b for b in body["messages"][0]["content"] if b["type"] == "image"]
        data = image["source"]["data"]
        await writer.drain(5.0)
        [row] = await _rows(db, agent)
        assert (row["purpose"], row["model"], row["status"]) == ("file_analysis", "claude-sonnet-5-5", "ok")
        assert (row["input_uncached"], row["cache_read"], row["cache_write"], row["output_tokens"]) == (
            _USAGE["input_tokens"],
            _USAGE["cache_read_input_tokens"],
            _USAGE["cache_creation_input_tokens"],
            _USAGE["output_tokens"],
        )
        for logged in [row, *await _attempts(db, row["id"])]:
            assert all(data[:40] not in str(value) for value in logged.values())
        assert data[:40] not in str(result)
    finally:
        await client.close()
        await _delete(db, agent)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="links and folder handles")
@pytest.mark.parametrize("swapped", ["file", "folder"])
async def test_a_path_that_becomes_a_link_after_the_check_is_not_read(tmp_path, monkeypatch, swapped):
    workspace, folder = tmp_path / "ws", tmp_path / "ws" / "notes"
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("mine")
    (tmp_path / "a.txt").write_text("elsewhere")
    read = builtin_tools._read_media

    def swap_first(*args: Any) -> Any:
        if swapped == "file":
            (folder / "a.txt").unlink()
            (folder / "a.txt").symlink_to(tmp_path / "a.txt")
        else:
            folder.rename(workspace / "away")
            folder.symlink_to(tmp_path)
        return read(*args)

    monkeypatch.setattr(builtin_tools, "_read_media", swap_first)
    result = await read_file_tool("notes/a.txt", _workspace_dir=str(workspace))
    assert result["is_error"] and result["content"][0]["text"].startswith("File not read")
