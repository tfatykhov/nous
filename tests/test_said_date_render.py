"""Said-date rendering (``temporal_said_date_enabled``, read only with ``temporal_render_enabled``).

A fact with no date of its own (no event_date, valid_from or valid_to) shows the day its conversation was said,
``[said YYYY-MM-DD]`` from ``mentioned_at``, in recall_deep and in the pre-turn Relevant Facts section. A fact's own
date always wins, no ``mentioned_at`` means no tag, and the order does not change. Off, both texts are unchanged.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from conftest import MockEmbeddingProvider
from sqlalchemy import text

from nous.api.retrieval_pipeline import PipelineResult, PipelineStats
from nous.api.tools import _format_pipeline_text
from nous.config import Settings
from nous.heart.schemas import FactSummary
from nous.heart.temporal import format_said
from nous.runtime_config import RuntimeConfig

SAID = datetime(2026, 11, 3, 15, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_runtime_config():
    RuntimeConfig.reset()
    yield
    RuntimeConfig.reset()


def test_format_said_is_the_utc_day_and_empty_when_unknown():
    assert format_said(SAID) == "[said 2026-11-03]"
    assert format_said(SAID.isoformat()) == "[said 2026-11-03]"
    # 23:30 at UTC-5 is the next UTC day.
    assert format_said(datetime(2026, 11, 3, 23, 30, tzinfo=timezone(timedelta(hours=-5)))) == "[said 2026-11-04]"
    assert format_said(None) == "" and format_said("not a date") == ""


# ---------------------------------------------------------------------------
# recall_deep formatter
# ---------------------------------------------------------------------------


def _row(desc: str, rtype: str = "fact", **meta) -> PipelineResult:
    return PipelineResult(id=uuid4(), type=rtype, description=desc, score=0.5, source="heart", metadata=meta)


def _rows():
    return [
        _row("dated fact", event_date="2024-03-10", mentioned_at=SAID.isoformat()),
        _row("undated said fact", mentioned_at=SAID.isoformat()),
        _row("undated unknown fact"),
        _row("open end only", valid_to="2024-06-01", mentioned_at=SAID.isoformat()),
        _row("an episode", rtype="episode", mentioned_at=SAID.isoformat()),
    ]


def _desc_lines(txt: str) -> list[str]:
    return [ln.split(" (id:")[0] for ln in txt.splitlines() if ln[:1].isdigit()]


def test_recall_deep_off_is_byte_identical():
    rows = _rows()
    base = _format_pipeline_text(rows, PipelineStats(), ["all"], temporal_render=True)
    assert _format_pipeline_text(rows, PipelineStats(), ["all"], temporal_render=True, said_date=False) == base
    # The flag alone does nothing without temporal rendering.
    plain = _format_pipeline_text(rows, PipelineStats(), ["all"])
    assert _format_pipeline_text(rows, PipelineStats(), ["all"], said_date=True) == plain
    assert "[said" not in base + plain


def test_recall_deep_on_tags_only_undated_facts_with_a_said_time():
    rows = _rows()
    on = _desc_lines(_format_pipeline_text(rows, PipelineStats(), ["all"], temporal_render=True, said_date=True))
    off = _desc_lines(_format_pipeline_text(rows, PipelineStats(), ["all"], temporal_render=True))
    assert on == [
        "1. [fact] dated fact [2024-03-10]",
        "2. [fact] undated said fact [said 2026-11-03]",
        "3. [fact] undated unknown fact",
        "4. [fact] open end only",
        "5. [episode] an episode",
    ]
    # Same rows in the same order: only the one tag differs.
    assert [ln.replace(" [said 2026-11-03]", "") for ln in on] == off


def test_recall_deep_said_date_does_not_move_undated_rows():
    rows = [
        _row("late", event_date="2024-09-01"),
        _row("said", mentioned_at=SAID.isoformat()),
        _row("early", event_date="2024-01-01"),
    ]
    on = _desc_lines(_format_pipeline_text(rows, PipelineStats(), ["all"], temporal_render=True, said_date=True))
    assert [ln.split(". [fact] ")[1].split(" [")[0] for ln in on] == ["early", "said", "late"]


# ---------------------------------------------------------------------------
# pre-turn formatter
# ---------------------------------------------------------------------------


def _engine():
    from unittest.mock import AsyncMock, MagicMock

    from nous.cognitive.context import ContextEngine

    brain = AsyncMock()
    brain.embeddings = MagicMock()
    return ContextEngine(brain, AsyncMock(), Settings(_env_file=None, temporal_render_enabled=True), identity_prompt="")


def _fact(content: str, **dates) -> FactSummary:
    return FactSummary(
        id=uuid4(), content=content, category="concept", subject=None, confidence=1.0, active=True, **dates
    )


def _pre_facts():
    return [
        _fact("late dated", event_date=date(2024, 9, 1), mentioned_at=SAID),
        _fact("said only", mentioned_at=SAID),
        _fact("nothing known"),
        _fact("early dated", valid_from=date(2024, 1, 1), valid_to=date(2024, 1, 1), mentioned_at=SAID),
    ]


def test_preturn_off_is_byte_identical():
    engine, facts = _engine(), _pre_facts()
    assert engine._format_facts(facts, dated=True, said_date=False) == engine._format_facts(facts, dated=True)
    assert engine._format_facts(facts, said_date=True) == engine._format_facts(facts)
    assert "[said" not in engine._format_facts(facts, dated=True)


def test_preturn_on_tags_only_undated_facts_and_keeps_the_order():
    lines = _engine()._format_facts(_pre_facts(), dated=True, said_date=True).splitlines()
    assert lines == [
        "- early dated [2024-01-01] [confidence: 1.00]",
        "- said only [said 2026-11-03] [confidence: 1.00]",
        "- nothing known [confidence: 1.00]",
        "- late dated [2024-09-01] [confidence: 1.00]",
    ]


# ---------------------------------------------------------------------------
# The flag: Settings default, runtime override, compose line, doc row
# ---------------------------------------------------------------------------


def test_flag_defaults_off_and_has_a_compose_line_and_a_doc_row():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    assert Settings(_env_file=None).temporal_said_date_enabled is False
    name = "NOUS_TEMPORAL_SAID_DATE_ENABLED"
    assert f"- {name}=${{{name}:-false}}" in (root / "docker-compose.yml").read_text(encoding="utf-8")
    doc = (root / "docs" / "reference" / "environment-variables.md").read_text(encoding="utf-8")
    assert f"| `{name}` | `false` |" in doc


def test_runtime_override_beats_settings():
    rc = RuntimeConfig.get()
    on, off = Settings(_env_file=None, temporal_said_date_enabled=True), Settings(_env_file=None)
    assert (rc.get_said_date_enabled(off), rc.get_said_date_enabled(on)) == (False, True)
    rc._overrides["temporal_said_date_enabled"] = False
    assert rc.get_said_date_enabled(on) is False


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_override_row_is_loaded_and_a_non_bool_row_is_ignored(db):
    key = "temporal_said_date_enabled"
    async with db.session() as s:
        prior = (await s.execute(text("SELECT value FROM nous_system.config WHERE key = :k"), {"k": key})).first()
    try:
        for value, expected in ((True, True), ("yes", False)):
            async with db.session() as s:
                await RuntimeConfig.get().persist_to_db(s, key, value)
            RuntimeConfig.reset()
            async with db.session() as s:
                await RuntimeConfig.get().load_from_db(s)
            assert RuntimeConfig.get().get_said_date_enabled(Settings(_env_file=None)) is expected
    finally:
        async with db.session() as s:
            if prior is None:
                await s.execute(text("DELETE FROM nous_system.config WHERE key = :k"), {"k": key})
                await s.commit()
            else:
                await RuntimeConfig.get().persist_to_db(s, key, prior[0])


# ---------------------------------------------------------------------------
# Real path: facts stored in Postgres, read back through recall_deep and search_facts
# ---------------------------------------------------------------------------

WORD = "zebrafishtank"
FACTS = [
    # (content, event_date, mentioned_at)
    (f"The {WORD} heater was replaced.", date(2024, 3, 10), SAID),
    (f"The {WORD} holds sixty litres.", None, SAID),
    (f"The {WORD} sits in the hallway.", None, None),
]


async def _seed(db, agent: str, emb: MockEmbeddingProvider) -> None:
    async with db.session() as s:
        for content, event, said in FACTS:
            vec = "[" + ",".join(f"{x:.6f}" for x in await emb.embed(content)) + "]"
            await s.execute(
                text(
                    "INSERT INTO heart.facts (id, agent_id, content, category, subject, source, event_date, "
                    "mentioned_at, embedding, active) "
                    "VALUES (:id, :a, :c, 'technical', 'tank', 'user_direct', :ev, :m, CAST(:v AS vector), true)"
                ),
                {"id": uuid4(), "a": agent, "c": content, "ev": event, "m": said, "v": vec},
            )
        await s.commit()


async def _clear(db, agent: str) -> None:
    async with db.session() as s:
        await s.execute(text("DELETE FROM heart.facts WHERE agent_id = :a"), {"a": agent})
        await s.commit()


def _settings(agent: str, said: bool) -> Settings:
    return Settings(
        _env_file=None,
        temporal_render_enabled=True,
        temporal_said_date_enabled=said,
        cross_encoder_enabled=False,
        query_expansion_enabled=False,
    ).model_copy(update={"agent_id": agent})


def _line_of(txt: str, needle: str) -> str:
    return next(ln for ln in txt.splitlines() if needle in ln)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_recall_deep_on_stored_facts(db):
    import nous.api.tools as tools_mod
    from nous.brain.brain import Brain
    from nous.heart import Heart

    agent, emb = f"test-said-{uuid4().hex[:8]}", MockEmbeddingProvider()
    await _seed(db, agent, emb)
    texts = {}
    try:
        for said in (False, True):
            settings = _settings(agent, said)
            heart = Heart(db, settings, embedding_provider=emb)
            brain = Brain(database=db, settings=settings, embedding_provider=emb)
            try:
                tools = tools_mod.create_nous_tools(brain=brain, heart=heart, settings=settings)
                texts[said] = (await tools["recall_deep"](query=WORD, limit=10, memory_types=["fact"]))["content"][0][
                    "text"
                ]
            finally:
                await heart.close()
                await brain.close()
    finally:
        await _clear(db, agent)
    off, on = texts[False], texts[True]
    assert "[said" not in off
    assert "heater was replaced. [2024-03-10]" in _line_of(on, "heater")
    assert "[said" not in _line_of(on, "heater")
    assert "sixty litres. [said 2026-11-03]" in _line_of(on, "sixty litres")
    assert "[said" not in _line_of(on, "hallway")
    assert on.replace(" [said 2026-11-03]", "") == off


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_search_facts_carries_mentioned_at_into_the_preturn_text(db):
    from nous.heart import Heart

    agent, emb = f"test-said-{uuid4().hex[:8]}", MockEmbeddingProvider()
    await _seed(db, agent, emb)
    settings = _settings(agent, True)
    heart = Heart(db, settings, embedding_provider=emb)
    try:
        facts = await heart.search_facts(WORD, limit=10)
    finally:
        await heart.close()
        await _clear(db, agent)
    assert len(facts) == 3
    txt = _engine()._format_facts(facts, dated=True, said_date=True)
    assert "sixty litres. [said 2026-11-03]" in _line_of(txt, "sixty litres")
    assert "[2024-03-10]" in _line_of(txt, "heater") and "[said" not in _line_of(txt, "heater")
    assert "[said" not in _line_of(txt, "hallway")


@pytest.mark.parametrize("said", [False, True])
async def test_build_passes_the_flag_to_relevant_facts(said):
    from nous.cognitive.schemas import FrameSelection

    engine = _engine()
    engine._settings = Settings(_env_file=None, temporal_render_enabled=True, temporal_said_date_enabled=said)
    heart = engine._heart
    heart.search_facts.return_value = [_fact("the tank holds sixty litres", mentioned_at=SAID)]
    heart.list_censors.return_value = []
    heart.list_facts_by_category.return_value = []
    heart.get_working_memory.return_value = None
    heart.search_episodes.return_value = []
    heart.list_episodes.return_value = []
    heart.list_procedures.return_value = ([], 0)
    engine._brain.query.return_value = []
    frame = FrameSelection(
        frame_id="question", frame_name="Question", description="test", confidence=0.9, match_method="pattern"
    )
    result = await engine.build(agent_id="a", session_id="s", input_text="how big is the tank?", frame=frame)
    facts = next(s for s in result.sections if s.label == "Relevant Facts").content
    assert ("sixty litres [said 2026-11-03]" in facts) is said


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_post_admin_said_date_applies_to_the_next_render_and_is_stored(db, tmp_path):
    import hashlib
    from types import SimpleNamespace

    import httpx

    from nous.api.rest import create_app

    secret = "said-date-owner-secret"

    settings = Settings(
        _env_file=None,
        workspace_dir=str(tmp_path),
        owner_route_secret_sha256=hashlib.sha256(secret.encode()).hexdigest(),
    )
    ns = SimpleNamespace
    app = create_app(ns(), ns(), ns(schedules=None), ns(), db, settings, heartbeat_runner=ns(finding_store=None))
    key = "temporal_said_date_enabled"
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://nous") as client:
            read = (await client.get("/admin/said-date")).json()
            assert read == {"enabled": False, "render_enabled": False, "settings_page": False}
            bad = await client.post(
                "/admin/said-date", json={"enabled": "yes"}, headers={"X-Nous-Owner-Secret": secret}
            )
            assert bad.status_code == 400
            ok = await client.post("/admin/said-date", json={"enabled": True}, headers={"X-Nous-Owner-Secret": secret})
            assert ok.json() == {"enabled": True, "persisted": True, "render_enabled": False, "settings_page": False}
            read = (await client.get("/admin/said-date")).json()
            assert read == {"enabled": True, "render_enabled": False, "settings_page": False}
        async with db.session() as s:
            row = (await s.execute(text("SELECT value FROM nous_system.config WHERE key = :k"), {"k": key})).first()
        assert row is not None and row[0] is True
        # The next pre-turn render reads it, with the env value still off.
        engine = _engine()
        line = engine._format_facts(
            [_fact("the tank holds sixty litres", mentioned_at=SAID)],
            dated=True,
            said_date=RuntimeConfig.get().get_said_date_enabled(engine._settings),
        )
        assert "[said 2026-11-03]" in line
    finally:
        async with db.session() as s:
            await s.execute(text("DELETE FROM nous_system.config WHERE key = :k"), {"k": key})
            await s.commit()


@pytest.mark.asyncio
async def test_post_says_when_the_change_was_not_stored(tmp_path):
    import hashlib
    from types import SimpleNamespace

    import httpx

    from nous.api.rest import create_app

    class _DownDatabase:
        def session(self):
            raise RuntimeError("database down")

    secret = "said-date-owner-secret"
    settings = Settings(
        _env_file=None,
        workspace_dir=str(tmp_path),
        temporal_render_enabled=True,
        owner_route_secret_sha256=hashlib.sha256(secret.encode()).hexdigest(),
    )
    ns = SimpleNamespace
    app = create_app(
        ns(), ns(), ns(schedules=None), ns(), _DownDatabase(), settings, heartbeat_runner=ns(finding_store=None)
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        ok = await client.post("/admin/said-date", json={"enabled": True}, headers={"X-Nous-Owner-Secret": secret})
    assert ok.status_code == 200
    assert ok.json() == {"enabled": True, "persisted": False, "render_enabled": True, "settings_page": False}
    assert RuntimeConfig.get().get_said_date_enabled(settings) is True  # the live change applied


@pytest.mark.asyncio
async def test_overlapping_posts_leave_the_live_and_stored_values_equal(tmp_path, monkeypatch):
    import asyncio
    import contextlib
    import hashlib
    from types import SimpleNamespace

    import httpx

    from nous.api.rest import create_app

    class _Database:
        @contextlib.asynccontextmanager
        async def session(self):
            yield None

    stored: list[bool] = []
    first_started = asyncio.Event()

    async def slow_first_persist(self, session, key, value):
        if not stored and not first_started.is_set():
            first_started.set()
            await asyncio.sleep(0.2)  # the first change's write finishes last without the lock
        stored.append(value)

    monkeypatch.setattr(RuntimeConfig, "persist_to_db", slow_first_persist)
    secret = "said-date-owner-secret"
    settings = Settings(
        _env_file=None,
        workspace_dir=str(tmp_path),
        owner_route_secret_sha256=hashlib.sha256(secret.encode()).hexdigest(),
    )
    ns = SimpleNamespace
    app = create_app(
        ns(), ns(), ns(schedules=None), ns(), _Database(), settings, heartbeat_runner=ns(finding_store=None)
    )
    headers = {"X-Nous-Owner-Secret": secret}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://nous") as client:
        first = asyncio.create_task(client.post("/admin/said-date", json={"enabled": True}, headers=headers))
        await first_started.wait()
        second = await client.post("/admin/said-date", json={"enabled": False}, headers=headers)
        await first
    assert second.json()["enabled"] is False
    assert stored[-1] == RuntimeConfig.get().get_said_date_enabled(settings) is False
