"""Real row locks and reservations, with an in-process simulated HTTPS provider."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from goals_support import active
from sqlalchemy import update
from team_support import teams_on
from test_command_relay import provider
from test_service_credentials import KEY, credentials  # noqa: F401

from nous.goals.store import GoalStore
from nous.integrations import provider_jobs as jobs
from nous.integrations.command_relay import DENIED, forward_request
from nous.integrations.service_credentials import ServiceConfig
from nous.storage.models import ProviderJob, Subtask

RAW = "operations/private-id"


@pytest.fixture
async def world(credentials, db, settings):  # noqa: F811 - imported pytest fixture
    settings = settings.model_copy(update={"subtask_hardening_enabled": True})
    teams_on(settings)
    goal = await active(SimpleNamespace(store=GoalStore(db, credentials.agent_id, settings)), team=True)
    runs = [uuid4(), uuid4()]
    async with db.session() as session:
        session.add_all([Subtask(id=id_, agent_id=credentials.agent_id, task="test", status="running") for id_ in runs])
        await session.commit()
    config = ServiceConfig(
        name="render",
        url="https://provider.example",
        auth_header="Authorization",
        mode="relay",
        relay_key_env="TEST_API_KEY",
        relay_base_env="TEST_BASE_URL",
        relay_allow_get=True,
        relay_paths=["/v1/generate", "/v1/generate?alt=sse"],
        enabled=True,
        job={
            "launch_path": "/v1/generate",
            "poll_path": "/v1/{id}",
            "id_path": "name",
            "done_path": "done",
            "result_path": "out.files.0.uri",
        },
    )
    desc = await credentials.save(config, None)
    desc = await credentials.set_key(config.name, KEY, desc.revision)
    return SimpleNamespace(store=credentials, db=db, goal=goal.id, desc=desc, runs=runs, authorize=AsyncMock())


async def send(w, client, path, body=None, *, successor=False, assigned=()):
    reply = await jobs.managed_request(
        w.desc,
        w.store,
        w.goal,
        w.runs[int(successor)],
        assigned,
        w.authorize,
        jobs.PREFIX + path,
        body,
        client_factory=client,
    )
    return reply[0], json.loads(reply[2])


async def due(w, handle, **values):
    async with w.db.session() as session:
        await session.execute(
            update(ProviderJob)
            .where(ProviderJob.id == UUID(handle))
            .values(next_poll=datetime.now(UTC) - timedelta(seconds=2), **values)
        )
        await session.commit()


@pytest.mark.postgres_only
async def test_dynamic_job_binds_method_target_and_body_to_one_launch(world):
    w = world
    config = w.desc.model_dump(exclude={"id", "has_key", "revision"})
    config.update(relay_paths=[], relay_allow_get=False, relay_methods=["GET", "PUT", "PATCH"])
    del config["job"]["launch_path"]
    w.desc = await w.store.save(ServiceConfig(**config), w.desc.revision)
    hits = []

    def serve(req):
        hits.append((req.method, req.url.raw_path, req.content))
        if req.method == "GET":
            return httpx.Response(200, json={"done": True, "out": {"files": [{"uri": "movie.mp4"}]}})
        return httpx.Response(200, json={"name": RAW})

    client = provider(serve)
    envelope = {"method": "PUT", "path": "/v2/jobs/video?model=x", "body": [1, 2]}
    for denied in (
        {"method": "POST"},
        {"path": "//other.example"},
        {"path": "/v2?access_token=x"},
        {"path": "/_nous/jobs/slot"},
        {"method": "GET"},
    ):
        assert (await send(w, client, "video", json.dumps(envelope | denied).encode()))[0] == 403
    assert not hits
    first = await send(w, client, "video", json.dumps(envelope).encode())
    handle = first[1]["handle"]
    assert first[1]["state"] == "pending"
    assert (await send(w, client, "video", json.dumps(dict(reversed(envelope.items()))).encode()))[1][
        "handle"
    ] == handle
    for changed in ({"method": "PATCH"}, {"path": "/v2/jobs/audio"}, {"body": [3]}):
        assert (await send(w, client, "video", json.dumps(envelope | changed).encode()))[0] == 409
    await due(w, handle)
    assert (await send(w, client, handle, successor=True, assigned=(UUID(handle),)))[1]["result"] == "movie.mp4"
    assert hits == [("PUT", b"/v2/jobs/video?model=x", b"[1,2]"), ("GET", ("/v1/" + RAW).encode(), b"")]
    assert (await send(w, client, "no-body", b'{"method":"PATCH","path":"/v2/start"}'))[1]["state"] == "pending"
    assert hits[-1] == ("PATCH", b"/v2/start", b"")


@pytest.mark.postgres_only
async def test_shared_slot_handoff_and_bounded_polling(world):
    w = world
    hits = []
    result = "https://provider.example/files/video.mp4"

    def serve(req):
        assert req.headers["Authorization"] == KEY
        hits.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"name": RAW})
        return httpx.Response(200, json={"done": True, "name": RAW, "out": {"files": [{"uri": result}]}})

    client = provider(serve)
    first, second = await asyncio.gather(*(send(w, client, "video", b'{"x":1}') for _ in range(2)))
    handle = first[1]["handle"]
    grant = (UUID(handle),)
    assert second[1]["handle"] == handle
    assert hits == [("POST", "/v1/generate")]
    assert (await send(w, client, "video", b'{"x":2}'))[0] == 409
    assert (await send(w, client, handle, successor=True))[0] == 403
    assert (await send(w, client, "other", b"{}", successor=True, assigned=grant))[0] == 403
    assert (await send(w, client, handle, successor=True, assigned=grant))[1]["retry_after"] > 0
    assert (
        await forward_request(w.desc, w.store, w.runs[0], w.authorize, "/v1/generate", b"{}", client_factory=client)
        == DENIED
    )
    assert (
        await forward_request(w.desc, w.store, w.runs[0], w.authorize, "/v1/" + RAW, None, client_factory=client)
        == DENIED
    )
    async with w.db.session() as s:
        assert await jobs.check_jobs(s, w.store.agent_id, w.goal, grant, w.desc.name, w.desc.revision)
        assert not await jobs.check_jobs(s, w.store.agent_id, uuid4(), grant, w.desc.name, w.desc.revision)
        listed = await jobs.list_jobs(s, w.store.agent_id, w.goal)
        assert listed == [
            {
                "handle": handle,
                "run_id": str(w.runs[0]),
                "slot": "video",
                "service": "render",
                "revision": w.desc.revision,
                "state": "pending",
            }
        ]
    assert (
        await forward_request(
            w.desc, w.store, w.runs[0], w.authorize, "/v1/generate?alt=sse", b"{}", client_factory=client
        )
        == DENIED
    )
    await due(w, handle)
    await asyncio.gather(*(send(w, client, handle, successor=True, assigned=grant) for _ in range(2)))
    assert await send(w, client, handle) == (200, {"state": "done", "handle": handle, "result": result})
    assert hits == [("POST", "/v1/generate"), ("GET", "/v1/" + RAW)]
    assert (
        await forward_request(
            w.desc, w.store, w.runs[0], w.authorize, "/v1/files/video.mp4", None, client_factory=client
        )
    )[0] == 200
    await w.store.set_key(w.desc.name, KEY + "2", w.desc.revision)
    assert (await send(w, client, handle))[0] == 403


@pytest.mark.postgres_only
async def test_lost_launch_never_replays(world):
    hits = []

    def lost(req):
        hits.append(req.method)
        raise httpx.ReadTimeout("lost upstream response")

    client = provider(lost)
    initial = await send(world, client, "lost", b"{}")
    assert initial[1]["state"] == "unknown"
    assert await send(world, client, "lost", b"{}") == initial
    assert await send(world, client, initial[1]["handle"]) == initial
    assert hits == ["POST"]


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("values", "state"),
    [({"polls": jobs.MAX_POLLS}, "budget_exhausted"), ({"deadline": datetime.now(UTC) - timedelta(days=1)}, "expired")],
)
async def test_budget_and_deadline_survive_handoff(world, values, state):
    hits = []

    def serve(req):
        hits.append(req.method)
        return httpx.Response(200, json={"name": RAW})

    client = provider(serve)
    handle = (await send(world, client, "render", b"{}"))[1]["handle"]
    await due(world, handle, **values)
    assert (await send(world, client, handle, successor=True, assigned=(UUID(handle),)))[1]["state"] == state
    assert hits == ["POST"]


@pytest.mark.parametrize("output", [f"https://example.com/{RAW}", {"nested": RAW}, "x" * (jobs.RESULT_BYTES + 1)])
def test_private_or_unbounded_result_is_refused(output):
    with pytest.raises(ValueError):
        jobs._safe_result(output, RAW)


@pytest.mark.postgres_only
async def test_slots_share_goal_limit_across_runs(world):
    hits = []

    def serve(req):
        hits.append(req.method)
        return httpx.Response(200, json={"name": f"operations/{len(hits)}"})

    client = provider(serve)
    for i in range(jobs.MAX_JOBS):
        assert (await send(world, client, f"part-{i}", b"{}", successor=bool(i % 2)))[0] == 200
    assert (await send(world, client, "extra", b"{}"))[0] == 429
    assert len(hits) == jobs.MAX_JOBS


@pytest.mark.postgres_only
async def test_escaped_secret_in_selected_result_never_reaches_sandbox(world):
    def serve(req):
        if req.method == "POST":
            return httpx.Response(200, json={"name": RAW})
        secret = "".join(f"\\u{ord(ch):04x}" for ch in KEY)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content='{"done":true,"out":{"files":[{"uri":"' + secret + '"}]}}',
        )

    client = provider(serve)
    handle = (await send(world, client, "video", b"{}"))[1]["handle"]
    await due(world, handle)
    _, status = await send(world, client, handle)
    assert status["state"] == "pending" and "result" not in status
