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
CHOICE = Choice(server="local", model="short", limit=8, query_prefix="q: ", document_prefix="d: ")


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

    attempts = 0
    monkeypatch.setattr("nous.brain.rebuild.RETRY_DELAYS", (0, 0, 0))

    async def down(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise RuntimeError("a private server failure")

    monkeypatch.setattr(compat, "request", down)
    await job.start(spec)
    await job.task
    assert attempts == 4
    assert memory.id in {hit.id for hit in await heart.facts.search("cobalt")}
    status = await job.summary()
    assert status["textOnly"] and status["error"] and status["pending"]
    assert status["generation"] == 1 and "private server failure" not in json.dumps(status)
    monkeypatch.setattr(compat, "request", real_request)
    job.resume()
    await job.task
    status = await job.summary()
    assert status["generation"] == 2 and not status["error"] and not status["textOnly"]


@pytest.mark.postgres_only
@pytest.mark.parametrize("kind", [*SOURCES, "document"])
@pytest.mark.parametrize("down", [False, True])
async def test_write_after_switch_preserves_source(change, monkeypatch, kind, down):
    from nous.api.tools import ingest_document_text
    from nous.brain.brain import Brain
    from nous.brain.schemas import RecordInput
    from nous.brain.vector_slot import Vector
    from nous.handlers.episode_summarizer import EpisodeSummarizer
    from nous.heart.schemas import CensorInput, EpisodeInput, ProcedureInput

    job = change
    await job.start(await probe(CHOICE, job.directory))
    await job.task
    heart = Heart(job.db, job.settings, job.live)
    brain = Brain(database=job.db, settings=job.settings, embedding_provider=job.live)
    table = "heart.episode_chunks" if kind == "document" else kind
    if table == "heart.episode_chunks":
        episode = await heart.start_episode(EpisodeInput(summary="A garden."))
    method = "embed_batch" if table == "heart.episode_chunks" else "embed"
    original = getattr(job.live, method)
    seen = []

    async def race(value, **kw):
        seen.append(value)
        if len(seen) == 1:
            stale = Vector([0.2] * 1536, job.agent, 0)
            return [stale for _ in value] if method == "embed_batch" else stale
        if down:
            raise EmbeddingUnavailableError("offline")
        return await original(value, **kw)

    monkeypatch.setattr(job.live, method, race)
    content = "The gardener planted blue flowers beside the old gate. " * 24
    if kind == "heart.facts":
        await heart.learn(FactInput(content="The gardener waters the new plants beside the gate every morning."))
    elif kind == "brain.decisions":
        await brain.record(
            RecordInput(
                description="Plant dahlias beside the fence to shade the walkway",
                confidence=0.6,
                category="process",
                stakes="low",
            )
        )
    elif kind == "heart.procedures":
        await heart.store_procedure(ProcedureInput(name="Planting"))
    elif kind == "heart.episodes":
        await heart.start_episode(EpisodeInput(summary="Plant bulbs."), dedup=False)
    elif kind == "heart.censors":
        await heart.add_censor(CensorInput(trigger_pattern="spray", reason="avoid"))
    elif kind == "document":
        result = await ingest_document_text(
            heart, job.settings, content=content, source_ref="garden", episode_id=str(episode.id)
        )
        assert result.get("inserted"), result
    else:
        summ = EpisodeSummarizer.__new__(EpisodeSummarizer)
        summ._settings, summ._heart, summ._embedder = job.settings, heart, None
        assert await summ._chunk_and_store_transcript(episode.id, job.agent, content)
    assert len(seen) == 2 and seen[0] == seen[1]

    async def check(missing):
        async with job.db.session() as s:
            rows = (
                await s.execute(
                    text(f"""SELECT embedding IS NULL, embedding_b IS NULL
                FROM {table} WHERE agent_id=:a"""),
                    {"a": job.agent},
                )
            ).all()
            assert rows and all(tuple(row) == (True, missing) for row in rows)

    await check(down)
    if down:
        monkeypatch.setattr(job.live, method, original)
        if table == "heart.episodes":
            async with job.db.session() as s:
                await s.execute(
                    text("UPDATE heart.episodes SET active=false,ended_at=now() WHERE agent_id=:a"), {"a": job.agent}
                )
                await s.commit()
            await heart.episodes.reembed_missing()
        elif table == "heart.facts":
            await heart.facts.reembed_missing()
        elif table == "brain.decisions":
            await brain.reembed_missing()
        else:
            await job.repair()
        await check(False)


@pytest.mark.postgres_only
async def test_return_reuses_only_unchanged_vectors_and_thresholds(change, calls):
    job = change
    await job.start(await probe(CHOICE, job.directory))
    await job.task
    await seed(job)
    limits = (await job.summary())["limits"] | {"prototype": 0.93}
    await job.confirm(1, limits)
    # Only three of the original rows had vectors in this fixture.
    await job.repair()
    other = CHOICE.model_copy(update={"model": "next"})
    await job.start(await probe(other, job.directory))
    await job.task
    assert (await job.summary())["resend"] == 3
    async with job.db.session() as s:
        await s.execute(text("UPDATE heart.censors SET reason='edited' WHERE agent_id=:a"), {"a": job.agent})
        await s.execute(text("INSERT INTO heart.facts(agent_id,content) VALUES(:a,'new')"), {"a": job.agent})
        await s.commit()
    assert (await job.summary())["resend"] == 5
    calls.clear()
    await job.go_back(2)
    await job.task
    state_now = await job.summary()
    assert state_now["generation"] == 3 and state_now["back"]["model"] == "next"
    assert not state_now["watching"] and state_now["limits"]["prototype"] == 0.93
    assert sum(len(d["input"]) for d in calls) == 5
    assert all(d["model"] == "short" for d in calls)


@pytest.mark.postgres_only
async def test_stopped_batch_cannot_write_on_reused_generation(change, monkeypatch):
    job = change
    await seed(job)
    monkeypatch.setattr(job, "resume", lambda: None)
    spec = await probe(CHOICE, job.directory)
    await job.start(spec)
    async with job.db.session() as s:
        attempt = (await state(s, job.agent)).started_at
    provider = Compatible(spec, job.directory)
    assert await job.batch("heart.facts", provider, 1, attempt)
    started = asyncio.Event()
    release = asyncio.Event()
    original = provider.embed_batch

    async def wait(inputs):
        started.set()
        await release.wait()
        return await original(inputs)

    monkeypatch.setattr(provider, "embed_batch", wait)
    prior = asyncio.create_task(job.batch("heart.procedures", provider, 1, attempt))
    await asyncio.wait_for(started.wait(), 2)
    await job.stop(attempt.isoformat())
    await job.start(spec.model_copy(update={"document_prefix": "new "}))
    with pytest.raises(Conflict):
        await job.stop(attempt.isoformat())
    release.set()
    with pytest.raises(Conflict):
        await prior
    assert (await job.summary())["built"] == 0


@pytest.mark.postgres_only
async def test_read_does_not_lock_and_late_statement_cannot_mix_columns(change):
    job = change
    await seed(job)
    async with job.db.session() as reader:
        await reader.execute(text("SET TRANSACTION READ ONLY"))
        old = await slot(reader, job.agent)
        await job.start(await probe(CHOICE, job.directory))
        await asyncio.wait_for(job.task, 10)
        query = "SELECT @vector FROM heart.facts WHERE agent_id=:a"
        assert not (await reader.execute(old.statement(query), {"a": job.agent})).all()
        live = await slot(reader, job.agent)
        assert await reader.scalar(live.statement(query), {"a": job.agent}) is not None


async def test_shortening_is_only_for_the_refused_text(monkeypatch):
    d = Directory(Settings(_env_file=None), None)
    d.profile = Profile(servers=[SERVER])
    choice = CHOICE.model_copy(update={"limit": 512})
    sent = []

    async def request(address, key, path, data):
        inputs = data["input"]
        if any(len(v) > 500 for v in inputs):
            raise compat.InputTooLong()
        sent.extend(inputs)
        return {"data": [{"index": i, "embedding": [float(len(v)), 1.0]} for i, v in enumerate(inputs)]}

    monkeypatch.setattr(compat, "request", request)
    provider = Compatible(await probe(choice, d), d)
    sent.clear()
    result = await provider.embed_batch(["abc", "x" * 2000, "y" * 490])
    assert sent == ["d: abc", "d: " + "x" * 383, "d: " + "y" * 490]
    assert [v[0] for v in result] == list(map(len, sent))


@pytest.mark.postgres_only
async def test_batch_recovers_after_short_outage_and_can_stop_during_request(change, monkeypatch):
    job = change
    await seed(job)
    spec = await probe(CHOICE, job.directory)
    request = compat.request
    attempts = 0
    waiting = asyncio.Event()

    async def intermittent(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError
        if attempts == 3:
            waiting.set()
            await asyncio.Event().wait()
        return await request(*args)

    monkeypatch.setattr(compat, "request", intermittent)
    monkeypatch.setattr("nous.brain.rebuild.RETRY_DELAYS", (0, 0, 0))
    await job.start(spec)
    await asyncio.wait_for(waiting.wait(), 3)
    status = await job.summary()
    assert status["built"] == 1
    task = job.task
    await asyncio.wait_for(job.stop(status["attempt"]), 3)
    assert task.cancelled()
    status = await job.summary()
    assert not status["pending"] and not status["error"] and status["generation"] == 0
    async with job.db.session() as s:
        assert (
            await s.scalar(text("SELECT embedding_built FROM brain.decisions WHERE agent_id=:a"), {"a": job.agent})
            is None
        )


@pytest.mark.postgres_only
async def test_owner_control_has_a_bounded_lock_wait(change):
    spec = await probe(CHOICE, change.directory)
    async with change.db.session() as s:
        await slot(s, change.agent, write=True)
        with pytest.raises(Conflict, match="Search is busy"):
            await asyncio.wait_for(change.start(spec), 4)
    assert not (await change.summary())["pending"]


@pytest.mark.postgres_only
async def test_return_after_source_edit_during_build_never_certifies_stale_vector(change, calls, monkeypatch):
    job = change
    spec = await probe(CHOICE, job.directory)
    await job.start(spec)
    await job.task
    await seed(job)
    await job.repair()
    with monkeypatch.context() as patch:
        patch.setattr(job, "resume", lambda: None)
        await job.start(spec.model_copy(update={"model": "second"}))
    async with job.db.session() as s:
        await s.execute(text("UPDATE heart.censors SET reason='edited' WHERE agent_id=:a"), {"a": job.agent})
        await s.commit()
    job.resume()
    await job.task
    async with job.db.session() as s:
        await s.execute(text("UPDATE heart.procedures SET name=name WHERE agent_id=:a"), {"a": job.agent})
        await s.commit()
    assert (await job.summary())["resend"] == 4
    calls.clear()
    await job.go_back(2)
    await job.task
    assert sum(len(d["input"]) for d in calls) == 4
    assert any("edited" in value for d in calls for value in d["input"])
    assert (await job.summary())["resend"] == 0


@pytest.mark.postgres_only
async def test_return_to_original_openai_uses_retained_vectors_and_original_settings(change, monkeypatch):
    from nous.brain.embeddings import EmbeddingProvider

    sent = []

    async def send(self, payload, **_):
        sent.append(payload)
        return {"data": [{"index": 0, "embedding": [1.0] * 1536}]}

    monkeypatch.setattr(EmbeddingProvider, "_send", send)
    settings = change.settings.model_copy(update={"openai_api_key": "invented", "embedding_model": "original"})
    directory = Directory(settings, change.db)
    await directory.load()
    job = Rebuild(directory)
    await job.load()
    try:
        heart = Heart(job.db, settings, job.live)
        await heart.learn(FactInput(content="Cobalt paint covers the metal gate."))
        await job.start(await probe(CHOICE, directory))
        await job.task
        status = await job.summary()
        assert status["back"]["legacy"] == "original" and status["resend"] == 0
        assert status["watching"]
        await job.go_back(1)
        await job.task
        assert not job.live.current.watching and job.live.documents is job.live.legacy
        assert len(sent) == 1
        await embed_query(job.live, "What color is the gate?")
        assert len(sent) == 2 and sent[-1]["model"] == "original"
    finally:
        await job.close()
        await job.live.close()


@pytest.mark.postgres_only
async def test_context_floors_follow_active_model_without_restart(change):
    from nous.brain.brain import Brain
    from nous.cognitive.context import ContextEngine

    brain = Brain(change.db, change.settings, change.live)
    engine = ContextEngine(brain, Heart(change.db, change.settings, change.live), change.settings)
    assert not engine._has_embeddings
    await change.start(await probe(CHOICE, change.directory))
    await change.task
    assert engine._has_embeddings


@pytest.mark.postgres_only
async def test_stale_read_uses_keywords_without_allowing_stale_writes(change, monkeypatch):
    from unittest.mock import AsyncMock

    from nous.brain.brain import Brain
    from nous.heart.search import hybrid_search

    await change.start(await probe(CHOICE, change.directory))
    await change.task
    await seed(change)
    old = await embed_query(change.live, "diagram")
    await change.start(await probe(CHOICE.model_copy(update={"model": "next"}), change.directory))
    await change.task
    monkeypatch.setattr("nous.heart.search._resolve_keyword_enabled", lambda: False)
    async with change.db.session() as s:
        hits = await hybrid_search(s, "heart.facts", old, "triangle", change.agent)
        assert len(hits) == 1
        with pytest.raises(EmbeddingUnavailableError):
            await slot(s, change.agent, old, write=True)
    monkeypatch.setattr("nous.brain.brain.embed_query", AsyncMock(return_value=old))
    brain = Brain(change.db, change.settings, change.live)
    decisions = await brain.query("diagram")
    assert [d.description for d in decisions] == ["A diagram"]


@pytest.mark.postgres_only
@pytest.mark.parametrize("kind", ["exemplar", "enumerative"])
async def test_live_backfills_use_the_confirmed_duplicate_threshold(change, monkeypatch, kind):
    from scripts import backfill_enumerative_facts, backfill_exemplar_facts

    await change.start(await probe(CHOICE, change.directory))
    await change.task
    limits = (await change.summary())["limits"] | {"fact_native_cosine_threshold": 0.81}
    await change.confirm(1, limits)
    original = change.settings.model_copy(update={"fact_native_cosine_threshold": 0.95, "anthropic_api_key": "fake"})
    script = backfill_exemplar_facts if kind == "exemplar" else backfill_enumerative_facts
    monkeypatch.setattr(script, "Settings", lambda: original)

    class Constructed(BaseException):
        pass

    def inspect(**kwargs):
        heart = Heart(**kwargs)
        threshold = heart.facts._settings.fact_native_cosine_threshold
        assert threshold == 0.81
        raise Constructed

    monkeypatch.setattr("nous.heart.heart.Heart", inspect)
    args = {"extraction_budget": 0} if kind == "enumerative" else {}
    with pytest.raises(Constructed):
        await script._run_backfill(
            agent_id=change.agent, since=None, max_episodes=0, density_threshold=None, dry_run=False, **args
        )


@pytest.mark.postgres_only
async def test_repair_continues_in_batches_until_interrupted(change, calls):
    await change.start(await probe(CHOICE, change.directory))
    await change.task
    async with change.db.session() as s:
        await s.execute(
            text("""INSERT INTO heart.procedures(agent_id,name)
                    SELECT :a, 'Procedure ' || i FROM generate_series(1,43) i"""),
            {"a": change.agent},
        )
        await s.commit()
    calls.clear()
    await change.repair(interrupted=lambda: bool(calls))
    assert [len(c["input"]) for c in calls] == [20]
    await change.repair()
    assert [len(c["input"]) for c in calls] == [20, 20, 3]


@pytest.mark.postgres_only
async def test_script_uses_managed_threshold_without_overwriting_cli_settings(change):
    from nous.brain.rebuild import load_for_script
    from tests.test_settings_store import _insert

    key = "fact_native_cosine_threshold"
    settings = change.settings.model_copy(update={"autonomy_settings_enabled": True, key: 0.95})
    try:
        await _insert(change.db, change.agent, key, 0.83, logged=0.83)
        live = await load_for_script(change.db, settings, change.agent)
        threshold = live.settings.fact_native_cosine_threshold
        assert threshold == 0.83
        assert settings.fact_native_cosine_threshold == 0.95
    finally:
        async with change.db.session() as s:
            for table in ("autonomy_settings", "autonomy_settings_log"):
                await s.execute(text(f"DELETE FROM nous_system.{table} WHERE agent_id=:a"), {"a": change.agent})
            await s.commit()
