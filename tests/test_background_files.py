"""Files that background work sends to Telegram, through the real dispatcher, routes and database. No live calls."""

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select, text
from test_chat_files import picture, read
from test_entry_gate_routes import _send
from test_owner_chat_whole import HEADERS, OWNER_CHAT, World

from nous.api import chat_files, chat_history
from nous.api.background_files import BackgroundFiles
from nous.api.call_outcome import CallOutcome, TelegramDelivery
from nous.api.execution_context import ExecutionContext
from nous.api.telegram_tools import register_telegram_tools
from nous.api.tools import ToolDispatcher
from nous.goals.store import GoalStore
from nous.heart.chat_transcript import ChatTranscript
from nous.heart.owner_updates import OwnerUpdates
from nous.storage.models import ChatFile, ChatMessage, ExecutionDAG, GoalSession, Intention, OwnerUpdate, Subtask

pytestmark = pytest.mark.postgres_only
SHARED = json.loads((Path(__file__).parent / "fixtures/chat/updates.json").read_text(encoding="utf-8"))["files"]


@pytest.fixture
async def world(db, tmp_path):
    w = World(db)
    cfg = w.settings
    cfg.telegram_bot_token = "test"
    cfg.workspace_dir = str(tmp_path)
    cfg.intentions_enabled = cfg.continuation_enabled = True
    cfg.heartbeat_quiet_start = cfg.heartbeat_quiet_end
    w.agent = cfg.agent_id
    w.chat = w.app.state.owner_chat
    w.root, w.dir = tmp_path / "kept", tmp_path
    w.chat.files = chat_files.ChatFiles(db, w.agent, w.root)
    w.http = AsyncMock()
    w.http.post.return_value = httpx.Response(200, json={"ok": True, "result": {"message_id": 87}})
    w.tools = ToolDispatcher()
    register_telegram_tools(w.tools, cfg, w.http)
    w.background = BackgroundFiles(w.chat)
    w.tools.background_files = w.background.keep
    await w.say("Start work")
    await w.settled()
    w.session = w.sessions()[0]
    yield w
    await w.background.close()
    await w.chat.close()


async def add(w, *rows):
    async with w.db.session() as s:
        for row in rows:
            s.add(row)
            await s.flush()
        await s.commit()


def intention(
    w, *, session=None, root=None, parent=None, kind="subtask", source=None, wake="remember", agent=None, channel=None
):
    key = uuid.uuid4()
    return Intention(
        id=key,
        agent_id=agent or w.agent,
        root_id=root or key,
        parent_id=parent,
        source_kind=kind,
        source_id=str(source or uuid.uuid4()),
        intent="Garden",
        origin_kind="interactive",
        origin_session_id=session,
        origin_channel=channel,
        wake_policy=wake,
    )


async def task(w, *, session=None, notify=True, wake="remember", **given):
    """A task's context, as its row and its lineage stamp give it."""
    row = Subtask(id=uuid.uuid4(), agent_id=w.agent, task="Weigh", notify=notify)
    work = intention(w, session=session or w.session, source=row.id, wake=wake, **given)
    await add(w, row, work)
    return ExecutionContext(
        kind="subtask", session_id="subtask-1", subtask_id=row.id, intention_id=work.id, root_intention_id=work.root_id
    )


async def drain(w):
    await asyncio.gather(*w.background._tasks)


async def send(w, ctx, name="beds.png", data=None, **more):
    path = w.dir / name
    path.write_bytes(picture() if data is None else data)
    text, failed = await w.tools.dispatch("send_file", {"file_path": str(path), **more}, context=ctx)
    assert not failed and "File sent successfully" in text
    await drain(w)


async def table(w, model):
    async with w.db.session() as s:
        return list(
            await s.scalars(select(model).where(model.agent_id == w.agent).order_by(model.created_at, model.id))
        )


async def detail(w, key, query="?files=1"):
    response = await _send(w.app, "GET", f"/updates/{key}{query}", headers=HEADERS)
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_file_stands_under_the_result_of_its_task(world):
    w = world
    ctx = await task(w)
    await send(w, ctx, caption="Blue glaze", cleanup=True)
    assert not (w.dir / "beds.png").exists()
    assert not await table(w, OwnerUpdate)
    updates = OwnerUpdates(w.db, w.settings)
    assert await updates.record(f"subtask:{ctx.subtask_id}:completed", "Background task", "Garden", "Done.")
    assert await updates.record(f"subtask:{uuid.uuid4()}:completed", "Background task", "Other", "Done.")
    await updates.close()
    row, other = await table(w, OwnerUpdate)
    (file,) = await table(w, ChatFile)
    text, part = (await detail(w, row.id))["parts"]
    assert text["text"] == "Done." and part == chat_files.part(file) and part["caption"] == "Blue glaze"
    assert len((await detail(w, other.id))["parts"]) == 1
    # An app that does not ask for files gets a line of text, as in the chat.
    assert (await detail(w, row.id, ""))["parts"][1] == {"type": "text", "text": "Picture: beds.png"}
    assert (await read(w, "files/" + part["id"])).content == picture()
    assert (await read(w, "files/" + part["id"], {})).status_code == 403
    assert (await chat_files.ChatFiles(w.db, "another", w.root).serve(part["id"], False)).status_code == 404


async def test_a_run_without_a_result_gets_one_quiet_row(world, monkeypatch):
    w = world
    ctx = await task(w, notify=False)
    await send(w, ctx, "plan.pdf", b"%PDF-1.4 plan")
    (row,) = await table(w, OwnerUpdate)
    assert (row.title, row.kind, row.source) == ("plan.pdf", "report", "Background task")
    await _send(w.app, "POST", "/updates/read", headers=HEADERS, json={"ids": [row.id]})
    path = [w.dir / name for name in ("beds.png", "beds2.png")]
    for p in path:
        p.write_bytes(picture())
    await asyncio.gather(*(w.tools.dispatch("send_file", {"file_path": str(p)}, context=ctx) for p in path))
    await drain(w)
    (row,) = await table(w, OwnerUpdate)
    assert row.title == "plan.pdf and 2 more" and row.read_at is None
    assert row.body.startswith("Sent to Telegram: plan.pdf, beds")
    assert [p["type"] for p in (await detail(w, row.id))["parts"]] == ["text", "file", "image", "image"]
    # Neither now nor after a restart in quiet hours does the phone hear of it.
    w.settings.heartbeat_quiet_start, w.settings.heartbeat_quiet_end = 23, 8
    now = datetime.now(UTC)
    updates = OwnerUpdates(w.db, w.settings)
    updates.push = AsyncMock()
    monkeypatch.setattr("nous.heart.owner_updates.asyncio", MagicMock(wraps=asyncio, sleep=AsyncMock()))
    await updates._resume_reports(now + timedelta(hours=1), now + timedelta(hours=1))
    updates.push.notify_update.assert_not_awaited()
    await updates.close()


@pytest.mark.parametrize(
    "wake,telegram,own", [("remember", True, False), ("continue", True, True), ("remember", False, True)]
)
async def test_a_workflow_shows_it_with_its_result_unless_that_goes_elsewhere(world, wake, telegram, own):
    w = world
    w.settings.dag_delivery_telegram_enabled = telegram
    dag = uuid.uuid4()
    work = intention(w, session=w.session, kind="dag", source=dag, wake=wake)
    await add(w, ExecutionDAG(id=dag, agent_id=w.agent, name="Week", status="running", delivery_generation=2), work)
    await send(w, ExecutionContext(kind="dag_node", session_id="s", dag_id=dag, root_intention_id=work.id))
    rows = await table(w, OwnerUpdate)
    assert [r.source for r in rows] == (["Workflow"] if own else [])
    if not own:
        await add(
            w,
            OwnerUpdate(
                agent_id=w.agent,
                kind="report",
                source="Workflow",
                source_key=f"dag:{dag}:g2",
                title="Week",
                body="Done.",
            ),
            OwnerUpdate(
                agent_id=w.agent,
                kind="warning",
                source="Workflow",
                source_key=f"dag:{dag}:g1",
                title="Week",
                body="Stopped.",
            ),
        )
        rows = {row.kind: row.id for row in await table(w, OwnerUpdate)}
        assert (await detail(w, rows["report"]))["parts"][1]["name"] == "beds.png"
        assert len((await detail(w, rows["warning"]))["parts"]) == 1  # the outcome before the retry
        # A copy from before the key had the generation is still found.
        async with w.db.session() as s:
            held = await s.scalar(select(ChatMessage).where(ChatMessage.client_key == f"files:dag:{dag}:g2"))
            held.client_key = f"files:dag:{dag}"
            await s.commit()
        assert (await detail(w, rows["report"]))["parts"][1]["name"] == "beds.png"


@pytest.mark.parametrize("workflow", [False, True])
@pytest.mark.parametrize("read_first", [False, True])
async def test_a_late_result_takes_the_files_place(world, workflow, read_first):
    w = world
    ago = datetime.now(UTC) - timedelta(hours=2)
    if workflow:
        w.settings.dag_delivery_telegram_enabled = True
        dag = uuid.uuid4()
        work = intention(w, session=w.session, kind="dag", source=dag)
        await add(
            w,
            ExecutionDAG(
                id=dag, agent_id=w.agent, name="Week", status="completed", completed_at=ago, delivery_generation=2
            ),
            work,
        )
        ctx = ExecutionContext(kind="dag_node", session_id="s", dag_id=dag, root_intention_id=work.id)
        key, source = f"dag:{dag}:g2", "Workflow"
    else:
        ctx = await task(w)
        async with w.db.session() as s:
            row = await s.get(Subtask, ctx.subtask_id)
            row.status, row.completed_at = "completed", ago
            await s.commit()
        key, source = f"subtask:{ctx.subtask_id}:completed", "Background task"
    await send(w, ctx)
    await w.background.show_left_over()
    (held,) = await table(w, OwnerUpdate)
    if read_first:
        await _send(w.app, "POST", "/updates/read", headers=HEADERS, json={"ids": [held.id]})
        assert (await detail(w, held.id))["read_at"] is not None

    updates = OwnerUpdates(w.db, w.settings)
    try:
        if workflow:
            assert await updates.record(f"dag:{dag}:g1", source, "Previous", "Earlier attempt.")
            assert (await detail(w, held.id))["body"] == held.body
            await asyncio.gather(*updates._tasks)
        updates.push = AsyncMock()
        assert await updates.record(key, source, "Garden", "Done.", session_id=w.session)
        await asyncio.gather(*updates._tasks)
        await w.background.show_left_over()
        rows = await table(w, OwnerUpdate)
        assert [r.title for r in rows] == (["Previous", "Garden"] if workflow else ["Garden"])
        result = rows[-1]
        assert result.id > held.id and result.created_at > held.created_at
        assert (result.source_key, result.kind, result.read_at) == (key, "result", None)
        page = (await _send(w.app, "GET", "/updates?limit=1", headers=HEADERS)).json()
        assert page["updates"][0]["id"] == result.id
        # A delayed read is about the file notice alone, even when the client marked the whole page.
        for body in ({"ids": [held.id]}, {"up_to": held.id}):
            await _send(w.app, "POST", "/updates/read", headers=HEADERS, json=body)
        shown = await detail(w, result.id)
        assert shown["read_at"] is None
        text, file = shown["parts"]
        assert text["text"] == "Done." and file["name"] == "beds.png"

        await _send(w.app, "POST", "/updates/read", headers=HEADERS, json={"ids": [result.id]})
        assert await updates.record(key, source, "Garden", "Done.", session_id=w.session)
        await asyncio.gather(*updates._tasks)
        assert [r.id for r in await table(w, OwnerUpdate)] == [r.id for r in rows]
        assert (await detail(w, result.id))["read_at"] is not None
        updates.push.notify_update.assert_awaited_once_with(result.id, "result")
    finally:
        await updates.close()


async def test_a_sweep_skips_an_uncommitted_result(world):
    w = world
    ctx = await task(w)
    await send(w, ctx)
    async with w.db.session() as s:
        row = await s.get(Subtask, ctx.subtask_id)
        row.status, row.completed_at = "completed", datetime.now(UTC) - timedelta(hours=2)
        await s.commit()
    updates = OwnerUpdates(w.db, w.settings)
    key = f"subtask:{ctx.subtask_id}:completed"
    async with w.db.session() as s:
        await updates._insert(s, key, "Background task", "Garden", "Done.", "report", None)
        await asyncio.wait_for(w.background.show_left_over(), 3)
        await s.commit()
    await updates.close()
    assert [r.source_key for r in await table(w, OwnerUpdate)] == [key]


async def test_a_result_does_not_wait_for_the_rest_of_the_sweep(world):
    w = world
    runs = [await task(w) for _ in range(2)]
    for ctx in runs:
        await send(w, ctx)
        async with w.db.session() as s:
            row = await s.get(Subtask, ctx.subtask_id)
            row.status, row.completed_at = "completed", datetime.now(UTC) - timedelta(hours=2)
            await s.commit()
    first, second = (f"subtask:{ctx.subtask_id}" for ctx in runs)
    updates = OwnerUpdates(w.db, w.settings)
    async with w.db.session() as s:
        # The same key, not committed: the sweep has to wait here with its notice for the second run.
        s.add(
            OwnerUpdate(agent_id=w.agent, kind="report", source="x", source_key=f"files:{second}", title="x", body="x")
        )
        await s.flush()
        sweep = asyncio.create_task(w.background.show_left_over())
        waits = text(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )
        async with asyncio.timeout(5):
            while not await s.scalar(waits):
                await asyncio.sleep(0.01)
        assert await updates.record(f"{first}:completed", "Background task", "Garden", "Done.")
        assert not sweep.done()
        await s.rollback()
    await asyncio.wait_for(sweep, 5)
    await updates.close()
    rows = await table(w, OwnerUpdate)
    assert {r.source_key for r in rows} == {f"{first}:completed", f"files:{second}"}
    assert len(rows) == 2 and all(r.read_at is None for r in rows)


async def test_a_cancelled_workflow_lists_only_files_it_sent(world):
    w = world
    w.settings.dag_delivery_telegram_enabled = True
    now = datetime.now(UTC)
    for sent in (True, False):
        dag = uuid.uuid4()
        work = intention(w, session=w.session, kind="dag", source=dag)
        await add(
            w,
            ExecutionDAG(
                id=dag, agent_id=w.agent, name="Week", status="cancelled", completed_at=now - timedelta(hours=2)
            ),
            work,
        )
        if sent:
            await send(w, ExecutionContext(kind="dag_node", session_id="s", dag_id=dag, root_intention_id=work.id))
        else:
            await add(
                w,
                ChatMessage(
                    agent_id=w.agent,
                    role="result",
                    origin="background",
                    status="deleted",
                    client_key=f"files:dag:{dag}:g0",
                    parts=[],
                ),
            )
    await w.background.show_left_over()
    (result,) = await table(w, OwnerUpdate)
    assert result.body == "Sent to Telegram: beds.png"


async def test_a_run_that_ended_without_its_result_gets_one_quiet_row(world):
    w = world
    long_ago = datetime.now(UTC) - timedelta(hours=2)
    ended, told, fresh, running = [await task(w) for _ in range(4)]
    for ctx in (ended, told, fresh, running):
        await send(w, ctx)
    await send(w, ended, "plan.pdf", b"%PDF-1.4 plan")
    dag, dag_told = uuid.uuid4(), uuid.uuid4()
    for key in (dag, dag_told):
        work = intention(w, session=w.session, kind="dag", source=key)
        await add(w, ExecutionDAG(id=key, agent_id=w.agent, name="Week", status="running"), work)
        await send(w, ExecutionContext(kind="dag_node", session_id="s", dag_id=key, root_intention_id=work.id))

    async def change(model, key, **values):
        async with w.db.session() as s:
            row = await s.get(model, key)
            for name, value in values.items():
                setattr(row, name, value)
            await s.commit()

    await change(Subtask, ended.subtask_id, status="cancelled", completed_at=long_ago)
    await change(Subtask, told.subtask_id, status="completed", completed_at=long_ago)
    await change(Subtask, fresh.subtask_id, status="completed", completed_at=datetime.now(UTC))
    await change(Subtask, running.subtask_id, status="running", created_at=long_ago)
    await change(ExecutionDAG, dag_told, status="failed", completed_at=long_ago)
    results = [f"subtask:{told.subtask_id}:completed", f"dag:{dag_told}:g0"]
    await add(
        w,
        *(OwnerUpdate(agent_id=w.agent, kind="report", source="x", source_key=k, title="x", body="x") for k in results),
    )
    for _ in range(2):
        await w.background.show_left_over()
    (row,) = [r for r in await table(w, OwnerUpdate) if r.source_key not in results]
    assert (row.source_key, row.kind, row.source) == (
        f"files:subtask:{ended.subtask_id}",
        "report",
        "Background task",
    )
    assert (row.title, row.body) == ("Weigh", "Sent to Telegram: beds.png, plan.pdf")
    assert [p["type"] for p in (await detail(w, row.id))["parts"]] == ["text", "image", "file"]
    # A retry ends the run before it for good, while it goes on itself. The check looks as soon as Nous starts.
    await change(ExecutionDAG, dag, delivery_generation=1)
    w.background.start()
    async with asyncio.timeout(5):
        while len(await table(w, OwnerUpdate)) < 4:
            await asyncio.sleep(0.01)
    row = next(r for r in await table(w, OwnerUpdate) if r.source_key == f"files:dag:{dag}:g0")
    assert (row.title, row.source) == ("Week", "Workflow")


async def test_a_key_that_cannot_be_read_does_not_stop_the_other_lines(world, caplog):
    w = world

    def held(key):
        return ChatMessage(
            agent_id=w.agent, role="result", origin="background", status="deleted", client_key=key, parts=[]
        )

    await add(w, held("files:dag:private-words"), held("files:private-words"), held("files:session:check-1"))
    ctx = await task(w)
    await send(w, ctx)
    async with w.db.session() as s:
        row = await s.get(Subtask, ctx.subtask_id)
        row.status, row.completed_at = "failed", datetime.now(UTC) - timedelta(hours=2)
        await s.commit()
    await w.background.show_left_over()
    await w.background.show_left_over()
    await BackgroundFiles(w.chat).show_left_over()
    (result,) = await table(w, OwnerUpdate)
    assert result.source_key == f"files:subtask:{ctx.subtask_id}"
    assert result.body.startswith("Ended without a result")
    assert caplog.text.count("cannot be read") == 2 and "private-words" not in caplog.text


async def test_a_copy_that_waits_stays_with_the_run_that_sent_it(world):
    w = world
    dag = uuid.uuid4()
    work = intention(w, session=w.session, kind="dag", source=dag)
    await add(w, ExecutionDAG(id=dag, agent_id=w.agent, name="Week", status="running"), work)
    read = asyncio.Event()
    lock = w.background._one

    class Lock:
        async def __aenter__(self):
            read.set()
            await lock.acquire()

        async def __aexit__(self, *_):
            lock.release()

    w.background._one = Lock()
    path = w.dir / "beds.png"
    path.write_bytes(picture())
    async with lock:
        ctx = ExecutionContext(kind="dag_node", session_id="s", dag_id=dag, root_intention_id=work.id)
        await w.tools.dispatch("send_file", {"file_path": str(path)}, context=ctx)
        await asyncio.wait_for(read.wait(), 5)
        async with w.db.session() as s:
            (await s.get(ExecutionDAG, dag)).delivery_generation = 1
            await s.commit()
    await drain(w)
    assert f"files:dag:{dag}:g0" in {m.client_key for m in await table(w, ChatMessage)}


async def test_only_work_that_is_certainly_the_owners_keeps_a_copy(world):
    w = world
    guest = await task(w, session="guest", notify=False)
    second = await task(w, notify=False, root=guest.root_intention_id, parent=guest.intention_id)
    foreign = intention(w, session=w.session, agent="another")
    guests_schedule = intention(w, session="guest", kind="schedule")
    fire = intention(w, parent=guests_schedule.id)
    later = intention(w, session=w.session, root=guest.root_intention_id, parent=guest.intention_id, kind="schedule")
    later_fire = intention(w, parent=later.id)
    owners = intention(w, session=w.session)
    await add(w, foreign, guests_schedule, fire, later, later_fire, owners)
    for ctx in (
        guest,
        second,  # its own row names the owner's session, but a guest started the work
        ExecutionContext(kind="subtask", session_id="a", subtask_id=uuid.uuid4()),
        ExecutionContext(kind="subtask", session_id="a", root_intention_id=foreign.id),
        ExecutionContext(kind="scheduled", session_id="a", root_intention_id=fire.id),
        ExecutionContext(kind="scheduled", session_id="a", root_intention_id=later_fire.id),
        ExecutionContext(kind="heartbeat_check", session_id="a"),
        ExecutionContext(kind="interactive", session_id="guest", root_intention_id=owners.id),
        ExecutionContext(kind="mcp", session_id=w.session, root_intention_id=owners.id),
    ):
        await send(w, ctx)
    assert w.http.post.await_count == 9 and not w.root.exists()
    assert not await table(w, OwnerUpdate) and not await table(w, ChatFile)


async def test_a_schedule_the_owner_made_in_the_chat_keeps_one(world):
    w = world
    schedule = intention(w, session=w.session, kind="schedule")
    fire = intention(w, parent=schedule.id)
    await add(w, schedule, fire)
    await send(w, ExecutionContext(kind="scheduled", session_id="a", schedule_id="1", root_intention_id=fire.id))
    assert [r.source for r in await table(w, OwnerUpdate)] == ["Scheduled task"]


async def fired(w, **given):
    """A run of a schedule that no session of the shared chat made."""
    schedule = intention(w, session="old", kind="schedule", **given)
    fire = intention(w, parent=schedule.id)
    await add(w, schedule, fire)
    return ExecutionContext(kind="scheduled", session_id="a", schedule_id="1", root_intention_id=fire.id)


async def test_an_older_schedule_from_the_owners_private_chat_keeps_one(world):
    w = world
    ctx = await fired(w, channel=f"telegram:{OWNER_CHAT}")
    await send(w, ctx)
    (row,) = await table(w, OwnerUpdate)
    assert (row.source, row.kind) == ("Scheduled task", "report")
    assert (await detail(w, row.id))["parts"][1]["name"] == "beds.png"
    # A schedule that a run of this one made has the same first cause.
    second = intention(w, root=ctx.root_intention_id, kind="schedule")
    fire = intention(w, parent=second.id)
    await add(w, second, fire)
    await send(w, ExecutionContext(kind="scheduled", session_id="b", root_intention_id=fire.id))
    assert len(await table(w, ChatFile)) == 2


async def test_an_older_schedule_needs_the_owners_channel_as_its_first_cause(world):
    w = world
    ours = f"telegram:{OWNER_CHAT}"
    contexts = [await fired(w, channel=c) for c in (None, "", "telegram:999", OWNER_CHAT, f"{ours}0", "slack:1")]
    contexts.append(await fired(w, channel=ours, agent="another"))
    for kind in ("subtask", "dag"):  # not a schedule, also when it made one later that names the channel
        work = intention(w, session="old", kind=kind, channel=ours)
        await add(w, work)
        contexts.append(ExecutionContext(kind="subtask", session_id="a", root_intention_id=work.id))
        contexts.append(await fired(w, root=work.id, parent=work.id, channel=ours))
    for ctx in contexts:
        await send(w, ctx)
    # A group is not the owner's private chat, and no owner's channel is not the same as a schedule without one.
    w.settings.telegram_chat_id = "-100"
    for channel in ("telegram:-100", None):
        await send(w, await fired(w, channel=channel))
    assert w.http.post.await_count == len(contexts) + 2 and not w.root.exists()
    assert not await table(w, OwnerUpdate) and not await table(w, ChatFile)


async def test_an_older_schedule_keeps_only_what_went_to_the_owners_chat(world):
    w = world
    ctx = await fired(w, channel=f"telegram:{OWNER_CHAT}")
    for chat in ("999", "-100", "", f"{OWNER_CHAT}0"):
        w.background.keep(ctx, "beds.png", picture(), None, chat)
    await drain(w)
    # The owner's chat becomes another one between the send and the copy: the chat of the send counts.
    ctx = await fired(w, channel="telegram:999")
    async with w.background._one:
        path = w.dir / "beds.png"
        path.write_bytes(picture())
        assert not (await w.tools.dispatch("send_file", {"file_path": str(path)}, context=ctx))[1]
        w.settings.telegram_chat_id = "999"
    await drain(w)
    assert not w.root.exists() and not await table(w, OwnerUpdate) and not await table(w, ChatFile)
    await send(w, ctx)
    assert len(await table(w, ChatFile)) == 1


async def test_a_goals_designated_delivery_keeps_one(world):
    w = world
    goal = await GoalStore(w.db, w.agent, w.settings).create(
        title="Plan", objective="A plan", done_when="Sent", proposed_by="owner", origin_channel="telegram:-123"
    )
    root = intention(w)
    await add(
        w,
        root,
        GoalSession(
            agent_id=w.agent, goal_id=goal.id, n=1, trigger="timer", first_subtask_id=uuid.uuid4(), root_id=root.id
        ),
    )
    data, path = b"%PDF-1.4 plan", w.dir / "plan.pdf"
    path.write_bytes(data)

    async def copy(limit, sink):
        sink.write(data)
        return hashlib.sha256(data).hexdigest()

    chat = str(w.settings.telegram_chat_id)
    binding = TelegramDelivery(
        w.agent,
        goal.id,
        "s1",
        "tasks/1/out/plan.pdf",
        root.id,
        str(path),
        chat,
        hashlib.sha256(data).hexdigest(),
        w.db,
        copy,
        AsyncMock(),
    )
    w.http.post.return_value = httpx.Response(
        200, json={"ok": True, "result": {"chat": {"id": int(chat)}, "message_id": 51}}
    )
    ctx = ExecutionContext(
        kind="continuation",
        session_id=f"intent-{root.id}",
        authority="internal_only",
        intention_id=root.id,
        root_intention_id=root.id,
    )
    for _ in range(2):  # the second finds it delivered already
        text, failed = await w.tools.dispatch(
            "send_file",
            {"file_path": str(path), "step_id": "s1"},
            context=ctx,
            outcome=CallOutcome(telegram_delivery=binding),
        )
        assert not failed, text
        await drain(w)
    (row,) = await table(w, OwnerUpdate)
    assert (row.title, row.source) == ("plan.pdf", "Goal")
    (file,) = await table(w, ChatFile)
    assert (w.root / str(file.id)).read_bytes() == data


async def test_a_copy_neither_delays_nor_fails_a_send(world, caplog):
    w = world
    ctx = await task(w, notify=False)
    async with w.background._one:  # the copy cannot go on, the send returns all the same
        path = w.dir / "beds.png"
        path.write_bytes(picture())
        text, failed = await asyncio.wait_for(w.tools.dispatch("send_file", {"file_path": str(path)}, context=ctx), 5)
        assert not failed and w.background._tasks
    await drain(w)
    assert len(await table(w, ChatFile)) == 1
    kept = set(w.root.iterdir())
    w.background._link = AsyncMock(side_effect=RuntimeError("private words"))
    await send(w, ctx)
    assert set(w.root.iterdir()) == kept and len(await table(w, ChatFile)) == 1
    assert "RuntimeError" in caplog.text and "private words" not in caplog.text
    w.tools.background_files = MagicMock(side_effect=RuntimeError("private words"))
    # A `_keep` in the model's own input never reaches the tool.
    await send(w, ctx, _keep="private words")
    w.tools.background_files.assert_called_once()
    assert "private words" not in caplog.text
    w.tools.background_files = None
    await send(w, ctx, _keep="private words")
    assert "TypeError" not in caplog.text
    w.tools.background_files = w.background.keep
    w.http.post.return_value = httpx.Response(400, json={"ok": False, "description": "no"})
    assert (await w.tools.dispatch("send_file", {"file_path": str(path)}, context=ctx))[1]
    w.settings.companion_chat_enabled = False
    w.http.post.return_value = httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})
    await send(w, ctx)
    assert len(await table(w, ChatFile)) == 1


async def test_the_chat_its_history_and_its_memory_do_not_know_the_copy(world):
    w = world
    shown = await w.messages()
    async with w.db.session() as s:
        start = await chat_history.start(s, w.agent)
    await _send(w.app, "POST", "/conversation/new", headers=HEADERS, json={})
    before = len(await w.messages())
    await send(w, await task(w, notify=False))
    assert len(await table(w, ChatFile)) == 1
    # A second "New chat" still divides nothing, although the hidden message came after the first.
    await _send(w.app, "POST", "/conversation/new", headers=HEADERS, json={})
    page = (await read(w, "messages?files=1&updates=1")).json()
    assert len(page["messages"]) == before == len(shown) + 1
    async with w.db.session() as s:
        assert await chat_history.start(s, w.agent) >= start
    earlier = (await read(w, "earlier?tz=UTC")).json()["conversations"]
    assert [c["messages"] for c in earlier] == [2]
    (turn,) = await ChatTranscript(w.db, w.agent).turns(w.session, whole=True)
    assert "beds.png" not in turn.user + turn.assistant
    await w.say("More")
    await w.settled()
    assert "beds.png" not in str(w.model.payloads[-1]["messages"])


async def test_the_sweep_keeps_a_copy_a_year_and_gives_up_copies_before_chat_files(world):
    w = world
    await send(w, await task(w, notify=False))
    (copy,) = await table(w, ChatFile)
    now = datetime.now(UTC)

    async def age(days):
        async with w.db.session() as s:
            for model in (ChatFile, ChatMessage):
                for row in await s.scalars(select(model).where(model.agent_id == w.agent)):
                    if model is ChatFile and row.id == copy.id or getattr(row, "id", None) == copy.message_id:
                        row.created_at = now - timedelta(days=days)
            await s.commit()

    await age(300)
    await w.chat.sweep()
    assert (await read(w, f"files/{copy.id}")).status_code == 200
    # A file of the chat, older than the copy, stays when both do not fit.
    message = (await w.rows())[0]
    old = w.chat.files.prepare(message.id, "chat.png", picture(), None)
    old.created_at = now - timedelta(days=350)
    await add(w, old)
    w.chat.files.max_bytes = len(picture())
    await w.chat.sweep()
    assert [f.name for f in await table(w, ChatFile)] == ["chat.png"]
    assert (await read(w, f"files/{copy.id}")).status_code == 404
    # An upload never claims, counts or replaces a copy: only files without a message wait.
    w.chat.files.max_bytes = chat_files.MAX_BYTES
    await send(w, await task(w, notify=False))
    copy = (await table(w, ChatFile))[-1]
    assert copy.message_id is not None
    await age(366)
    await w.chat.sweep()
    assert [f.name for f in await table(w, ChatFile)] == ["chat.png"]
    assert not [m for m in await table(w, ChatMessage) if m.client_key and m.client_key.startswith("files:")][1:]
    # What has expired makes room first: a fresh copy that then fits stays.
    async with w.db.session() as s:
        (await s.get(ChatFile, old.id)).created_at = now - timedelta(days=366)
        await s.commit()
    await send(w, await task(w, notify=False), "new.png")
    w.chat.files.max_bytes = len(picture())
    await w.chat.sweep()
    assert [f.name for f in await table(w, ChatFile)] == ["new.png"]


@pytest.mark.parametrize("which", ["result", "own"])
async def test_the_shared_example(world, which):
    w = world
    want = SHARED[which]
    run = uuid.uuid4()
    key = f"files:subtask:{run}"
    at = datetime.fromisoformat(want["created_at"])
    row = OwnerUpdate(
        agent_id=w.agent,
        kind=want["kind"],
        source=want["source"],
        title=want["title"],
        body=want["body"],
        source_key=f"subtask:{run}:completed" if which == "result" else key,
        created_at=at,
    )
    await add(
        w,
        row,
        ChatMessage(
            agent_id=w.agent,
            role="result",
            origin="background",
            status="deleted",
            client_key=key,
            parts=want["parts"][1:],
        ),
    )
    assert await detail(w, row.id) == {**want, "id": row.id}
    if which == "result":
        assert (await detail(w, row.id, ""))["parts"] == SHARED["result_without_files"]


async def test_a_message_that_was_deleted_has_no_way_to_its_files(world):
    """The file route knows ids only, as before. Nothing gives out the id: not a page, not an update."""
    w = world
    message = ChatMessage(agent_id=w.agent, role="user", origin="companion", status="deleted", parts=[])
    await add(w, message)
    file = w.chat.files.prepare(message.id, "gone.png", picture(), None)
    async with w.db.session() as s:
        s.add(file)
        (await s.get(ChatMessage, message.id)).parts = [chat_files.part(file)]
        await s.commit()
    assert str(file.id) not in (await read(w, "messages?files=1&updates=1")).text
    await add(
        w,
        OwnerUpdate(
            agent_id=w.agent, kind="report", source="Goal", title="x", body="x", source_key=f"inbox:{message.id}"
        ),
    )
    (row,) = await table(w, OwnerUpdate)
    assert len((await detail(w, row.id))["parts"]) == 1
