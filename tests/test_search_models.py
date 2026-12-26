"""Synthetic two-generation retrieval. No external traffic."""

import asyncio
import hashlib
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from starlette.applications import Starlette

from nous.api.model_routes import model_routes
from nous.api.owner_guard import OwnerGuard
from nous.brain.embeddings import EmbeddingUnavailableError, embed_query
from nous.brain.rebuild import SOURCES, Rebuild, state
from nous.brain.search_models import Choice, Compatible, probe, unpack
from nous.brain.vector_slot import slot
from nous.config import Settings
from nous.heart.heart import Heart
from nous.heart.schemas import FactInput
from nous.llm import openai_compat as compat
from nous.llm.directory import Conflict, Directory
from nous.llm.jobs import Profile, Server

SERVER = Server(name="local", address="http://10.1.2.3:7999/v1")
CHOICE = Choice(server="local", model="short", limit=24, query_prefix="q: ", document_prefix="d: ")


@pytest.fixture
def calls(monkeypatch):
    log = []

    async def request(address, key, path, data):
        assert address == SERVER.address and not key and path == "/embeddings"
        log.append(data)
        return {
            "data": [{"index": i, "embedding": [1.0, len(t), 0.3]} for i, t in reversed(list(enumerate(data["input"])))]
        }

    monkeypatch.setattr(compat, "request", request)
    return log


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [0, 0],
        [float("nan")],
        [float("inf")],
        [True],
        ["1"],
        None,
        [1e100],
    ],
)
def test_bad_vectors(bad):
    with pytest.raises(Conflict):
        unpack({"data": [{"index": 0, "embedding": bad}]}, 1)


async def test_batch_order_width_and_shortening(monkeypatch):
    directory = Directory(Settings(_env_file=None), None)
    directory.profile = Profile(servers=[SERVER])
    log = []

    async def respond(address, key, path, data):
        log.append(data)
        return {"data": [{"index": i, "embedding": [1.0] * data.get("dimensions", 1800)} for i in [1, 0]]}

    monkeypatch.setattr(compat, "request", respond)
    spec = await probe(CHOICE, directory)
    assert spec.width == 1536 and spec.shorten
    assert "dimensions" not in log[0] and log[1]["dimensions"] == 1536
    with pytest.raises(Conflict):
        unpack({"data": [{"index": 0, "embedding": [1]}] * 2}, 2)
    with pytest.raises(Conflict):
        unpack({"data": [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [2, 3]}]}, 2)

    async def ignore(*args):
        return await respond(*args[:-1], {})

    monkeypatch.setattr(compat, "request", ignore)
    with pytest.raises(Conflict):
        await probe(CHOICE, directory)


@pytest.fixture
async def change(db, calls, monkeypatch):
    monkeypatch.setenv("NOUS_EMBEDDING_SERVER_URL", "")
    settings = Settings(
        _env_file=None,
        OPENAI_API_KEY="",
        agent_id="test-search-" + uuid4().hex,
        owner_route_secret_sha256=hashlib.sha256(b"test-owner").hexdigest(),
    )
    d = Directory(settings, db)
    await d.load()
    await d.save(0, Profile(servers=[SERVER]), {})
    job = Rebuild(d)
    await job.load()
    try:
        yield job
    finally:
        await job.close()
        async with db.session() as s:
            for table in [*SOURCES, "nous_system.embedding_state", "nous_system.model_providers"]:
                await s.execute(text(f"DELETE FROM {table} WHERE agent_id=:a"), {"a": d.agent})
            await s.commit()


async def seed(job):
    async with job.db.session() as s:
        for query in (
            "brain.decisions(agent_id, description, confidence, category, stakes) "
            "VALUES(:a,'A diagram',.7,'process','low')",
            "heart.episodes(agent_id,summary) VALUES(:a,'A blue door')",
            "heart.episode_chunks(agent_id,episode_id,chunk_index,content) "
            "SELECT agent_id,id,0,'A square' FROM heart.episodes WHERE agent_id=:a",
            "heart.facts(agent_id,content) VALUES(:a,'The triangle is yellow and next to the blue door')",
            "heart.procedures(agent_id,name) VALUES(:a,'Draw a line')",
            "heart.censors(agent_id,trigger_pattern,reason) VALUES(:a,'orange','Caution')",
        ):
            await s.execute(text("INSERT INTO " + query), {"a": job.agent})
        await s.commit()


@pytest.mark.postgres_only
async def test_owner_preview_and_two_model_switch(change, calls):
    job = change
    await seed(job)
    app = Starlette(routes=model_routes(job.settings, OwnerGuard(job.settings)))
    url = "/settings/models/search"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get(url)).status_code == 403
        assert (await c.post(url)).status_code == 403
        assert not calls
        c.headers["X-Nous-Owner-Secret"] = "test-owner"
        res = await c.post(url, json={"action": "preview", "revision": 1, "choice": CHOICE.model_dump()})
        assert res.status_code == 200, res.text
        preview = res.json()
        assert preview["total"] == 6 and preview["over"] == 1 and not job.live
        assert len(calls) == 1
        res = await c.post(url, json={"action": "start", "revision": 1, "spec": preview["spec"]})
        assert res.status_code == 200, res.text
        await asyncio.wait_for(job.task, 30)
        summary = (await c.get(url)).json()
        assert not summary["error"] and summary["generation"] == 1, summary
        assert summary["watching"] and summary["since"] and summary["previous"]
        assert not summary["textOnly"]
        async with job.db.session() as s:
            for table in SOURCES:
                row = (
                    await s.execute(
                        text(f"""SELECT embedding IS NULL, vector_dims(embedding_b)
                                              FROM {table} WHERE agent_id=:a"""),
                        {"a": job.agent},
                    )
                ).one()
                assert tuple(row) == (True, 1536)
            assert (
                await s.scalar(
                    text("""SELECT count(*) FROM pg_indexes
                  WHERE schemaname IN ('brain','heart') AND indexname LIKE 'idx%embedding_b'""")
                )
            ) == 7
        v = await job.live.embed("blue")
        await job.live.embed("blue")
        q = await embed_query(job.live, "blue")
        assert calls[-2]["input"] == ["d: blue"] and calls[-1]["input"] == ["q: blue"]
        assert v.generation == q.generation == 1 and v[:3] == [1, 7, 0.3] and not any(v[3:])
        assert all("dimensions" not in d for d in calls)
        assert all(len(t.encode()) <= 24 for d in calls for t in d["input"])
        with pytest.raises(Conflict):
            await job.directory.save(1, Profile(), {})
        limits = summary["limits"] | {"prototype": 0.92}
        await job.confirm(1, limits)
        assert job.live.current.cutoff("prototype", 0) == 0.92 and not job.live.current.watching
        spec = await probe(CHOICE.model_copy(update={"model": "second"}), job.directory)
        with pytest.raises(Conflict):
            await job.start(spec)
        await job.remove_previous(1)
        await job.start(spec)
        await job.task
        assert (await job.summary())["generation"] == 2 and job.live.current.watching
        async with job.db.session() as s:
            with pytest.raises(EmbeddingUnavailableError):
                await slot(s, job.agent, v, write=True)
            assert (await slot(s, job.agent)).column == "embedding"
            assert await s.scalar(
                text("SELECT embedding_b IS NOT NULL FROM heart.facts WHERE agent_id=:a"), {"a": job.agent}
            )
            with pytest.raises(DBAPIError, match="Embedding generation changed"):
                await s.execute(
                    text("UPDATE heart.facts SET embedding=CAST(:v AS vector) WHERE agent_id=:a"),
                    {"v": json.dumps([1.0] * 1536), "a": job.agent},
                )


@pytest.mark.postgres_only
async def test_home_policy_changes_between_embedding_batches(change, monkeypatch):
    d = change.directory
    cloud = Server(name="local", address="https://example.com/v1")
    await d.save(d.revision, Profile(servers=[cloud]), {})
    sent = []

    async def respond(address, key, path, data):
        sent.append(data["input"])
        if len(sent) == 2:
            await d.save(d.revision, Profile(servers=[cloud], choices={"embedding": {"local_only": True}}), {})
        return {"data": [{"index": i, "embedding": [1.0]} for i in range(len(data["input"]))]}

    monkeypatch.setattr(compat, "request", respond)
    provider = Compatible(await probe(CHOICE, d), d)
    with pytest.raises(EmbeddingUnavailableError):
        await provider.embed_batch([str(i) for i in range(65)])
    with pytest.raises(Conflict, match="home server"):
        await probe(CHOICE, d)
    assert list(map(len, sent)) == [2, 64]
    await d.save(d.revision, Profile(servers=[SERVER], choices={"embedding": {"local_only": True}}), {})
    assert (await probe(CHOICE, d)).address == SERVER.address
    with pytest.raises(EmbeddingUnavailableError):
        await provider.embed("old address")
    assert len(sent) == 3


async def test_legacy_retries_obey_the_latest_home_policy(monkeypatch):
    settings = Settings(_env_file=None, OPENAI_API_KEY="invented")
    d = Directory(settings, None)
    live = Rebuild(d).live
    sent = []

    async def busy(request):
        sent.append(request.url.host)
        d.profile = Profile(choices={"embedding": {"local_only": True}})
        return httpx.Response(503)

    monkeypatch.setattr(live.legacy._client, "_transport", httpx.MockTransport(busy))
    monkeypatch.setattr(live.legacy._client, "_mounts", {})
    try:
        with pytest.raises(EmbeddingUnavailableError, match="home network"):
            await live.embed("A circle")
        assert sent == ["api.openai.com"]
    finally:
        await live.close()


@pytest.mark.postgres_only
async def test_script_stops_before_next_request_after_owner_changes_policy(change, calls):
    from nous.brain.rebuild import load_for_script

    d = change.directory
    await change.start(await probe(CHOICE, d))
    await change.task
    assert "thresholds" in change.live.backfill_error()
    await change.confirm(1, (await change.summary())["limits"])
    live = await load_for_script(d.db, d.settings, d.agent)
    try:
        assert live.backfill_error() is None
        await live.embed("one")
        await d.save(d.revision, Profile(servers=[SERVER], choices={"embedding": {"local_only": True}}), {})
        with pytest.raises(EmbeddingUnavailableError):
            await live.embed("two")
        assert len(calls) == 2
    finally:
        await live.close()


@pytest.mark.postgres_only
async def test_backfills_need_confirmed_dedup_before_watermark(change, monkeypatch, capsys):
    from scripts import backfill_enumerative_facts as enumerative
    from scripts import backfill_exemplar_facts as exemplar

    d = change.directory
    settings = change.settings.model_copy(update={"anthropic_api_key": "invented", "openai_api_key": "invented"})
    monkeypatch.setattr(enumerative, "Settings", lambda: settings)
    monkeypatch.setattr(exemplar, "Settings", lambda: settings)
    await d.save(d.revision, Profile(servers=[SERVER], choices={"embedding": {"local_only": True}}), {})
    args = dict(agent_id=d.agent, since=None, max_episodes=0, density_threshold=None, dry_run=False)
    for reason in ("home", "thresholds"):
        assert await enumerative._run_backfill(**args, extraction_budget=0) == 2
        assert await exemplar._run_backfill(**args) == 2
        output = capsys.readouterr()
        assert "ROLLBACK" not in output.out
        assert output.err.count(reason) == 2
        if reason == "home":
            await change.start(await probe(CHOICE, d))
            await change.task


@pytest.mark.postgres_only
async def test_read_does_not_wait_for_the_first_uncommitted_write(db):
    agent = "test-search-" + uuid4().hex
    async with db.session() as writer, db.session() as reader:
        assert (await slot(writer, agent, write=True)).generation == 0
        await reader.execute(text("SET LOCAL lock_timeout = '500ms'"))
        assert (await slot(reader, agent)).generation == 0
        assert not await reader.scalar(
            text("SELECT count(*) FROM nous_system.embedding_state WHERE agent_id=:a"), {"a": agent}
        )


@pytest.mark.postgres_only
async def test_concurrent_edit_restart_and_writer_drain(change, calls, monkeypatch):
    job = change
    await seed(job)
    spec = await probe(CHOICE, job.directory)
    monkeypatch.setattr(job, "resume", lambda: None)
    await job.start(spec)
    provider = Compatible(spec, job.directory)
    original = provider.embed_batch

    async def edit(texts):
        async with job.db.session() as s:
            await s.execute(text("UPDATE heart.facts SET content='New text' WHERE agent_id=:a"), {"a": job.agent})
            await s.commit()
        return await original(texts)

    monkeypatch.setattr(provider, "embed_batch", edit)
    assert await job.batch("heart.facts", provider, 1)
    assert (await job.summary())["built"] == 0
    monkeypatch.setattr(provider, "embed_batch", original)
    assert await job.batch("heart.facts", provider, 1)
    assert (await job.summary())["built"] == 1
    async with job.db.session() as s:
        await s.execute(text("UPDATE heart.facts SET content='Later' WHERE agent_id=:a"), {"a": job.agent})
        await s.execute(text("DELETE FROM heart.censors WHERE agent_id=:a"), {"a": job.agent})
        await s.commit()
    assert (await job.summary())["built"] == 0
    resumed = Rebuild(job.directory)
    async with job.db.session() as s:
        assert (await slot(s, job.agent, write=True)).generation == 0
        await resumed.load()
        for _ in range(100):
            status = await resumed.summary()
            if status["built"] == 5:
                break
            await asyncio.sleep(0.05)
        assert status["built"] == 5 and not resumed.live
        await asyncio.sleep(0.2)
        assert (await state(s, job.agent)).generation == 0
        await s.commit()
    await asyncio.wait_for(resumed.task, 10)
    assert resumed.live.current.generation == 1
    assert any(d["input"] == ["d: Later"] for d in calls)


@pytest.mark.postgres_only
async def test_local_first_install_and_live_writes(change, calls, monkeypatch):
    monkeypatch.setenv("NOUS_EMBEDDING_SERVER_URL", SERVER.address)
    monkeypatch.setenv("NOUS_EMBEDDING_SERVER_MODEL", "tiny")
    monkeypatch.setenv("NOUS_EMBEDDING_SERVER_QUERY_PREFIX", "ask ")
    job = Rebuild(change.directory)
    live = await job.load()
    assert live and live.current.watching
    await job.task
    heart = Heart(job.db, job.settings, live)
    a = await heart.learn(FactInput(content="The first painted arc is blue."))
    b = await heart.learn(FactInput(content="The second painted arc is red."))
    assert a.id != b.id
    hits = await heart.facts.search("painted arc")
    assert {a.id, b.id} <= {hit.id for hit in hits}
    assert calls[-1]["input"] == ["ask painted arc"]
    async with job.db.session() as s:
        assert (
            await s.scalar(
                text("""SELECT count(*) FROM heart.facts WHERE agent_id=:a
            AND embedding IS NULL AND embedding_b IS NOT NULL"""),
                {"a": job.agent},
            )
            == 2
        )


def test_all_vector_writes_use_the_generation_helper():
    """ORM assignments, constructor/update keywords and raw SQL including maintenance scripts."""
    import ast
    import re
    from pathlib import Path

    writes = re.compile(
        r"(?is)\b(?:insert\s+into\s+[\w.]+\s*\([^)]*\bembedding(?:_b)?\b|"
        r"update\s+[\w.]+(?:\s+\w+)?\s+set\s+[^;]*?\bembedding(?:_b)?\s*=)"
    )
    names = {"embedding", "embedding_b"}

    def bypass(tree):
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and n.attr in names and isinstance(n.ctx, ast.Store):
                return True
            if isinstance(n, ast.Call) and isinstance(n.func, (ast.Name, ast.Attribute)):
                name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr
                if name in {"Decision", "Fact", "Censor", "Procedure", "Episode", "EpisodeChunk", "values"}:
                    if any(k.arg in names for k in n.keywords):
                        return True
                if name == "setattr" and len(n.args) > 1 and getattr(n.args[1], "value", None) in names:
                    return True
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and writes.search(n.value):
                return True
        return False

    for example in (
        "x.embedding = v",
        "Fact(embedding=v)",
        "update(Fact).values(embedding_b=v)",
        "text('INSERT INTO heart.facts (id, embedding) VALUES (:i,:e)')",
        "text('UPDATE heart.episodes SET summary=:s, embedding_b=:e')",
    ):
        assert bypass(ast.parse(example))
    root = Path(__file__).parents[1]
    for folder in ("nous", "scripts", "nous_eval"):
        for path in (root / folder).rglob("*.py"):
            source = path.read_text()
            if "embedding" in source.lower():
                assert not bypass(ast.parse(source)), path.relative_to(root)


@pytest.mark.postgres_only
async def test_original_payload_model_and_dimensions_survive_restart(change, monkeypatch):
    from nous.brain.embeddings import EmbeddingProvider
    from nous.brain.rebuild import load_for_script

    sent = []

    async def send(self, payload, **_):
        sent.append(payload)
        return {"data": [{"index": 0, "embedding": [1.0] * 1536}]}

    monkeypatch.setattr(EmbeddingProvider, "_send", send)
    settings = change.settings.model_copy(update={"openai_api_key": "invented", "embedding_model": "original"})
    job = Rebuild(Directory(settings, change.db))
    live = await job.load()
    try:
        await embed_query(live, "Shape")
        await live.embed("Shape")  # the original shared LRU
    finally:
        await live.close()
    settings.embedding_model = "different"
    settings.embedding_dimensions = 512
    live = await load_for_script(change.db, settings, change.agent)
    try:
        await live.embed("Shape")
    finally:
        await live.close()
    assert sent == [{"model": "original", "input": "Shape", "dimensions": 1536}] * 2


@pytest.mark.postgres_only
async def test_old_server_failure_and_failed_batch_leave_text_search_available(change, monkeypatch):
    job = change
    await job.start(await probe(CHOICE, job.directory))
    await job.task
    heart = Heart(job.db, job.settings, job.live)
    memory = await heart.learn(FactInput(content="Cobalt paint covers the metal gate."))
    spec = await probe(CHOICE.model_copy(update={"model": "new"}), job.directory)
    real_request = compat.request

    async def down(*args, **kwargs):
        raise RuntimeError("a private server failure")

    monkeypatch.setattr(compat, "request", down)
    await job.start(spec)
    await job.task
    assert memory.id in {hit.id for hit in await heart.facts.search("cobalt")}
    status = await job.summary()
    assert status["textOnly"] and status["error"] and status["pending"]
    assert status["generation"] == 1 and "private server failure" not in json.dumps(status)
    monkeypatch.setattr(compat, "request", real_request)
    job.resume()
    await job.task
    status = await job.summary()
    assert status["generation"] == 2 and not status["error"] and not status["textOnly"]
