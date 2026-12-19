"""The member dispatcher binds CLI relay requests to their current run, goal and owner permission."""

import base64
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

import httpx
import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from sqlalchemy import update
from test_box_tools import BOX, REPORT, Place, boxed, call, ran, set_run
from test_goal_teams_assign import assign, runs, set_goal, tools

from nous import team_task
from nous.api import box_tools
from nous.api.execution_context import ExecutionContext
from nous.goals.team_work import task_loader
from nous.integrations import provider_jobs
from nous.integrations.command_relay import forward_request
from nous.integrations.service_credentials import ServiceConfig, ServiceCredentialStore
from nous.storage.models import ProviderJob


@pytest.mark.postgres_only
@pytest.mark.parametrize("state", ["done", "failed", "cancelled", "paused", "offline"])
async def test_assigned_command_stops_forwarding_when_goal_ends(runner_env, tmp_path, monkeypatch, state):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    master = tmp_path / "master"
    master.write_bytes(base64.b64encode(b"a" * 32))
    w.env.settings.mcp_client_key_file = str(master)
    store = ServiceCredentialStore(w.db, w.env.settings)
    w.tools.relay_store = store
    owner_key = "only-for-the-local-provider"
    config = ServiceConfig(
        name="gemini",
        mode="relay",
        enabled=True,
        url="https://provider.example",
        auth_header="X-Goog-Api-Key",
        relay_key_env="GEMINI_API_KEY",
        relay_base_env="GOOGLE_GEMINI_BASE_URL",
        relay_paths=["/api/generate"],
        relay_allow_get=True,
    )
    saved = await store.save(config, None)
    await store.set_key("gemini", owner_key, saved.revision)
    team_task.set_relay_credentials(store.list_relay_credentials)
    team_task.set_task_loader(task_loader(w.db, w.agent))
    sent = []
    replies = []

    def provider(request):
        sent.append(request.headers["X-Goog-Api-Key"])
        return httpx.Response(200, json={"message": "ok"})

    @asynccontextmanager
    async def local_client(*_):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            yield client

    async def command(self, command, *, goal_id, key_env, base_env, forward, allow_get, **kwargs):
        assert allow_get
        assert key_env == "GEMINI_API_KEY" and base_env == "GOOGLE_GEMINI_BASE_URL"
        replies.append((await forward("/api/generate", b"{}"))[0])
        replies.append((await forward("/api/jobs/42", None))[0])
        if state == "offline":
            await set_goal(w, sandbox_net="off")
        else:
            await set_goal(w, state=state, pause_reason="owner" if state == "paused" else None)
        replies.append((await forward("/api/jobs/42", None))[0])
        return ran()

    monkeypatch.setattr(Place, "run_relay", command, raising=False)
    monkeypatch.setattr(box_tools, "forward_request", partial(forward_request, client_factory=local_client))
    try:
        text, failed = await assign(w, BOX, relay="gemini")
        assert not failed, text
        (run,) = await runs(w)
        await set_run(w, run.id)
        context = ExecutionContext.for_subtask(run, "subtask-1")
        await call(w.tools, "box_run", ctx=context, command="gemini -p hello")
        assert sent == [owner_key, owner_key]
        assert replies == [200, 200, 403]
    finally:
        team_task.set_relay_credentials(None)
        team_task.set_task_loader(None)
        team_task.set_box_start(None)


@pytest.mark.postgres_only
@pytest.mark.parametrize("dynamic", [False, True])
async def test_coordinator_hands_pending_job_to_another_member(runner_env, tmp_path, monkeypatch, dynamic):  # noqa: F811
    w = await boxed(runner_env, tmp_path, [REPORT])
    master = tmp_path / "master"
    master.write_bytes(base64.b64encode(b"a" * 32))
    w.env.settings.mcp_client_key_file = str(master)
    store = ServiceCredentialStore(w.db, w.env.settings)
    w.tools.relay_store = store
    saved = await store.save(
        ServiceConfig(
            name="render",
            mode="relay",
            enabled=True,
            url="https://provider.example",
            auth_header="Authorization",
            relay_key_env="RENDER_API_KEY",
            relay_base_env="RENDER_BASE_URL",
            **(
                {"relay_methods": ["GET", "PATCH"]}
                if dynamic
                else {"relay_paths": ["/render"], "relay_allow_get": True}
            ),
            job=dict(
                **({} if dynamic else {"launch_path": "/render"}),
                id_path="name",
                poll_path="/v1/{id}",
                done_path="done",
                result_path="output",
            ),
        ),
        None,
    )
    await store.set_key("render", "test-provider-key", saved.revision)
    requests = []
    replies = []

    def provider(request):
        requests.append((request.method, request.url.path))
        if request.method in {"POST", "PATCH"}:
            assert json.loads(request.content) == {"prompt": "local test"}
            return httpx.Response(200, json={"name": "operations/provider-private-id"})
        return httpx.Response(200, json={"done": True, "output": {"frames": 15}})

    @asynccontextmanager
    async def local_client(*_):
        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
            yield client

    async def command(self, command, *, forward, **kwargs):
        if dynamic:
            assert set(kwargs["methods"]) == {"GET", "PATCH"}
        if command == "launch" and dynamic:
            payload = {"method": "PATCH", "path": "/renders/intro", "body": {"prompt": "local test"}}
            endpoint = "/_nous/jobs/render"
            assert (await forward(endpoint, b"{}", method="PUT", content_type="application/json"))[0] == 403
            reply = await forward(
                endpoint, json.dumps(payload).encode(), method="POST", content_type="application/json"
            )
        elif command == "launch":
            reply = await forward("/_nous/jobs/render", b'{"prompt":"local test"}')
        else:
            reply = await forward("/_nous/jobs/" + replies[0]["handle"], None, **({"method": "GET"} if dynamic else {}))
        assert reply[0] == 200
        replies.append(json.loads(reply[2]))
        return ran()

    monkeypatch.setattr(Place, "run_relay", command, raising=False)
    monkeypatch.setattr(
        provider_jobs, "managed_request", partial(provider_jobs.managed_request, client_factory=local_client)
    )
    team_task.set_relay_credentials(store.list_relay_credentials)
    team_task.set_task_loader(task_loader(w.db, w.agent))
    try:
        text, failed = await assign(w, BOX, relay="render")
        assert not failed, text
        (creator,) = await runs(w)
        await set_run(w, creator.id)
        await call(w.tools, "box_run", ctx=ExecutionContext.for_subtask(creator, "subtask-1"), command="launch")
        assert replies[0]["state"] == "pending"
        handle = replies[0]["handle"]
        successor = tools(w, arrival_n=2)
        status, failed = await successor.team_status()
        assert not failed and handle in status and "provider-private-id" not in status
        text, failed = await assign(w, BOX, on=successor, relay="render", job_handle=handle, member="Finisher")
        assert not failed, text
        async with w.db.session() as session:
            await session.execute(
                update(ProviderJob)
                .where(ProviderJob.id == UUID(handle))
                .values(next_poll=datetime.now(UTC) - timedelta(seconds=1))
            )
            await session.commit()
        _, finisher = await runs(w)
        await set_run(w, finisher.id)
        await call(w.tools, "box_run", ctx=ExecutionContext.for_subtask(finisher, "subtask-2"), command="resume")
        assert replies[-1] == {"handle": handle, "state": "done", "result": {"frames": 15}}
        launch = ("PATCH", "/renders/intro") if dynamic else ("POST", "/render")
        assert requests == [launch, ("GET", "/v1/operations/provider-private-id")]
    finally:
        team_task.set_relay_credentials(None)
        team_task.set_task_loader(None)
        team_task.set_box_start(None)
