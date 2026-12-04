"""The member dispatcher binds CLI relay requests to their current run, goal and owner permission."""

import base64
from contextlib import asynccontextmanager
from functools import partial

import httpx
import pytest
from f099_support import env_factory, runner_env  # noqa: F401
from goals_support import reset_goal_report_channel  # noqa: F401
from test_box_tools import BOX, REPORT, Place, boxed, call, ran, set_run
from test_goal_teams_assign import assign, runs, set_goal

from nous import team_task
from nous.api import box_tools
from nous.api.execution_context import ExecutionContext
from nous.goals.team_work import task_loader
from nous.integrations.command_relay import forward_request
from nous.integrations.service_credentials import ServiceConfig, ServiceCredentialStore


@pytest.mark.postgres_only
@pytest.mark.parametrize("state", ["done", "failed", "cancelled", "paused"])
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
