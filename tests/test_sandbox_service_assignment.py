"""An owner's stored service becomes a team tool only for its granted sandbox run."""

import base64
import io
import wave
from contextlib import asynccontextmanager
from functools import partial

import httpx
import pytest
from f099_support import env_factory, runner_env, use  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from test_box_tools import BOX, Place, boxed, set_run
from test_goal_teams_assign import assign, runs, set_goal, tools
from test_goal_teams_tools import (
    GRANTS,
    REPORT,
    allow,
    registry,  # noqa: F401
    revoke,
    view_bound,
)

from nous import team_task
from nous.api.tool_classes import SANDBOX_SERVICE_PREFIX, mcp_tool_identity
from nous.goals.team_work import task_loader
from nous.handlers.subtask_executor import execute_hardened
from nous.integrations.sandbox_services import SandboxServices
from nous.integrations.service_credentials import ServiceConfig, ServiceCredentialStore
from nous.integrations.service_request import request_output


@pytest.mark.postgres_only
@pytest.mark.parametrize("scenario", ["success", "revoked_after_dispatch", "rotate_before_dispatch", "offline"])
async def test_audio_from_an_owner_granted_sandbox_service(runner_env, tmp_path, monkeypatch, scenario):  # noqa: F811
    with io.BytesIO() as buffer:
        with wave.open(buffer, "wb") as media:
            media.setparams((1, 1, 8000, 0, "NONE", ""))
            media.writeframes(bytes([128]) * (180 * 8000))
        audio = buffer.getvalue()
    name = SANDBOX_SERVICE_PREFIX + "speech"
    staged = {}
    requests = []
    key = "sample-key-that-stays-in-the-host"

    async def ask(_kwargs):
        if scenario == "offline":
            await set_goal(w, sandbox_net="off")
        if scenario == "rotate_before_dispatch":
            await store.set_key("speech", "rotated-sample-key", desc.revision)
        return [use(name, input="Read this sample")]

    async def next_step(_kwargs):
        if scenario == "success" and staged:
            return [use("box_keep", path=next(iter(staged)))]
        return [REPORT]

    w = await boxed(runner_env, tmp_path, ask, next_step, [REPORT], **GRANTS)
    master = tmp_path / "master"
    master.write_bytes(base64.b64encode(b"a" * 32))
    w.env.settings.mcp_client_key_file = str(master)
    store = ServiceCredentialStore(w.db, w.env.settings)
    desc = await store.save(
        ServiceConfig(
            name="speech",
            enabled=True,
            url="https://speech.example.com/v1/audio",
            auth_header="X-Api-Key",
            request_template={"text": "{{input}}"},
            response_path="audio.data",
            extension="wav",
            mime_type="audio/wav",
            max_bytes=2000000,
            timeout_seconds=10,
        ),
        None,
    )
    desc = await store.set_key("speech", key, desc.revision)

    async def provider(req):
        requests.append(req.content)
        assert req.headers["X-Api-Key"] == key
        if scenario == "revoked_after_dispatch":
            await revoke(w, name)
        return httpx.Response(200, json={"audio": {"data": base64.b64encode(audio).decode(), "mimeType": "audio/wav"}})

    @asynccontextmanager
    async def client(*args):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as local:
            yield local

    async def put(self, data, *, goal_id, task, name, authorize):
        await authorize()
        staged[f"t{task}/{name}"] = data

    async def keep(self, path, *, task, sink=None):
        from nous.box.client import BoxRefused

        if path not in staged:
            raise BoxRefused("no_file")
        return staged[path] if sink is None else sink.write(staged[path])

    monkeypatch.setattr(Place, "put", put, raising=False)
    monkeypatch.setattr(Place, "keep", keep)
    manager = SandboxServices(w.env.dispatcher, store, w.tools, partial(request_output, client_factory=client))
    await manager.reload()
    try:
        assert (await assign(w, BOX, tools=[name, "set:box"]))[1]  # no owner grant
        await allow(w, name, mcp_tool_identity(name))
        await view_bound(w)
        assert (await assign(w, BOX, tools=[name, "read_file"]))[1]
        text, failed = await assign(w, BOX, tools=[name, "set:box"], on=tools(w, arrival_n=3))
        assert not failed, text
        run = (await runs(w))[-1]
        await set_run(w, run.id)
        team_task.set_task_loader(task_loader(w.db, w.agent))
        await execute_hardened(run, "service-run", runner=w.env.runner, heart=w.env.heart, settings=w.env.settings)
        assert len(requests) == (0 if scenario in ("offline", "rotate_before_dispatch") else 1)
        if scenario == "success":
            assert list(staged.values()) == [audio]
            (kept,) = tmp_path.rglob("kept-*.wav")
            with wave.open(str(kept), "rb") as file:
                assert file.getnframes() / file.getframerate() == 180
            assert not await store.claim_call(run.id, desc)
        else:
            assert not staged
        assert key not in str(w.model.calls)
    finally:
        team_task.set_task_loader(None)
        team_task.set_box_start(None)
        manager.close()


@pytest.mark.postgres_only
async def test_offline_refuses_assignment_before_credentials(runner_env, tmp_path):  # noqa: F811
    w = await boxed(runner_env, tmp_path)
    await set_goal(w, sandbox_net="off")
    for extra in ({"relay": "speech"}, {"tools": ["set:box", SANDBOX_SERVICE_PREFIX + "speech"]}):
        text, failed = await assign(w, BOX, **extra)
        assert failed and "This goal is offline" in text
    assert not await runs(w)
