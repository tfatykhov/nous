"""A member is given a file the owner attached to its goal, through task_assign's inputs: text as any input, a PDF as
its text, a PNG or JPEG as an image in its first message. Only this goal's files; no image bytes in any row."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import sys
import types
import uuid

import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import text
from test_goal_teams_assign import OUT, Client, assign, refused, rows, runs, tools, world

from nous import team_task as folder
from nous.goals import attachments
from nous.goals.team_work import task_loader
from nous.handlers.subtask_executor import execute_hardened
from nous.storage.models import AgentTurnLog, ConversationState, ModelCallLog, Subtask, TeamTask, ToolCallLog

pytestmark = pytest.mark.postgres_only

REPORT = use("submit_final_report", summary="Kettle A costs 12 units, Kettle B 14 units. " * 2, confidence=0.8)


def _png(kind: str = "PNG") -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, format=kind)
    return out.getvalue()


def _pdf(words: str) -> bytes:
    """A one-page PDF whose text is ``words``."""
    stream = f"BT /F1 12 Tf 72 720 Td ({words}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    return out + b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)


async def _attach(w, name: str, raw: bytes) -> dict:
    item = await attachments.add(w.db, w.env.settings, w.goal.id, name, raw)
    w.goal.attachments = [*(w.goal.attachments or []), item]
    return item


async def _first_call(w) -> dict:
    """The run's first model request."""
    [run] = await runs(w)
    folder.set_task_loader(task_loader(w.db, w.agent))
    try:
        _text, result = await execute_hardened(
            run, "subtask-1", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings
        )
    finally:
        folder.set_task_loader(None)
    assert result.ok, result
    return w.model.calls[0]


def _blocks(call: dict) -> list[dict]:
    return [b for m in call["messages"] if isinstance(m["content"], list) for b in m["content"] if isinstance(b, dict)]


async def _rows_holding(w, needle: str) -> list[str]:
    """The tables a run writes to whose rows hold ``needle`` in their text."""
    found = []
    async with w.db.session() as s:
        for model in (TeamTask, Subtask, ToolCallLog, ModelCallLog, AgentTurnLog, ConversationState):
            name = model.__table__.fullname
            query = text(f"SELECT count(*) FROM {name} t WHERE t::text LIKE :p")  # noqa: S608 (names of the models)
            if await s.scalar(query, {"p": f"%{needle}%"}):
                found.append(name)
    return found


@pytest.mark.parametrize(("kind", "media_type"), [("PNG", "image/png"), ("JPEG", "image/jpeg")])
async def test_an_image_of_this_goal_reaches_the_member_as_an_image_and_no_row_holds_its_bytes(
    runner_env,  # noqa: F811
    tmp_path,
    kind,
    media_type,
):
    w = await world(runner_env, tmp_path, [REPORT])
    png = _png(kind)
    item = await _attach(w, "kettle photo", png)
    # Given by its absolute path, it is kept as the goal lists it: the dashboard reads that string.
    text_, is_error = await assign(w, inputs=[str(tmp_path / item["path"])])
    assert not is_error, text_
    [task] = await rows(w)
    assert task.inputs == [{"path": item["path"], "digest": hashlib.sha256(png).hexdigest()}]
    copy = tmp_path / "intentions" / str(w.root.id) / "tasks/1/inputs/input-1"
    assert copy.read_bytes() == png
    call = await _first_call(w)
    images = [b for b in _blocks(call) if b["type"] == "image"]
    assert len(images) == 1 and images[0]["source"]["media_type"] == media_type
    assert folder.image_type(base64.b64decode(images[0]["source"]["data"])) == media_type
    assert folder.IMAGE_TEXT in str(call)
    assert TeamTask.__table__.fullname in await _rows_holding(w, item["path"])  # the search finds what is there
    assert Subtask.__table__.fullname in await _rows_holding(w, "Kettle A costs 12 units")
    for needle in (base64.b64encode(png).decode()[:40], images[0]["source"]["data"][:40]):
        assert await _rows_holding(w, needle) == []


async def test_a_text_file_of_this_goal_is_given_as_any_input(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path, [REPORT])
    item = await _attach(w, "notes.md", b"Kettle: 12")
    assert not (await assign(w, inputs=[item["path"]]))[1]
    call = await _first_call(w)
    assert "| Kettle: 12" in str(call) and not [b for b in _blocks(call) if b["type"] == "image"]


async def test_a_text_file_of_this_goal_too_long_for_a_member_is_refused_saying_so(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    item = await _attach(w, "notes.md", b"x" * 100_001)  # stored: a session opens it with read_file
    text = await refused(w, "too long to hand to a member whole", inputs=[item["path"]])
    assert "100,001 bytes" in text and "100,000 characters" in text and "Split it or summarise it" in text, text


@pytest.fixture
def pdf_reader(monkeypatch):
    """pypdf as installed, or a stand-in that reads the one line ``_pdf`` writes: CI installs ``.[dev,runtime]``, and
    pypdf is in the ``[agent]`` extra the image installs (as ``test_read_file_media`` does for read_file)."""
    try:
        import pypdf  # noqa: F401
    except ImportError:

        class Page:
            def __init__(self, raw: bytes) -> None:
                self.raw = raw

            def extract_text(self) -> str:
                found = re.search(rb"\((.*)\) Tj", self.raw)
                return found.group(1).decode() if found else ""

        class Reader:
            def __init__(self, stream) -> None:
                self.pages = [Page(stream.read())]

        monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=Reader))


async def test_a_pdf_of_this_goal_is_given_as_its_text(runner_env, tmp_path, pdf_reader):  # noqa: F811
    w = await world(runner_env, tmp_path, [REPORT])
    item = await _attach(w, "prices.pdf", _pdf("Kettle costs 12 units"))
    text_, is_error = await assign(w, inputs=[item["path"]])
    assert not is_error, text_
    [task] = await rows(w)
    copy = (tmp_path / "intentions" / str(w.root.id) / "tasks/1/inputs/input-1").read_bytes()
    assert b"Kettle costs 12 units" in copy and not copy.startswith(b"%PDF")
    assert task.inputs[0]["digest"] == hashlib.sha256(copy).hexdigest()
    assert "| Kettle costs 12 units" in str(await _first_call(w))


async def test_a_pdf_with_no_text_is_refused(runner_env, tmp_path, pdf_reader):  # noqa: F811
    w = await world(runner_env, tmp_path)
    item = await _attach(w, "scan.pdf", _pdf(""))
    await refused(w, "no text could be read from the PDF", inputs=[item["path"]])


async def test_without_the_pdf_reader_a_pdf_is_refused_saying_so(runner_env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setitem(sys.modules, "pypdf", None)  # import pypdf raises ImportError
    w = await world(runner_env, tmp_path)
    item = await _attach(w, "prices.pdf", _pdf("Kettle costs 12 units"))
    await refused(w, "the PDF reader (pypdf) is not installed", inputs=[item["path"]])


async def test_a_file_of_another_goals_folder_or_one_this_goal_does_not_list_is_refused(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    other = tmp_path / "goals" / str(uuid.uuid4()) / "attachments" / "a.txt"
    other.parent.mkdir(parents=True)
    other.write_text("Kettle: 12")
    await refused(w, "not a file attached to this goal", inputs=[other.relative_to(tmp_path).as_posix()])
    item = await _attach(w, "notes.md", b"Kettle: 12")
    unlisted = (tmp_path / item["path"]).with_name("0000000000000000.md")
    unlisted.write_text("Kettle: 13")
    await refused(w, "not a file attached to this goal", inputs=[unlisted.relative_to(tmp_path).as_posix()])


async def test_an_image_that_is_not_a_goals_file_is_still_refused(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    (tmp_path / "photo.png").write_bytes(_png())
    await refused(w, "it is a binary file", inputs=["photo.png"])


async def test_an_image_that_cannot_be_shown_is_refused_when_it_is_given(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    item = await _attach(w, "broken.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
    await refused(w, "the image cannot be shown", inputs=[item["path"]])


async def test_a_task_that_goes_online_may_be_given_a_file_of_this_goal(runner_env, tmp_path):  # noqa: F811
    w = await world(runner_env, tmp_path)
    item = await _attach(w, "kettle.png", _png())
    text_, is_error = await assign(w, OUT, on=tools(w, client=Client()), inputs=[item["path"]])
    assert not is_error, text_
    # in no task's folder, so #1043's rule for a task's files (ran, online, nothing private) does not ask about it
    [task] = await rows(w)
    assert (task.side, [i["path"] for i in task.inputs]) == ("out", [item["path"]])
