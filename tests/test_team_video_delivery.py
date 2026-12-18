"""A Telegram video receipt requires local decode checks on the bytes actually uploaded."""

import hashlib
import shutil
import struct
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import goal_tools, reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from test_goal_teams_assign import OUT, assign, finish, runs, world
from test_goal_telegram_delivery import ACK, binding, provider, saved, send  # noqa: F401

from nous.api.box_tools import keep_file
from nous.api.execution_context import ExecutionContext
from nous.api.telegram_tools import register_telegram_tools
from nous.storage.models import Goal, Intention
from nous.team_task import TeamTask

pytestmark = [
    pytest.mark.postgres_only,
    pytest.mark.skipif(
        sys.platform != "linux" or not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "prlimit")),
        reason="requires the Linux media tools from the runtime image",
    ),
]


def make_video(binding, tmp_path, *, audio):
    path = tmp_path / "fixture.mp4"
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=8:duration=3"]
    if audio:
        command.extend(["-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-c:a", "aac"])
    subprocess.run([*command, "-c:v", "mpeg4", "-threads", "1", str(path)], check=True, timeout=15)
    with path.open("ab") as output:
        padding = 16_800_000 - output.tell()
        output.write(struct.pack(">I4s", padding, b"free"))
        output.truncate(16_800_000)
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()

    async def copy(limit, sink):
        assert path.stat().st_size <= limit
        with path.open("rb") as source:
            shutil.copyfileobj(source, sink, length=256 * 1024)
        return digest

    return replace(binding, file_path=str(path), sha256=digest, copy=copy, video="video_with_audio")


async def test_native_video_checks_and_receipt(binding, tmp_path):
    movie = make_video(binding, tmp_path, audio=True)
    ack = {"ok": True, "result": {**ACK["result"], "video": {"file_unique_id": "verified-video"}}}
    client = provider(payload=ack)
    response = client.post.return_value

    async def upload(url, *, files, **kwargs):
        assert url.endswith("/sendVideo") and set(files) == {"video"}
        assert hashlib.file_digest(files["video"][1], "sha256").hexdigest() == movie.sha256
        return response

    client.post.side_effect = upload
    result, outcome = await send(movie, client)
    assert not result.get("is_error"), result
    assert outcome.external_ref == "51"
    evidence = (await saved(movie)).media_evidence
    assert evidence["method"] == "sendVideo" and evidence["sha256"] == movie.sha256
    assert evidence["duration_seconds"] == pytest.approx(3, abs=0.1)
    assert len(evidence["samples"]) == 3 and evidence["audio_checked"] is True
    assert evidence["file_unique_id"] == "verified-video"
    assert (await send(replace(movie, replay_only=True), client))[1].external_ref == "51"
    client.post.assert_awaited_once()


async def test_video_rejects_missing_required_audio_and_holds_nonvideo_ack(binding, tmp_path):
    movie = make_video(binding, tmp_path, audio=False)
    client = provider()
    assert (await send(movie, client))[0]["is_error"]
    assert await saved(movie) is None
    client.post.assert_not_awaited()
    optional_audio = replace(movie, video="video")
    assert (await send(optional_audio, client))[1].uncertain
    assert (await saved(movie)).state == "unknown"
    assert (await send(optional_audio, client))[1].uncertain
    client.post.assert_awaited_once()


async def test_team_keeps_verifies_sends_and_finishes_video(binding, runner_env, tmp_path):
    movie = make_video(binding, tmp_path, audio=True)
    w = await world(runner_env, tmp_path, telegram_chat_id="-123", telegram_bot_token="fixture")
    w.env.settings._owner_sends_mode = "on"
    w.env.settings._goal_review_enabled = False  # The receipt can finish this goal without a review pass.
    assert not (await assign(w, OUT))[1]
    run = (await runs(w))[0]
    await finish(w, run)
    task = TeamTask(uuid4(), w.root.id, 1, 1)
    with Path(movie.file_path).open("rb") as source:
        kept = keep_file(task, "movie.mp4", source, str(tmp_path))
    rule = {
        "chat_id": "-123",
        "step_id": "s1",
        "required_steps": [],
        "video": "video_with_audio",
        "artifact_path": "tasks/1/out/kept-1-movie.mp4",
    }
    token = uuid4()
    async with w.db.session() as session:
        await session.execute(update(Goal).where(Goal.id == w.goal.id).values(delivery_rule=rule))
        await session.execute(
            update(Intention).where(Intention.id == w.root.id).values(state="deciding", claim_token=token)
        )
        await session.commit()
    _, plan = goal_tools(w, w.goal, w.row)
    assert not (await plan(steps=[{"text": "Verify and deliver the MP4"}]))[1]
    client = provider(payload={"ok": True, "result": {**ACK["result"], "video": {"file_unique_id": "native-mp4"}}})
    register_telegram_tools(w.env.dispatcher, w.env.settings, client)
    w.env.runner.set_team_delivery_check(w.chain.check_delivery)
    ctx = ExecutionContext(
        kind="continuation",
        authority="internal_only",
        intention_id=w.root.id,
        root_intention_id=w.root.id,
        coordinator=True,
        claim_token=token,
    )
    result = await w.env.runner._dispatch_with_ledger(
        ctx,
        "send_file",
        {"step_id": "s1", "file_path": str(tmp_path / kept)},
        owner_send=True,
        session_id="team",
        ledger=None,
        keys_this_turn=set(),
        dag_node_id=None,
        turn_number=1,
        is_background=True,
    )
    assert not result.is_error, result.text
    assert (await w.store.get(w.goal.id)).state == "done"
    receipt = await saved(replace(binding, goal_id=w.goal.id))
    assert receipt.media_evidence["sha256"] == movie.sha256 and receipt.media_evidence["audio_checked"] is True
    await w.store.reconcile_deliveries()
    client.post.assert_awaited_once()
