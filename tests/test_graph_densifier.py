"""Tests for F040 — GraphDensifier orphan backfill engine."""
import pytest
import pytest_asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.graph_densifier import (
    GraphDensifier,
    _ENTITY_CONFIG,
    _get_relation,
    _get_threshold,
)
from nous.brain.graph_linker import GraphLinker
from nous.config import Settings


# ---------------------------------------------------------------------------
# Unit tests (no DB required)
# ---------------------------------------------------------------------------


class TestEntityConfig:
    def test_all_types_present(self):
        # F070 (2026-05-25): 'chunk' added for chunk-aware sleep consolidation.
        assert set(_ENTITY_CONFIG.keys()) == {"fact", "decision", "episode", "procedure", "chunk"}

    def test_fact_config(self):
        table, type_name, content_col, extra = _ENTITY_CONFIG["fact"]
        assert table == "heart.facts"
        assert type_name == "fact"
        assert content_col == "t.content"
        assert "t.active" in extra

    def test_episode_uses_structured_summary_with_fallback(self):
        """F058: F040 was filtering out 100% of stuck-open episodes
        because structured_summary was NULL (set only by
        episode_summarizer on episode_ended). The COALESCE fallback
        unblocks them; the IS NOT NULL filter is dropped so episodes
        with only the plain `summary` field are now F040-eligible."""
        _, _, content_col, extra = _ENTITY_CONFIG["episode"]
        # Both structured_summary AND plain summary must appear in the
        # content extractor (COALESCE fallback)
        assert "structured_summary" in content_col
        assert "COALESCE" in content_col
        assert "t.summary" in content_col
        assert "t." in content_col
        # Active filter still required
        assert "t.active = true" in extra
        # The IS NOT NULL filter MUST be gone (that was the bug)
        assert "structured_summary IS NOT NULL" not in extra, (
            "F058 dropped the structured_summary filter; if it's back, "
            "F040 will silently exclude stuck-open episodes again "
            "(76/76 prod orphans had this problem pre-F058)."
        )

    def test_decision_no_tags_filter(self):
        """Decision config must NOT reference tags column."""
        _, _, content_col, extra = _ENTITY_CONFIG["decision"]
        assert "tags" not in content_col
        assert "tags" not in extra


class TestEpisodeOrphanEligibility:
    """2026-07-12: closed episodes (active=false, ended_at set) must be
    orphan-eligible so F040 can heal the layer F053 wrongly pruned;
    trivial discards and abandoned episodes must stay excluded."""

    def test_entity_config_episode_uses_liveness_predicate(self):
        _, _, _, extra_where = _ENTITY_CONFIG["episode"]
        assert "ended_at IS NOT NULL" in extra_where
        assert "IS DISTINCT FROM 'abandoned'" in extra_where
        assert extra_where.count("t.active = true") == 1

    def test_entity_config_fact_and_procedure_unchanged(self):
        assert _ENTITY_CONFIG["fact"][3] == "t.active = true"
        procedure_where = _ENTITY_CONFIG["procedure"][3]
        assert procedure_where.startswith("t.active = true")
        assert "t.kind IS DISTINCT FROM 'job_lesson'" in procedure_where


class TestGetRelation:
    def test_fact_fact(self):
        assert _get_relation("fact", "fact") == "related_to"

    def test_fact_decision(self):
        assert _get_relation("fact", "decision") == "evidence_for"

    def test_decision_episode(self):
        assert _get_relation("decision", "episode") == "discussed_in"

    def test_unknown_pair_defaults(self):
        assert _get_relation("unknown", "other") == "related_to"


class TestGetThreshold:
    def test_fact_fact_threshold(self):
        s = Settings()
        assert _get_threshold(s, "fact", "fact") == s.graph_threshold_fact_fact

    def test_procedure_any(self):
        s = Settings()
        assert _get_threshold(s, "procedure", "fact") == s.graph_threshold_procedure_any
        assert _get_threshold(s, "procedure", "decision") == s.graph_threshold_procedure_any

    def test_symmetric(self):
        s = Settings()
        assert _get_threshold(s, "fact", "decision") == _get_threshold(s, "decision", "fact")


# ---------------------------------------------------------------------------
# Integration tests (require Postgres)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def _fix_stale_relation_constraint(db):
    """Drop the stale inline relation check if it exists."""
    async with db.engine.begin() as conn:
        await conn.execute(text(
            "ALTER TABLE brain.graph_edges "
            "DROP CONSTRAINT IF EXISTS graph_edges_relation_check"
        ))


@pytest_asyncio.fixture
async def densifier(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """GraphDensifier with mock embeddings."""
    agent_id = f"test-densifier-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)
    yield d


async def _insert_fact(session: AsyncSession, agent_id: str, content: str, embedding: list[float]) -> str:
    """Insert a test fact and return its ID."""
    fact_id = uuid4()
    embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
    await session.execute(text("""
        INSERT INTO heart.facts (id, agent_id, content, active, embedding)
        VALUES (:id, :agent_id, :content, true, CAST(:embedding AS vector))
    """), {
        "id": fact_id,
        "agent_id": agent_id,
        "content": content,
        "embedding": embedding_str,
    })
    return fact_id


async def _insert_decision(session: AsyncSession, agent_id: str, description: str, embedding: list[float]) -> str:
    """Insert a test decision and return its ID."""
    dec_id = uuid4()
    embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
    await session.execute(text("""
        INSERT INTO brain.decisions (id, agent_id, description, confidence, category, stakes, embedding)
        VALUES (:id, :agent_id, :description, 0.8, 'architecture', 'low', CAST(:embedding AS vector))
    """), {
        "id": dec_id,
        "agent_id": agent_id,
        "description": description,
        "embedding": embedding_str,
    })
    return dec_id


async def _insert_episode(session: AsyncSession, agent_id: str, summary: str) -> str:
    """F070 test helper: insert an episode and return its ID."""
    ep_id = uuid4()
    await session.execute(text("""
        INSERT INTO heart.episodes (id, agent_id, summary, active, started_at)
        VALUES (:id, :agent_id, :summary, true, NOW())
    """), {
        "id": ep_id, "agent_id": agent_id, "summary": summary,
    })
    return ep_id


async def _insert_chunk(
    session: AsyncSession, agent_id: str,
    episode_id, chunk_index: int, content: str,
    embedding: list[float] | None,
) -> str:
    """F070 test helper: insert an episode_chunks row and return its ID.

    Pass ``embedding=None`` to model the real-world case where embed
    generation failed (column is nullable).
    """
    chunk_id = uuid4()
    if embedding is None:
        await session.execute(text("""
            INSERT INTO heart.episode_chunks
                (id, agent_id, episode_id, chunk_index, content, embedding)
            VALUES
                (:id, :agent_id, :ep_id, :idx, :content, NULL)
        """), {
            "id": chunk_id, "agent_id": agent_id, "ep_id": episode_id,
            "idx": chunk_index, "content": content,
        })
    else:
        embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
        await session.execute(text("""
            INSERT INTO heart.episode_chunks
                (id, agent_id, episode_id, chunk_index, content, embedding)
            VALUES
                (:id, :agent_id, :ep_id, :idx, :content, CAST(:embedding AS vector))
        """), {
            "id": chunk_id, "agent_id": agent_id, "ep_id": episode_id,
            "idx": chunk_index, "content": content, "embedding": embedding_str,
        })
    return chunk_id


async def _insert_fact_with_episode(
    session: AsyncSession, agent_id: str,
    content: str, embedding: list[float], source_episode_id,
    *, active: bool = True,
) -> str:
    """F070 test helper: insert a fact with source_episode_id set."""
    fact_id = uuid4()
    embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
    await session.execute(text("""
        INSERT INTO heart.facts
            (id, agent_id, content, active, embedding, source_episode_id)
        VALUES (:id, :agent_id, :content, :active, CAST(:emb AS vector), :ep_id)
    """), {
        "id": fact_id, "agent_id": agent_id, "content": content,
        "active": active,
        "emb": embedding_str, "ep_id": source_episode_id,
    })
    return fact_id


async def _insert_edge(session: AsyncSession, agent_id: str, source_id, target_id, source_type: str, target_type: str) -> None:
    """Insert a graph edge."""
    await session.execute(text("""
        INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type, target_type, relation, weight, auto_linked)
        VALUES (:agent_id, :source_id, :target_id, :source_type, :target_type, 'related_to', 1.0, true)
    """), {
        "agent_id": agent_id,
        "source_id": source_id,
        "target_id": target_id,
        "source_type": source_type,
        "target_type": target_type,
    })


async def _insert_dated_fact(
    session: AsyncSession, agent_id: str, content: str,
    embedding: list[float], event_date, source_episode_id,
) -> str:
    """Insert an active fact with embedding + event_date + source_episode_id."""
    fact_id = uuid4()
    embedding_str = "[" + ",".join(str(float(v)) for v in embedding) + "]"
    await session.execute(text("""
        INSERT INTO heart.facts
            (id, agent_id, content, active, embedding, event_date, source_episode_id)
        VALUES (:id, :agent_id, :content, true, CAST(:emb AS vector), :ed, :ep_id)
    """), {
        "id": fact_id, "agent_id": agent_id, "content": content,
        "emb": embedding_str, "ed": event_date, "ep_id": source_episode_id,
    })
    return fact_id


async def _insert_lifecycle_episode(
    session: AsyncSession, agent_id: str, summary: str,
    *, active: bool, ended_at, outcome: str | None,
    embedding: list[float] | None = None,
    session_id: str | None = None,
    started_at=None,
) -> str:
    """2026-07-12 F053 helper: insert an episode with explicit lifecycle
    state (active/ended_at/outcome) and optional embedding.

    ``session_id``/``started_at`` (2026-07-28) let a caller pin the
    episode→decision correlation window that replaced heart.episode_decisions;
    ``started_at`` defaults to NOW() as before.
    """
    ep_id = uuid4()
    emb_sql = "CAST(:emb AS vector)" if embedding is not None else "NULL"
    started_sql = ":st" if started_at is not None else "NOW()"
    params = {
        "id": ep_id, "agent_id": agent_id, "summary": summary,
        "act": active, "en": ended_at, "oc": outcome, "sid": session_id,
    }
    if started_at is not None:
        params["st"] = started_at
    if embedding is not None:
        params["emb"] = "[" + ",".join(str(float(v)) for v in embedding) + "]"
    await session.execute(text(f"""
        INSERT INTO heart.episodes
            (id, agent_id, summary, active, started_at, ended_at, outcome,
             embedding, session_id)
        VALUES (:id, :agent_id, :summary, :act, {started_sql}, :en, :oc,
                {emb_sql}, :sid)
    """), params)
    return ep_id


def _vec(*head: float) -> list[float]:
    """1536-dim test embedding: the given head, zero-padded."""
    return list(head) + [0.0] * (1536 - len(head))


@pytest.mark.postgres_only
async def test_happened_before_relatedness_gate(densifier, db, settings):
    """F075 (2026-06-13): a happened_before edge links two same-episode dated
    facts only when they are semantically related — date order alone must not
    chain an unrelated co-episode event (the 0.27-precision residual)."""
    from datetime import date

    settings.happened_before_relatedness_threshold = 0.45
    agent = densifier._agent_id
    async with db.session() as s:
        ep_rel = await _insert_episode(s, agent, "related events")
        ep_unrel = await _insert_episode(s, agent, "unrelated events")
        # related pair: near-identical embeddings (cosine ~1.0 >= 0.45 -> link)
        await _insert_dated_fact(s, agent, "A", _vec(1.0), date(2024, 1, 1), ep_rel)
        await _insert_dated_fact(s, agent, "B", _vec(1.0, 0.01), date(2024, 1, 2), ep_rel)
        # unrelated pair: orthogonal embeddings (cosine ~0 < 0.45 -> no link)
        await _insert_dated_fact(s, agent, "X", _vec(1.0), date(2024, 1, 1), ep_unrel)
        await _insert_dated_fact(s, agent, "Y", _vec(0.0, 1.0), date(2024, 1, 2), ep_unrel)
        await s.commit()

    n = await densifier._build_happened_before_edges()
    assert n == 1, "only the related same-episode pair should link"
    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT 1 FROM brain.graph_edges WHERE agent_id = :a "
            "AND relation = 'happened_before'"
        ), {"a": agent})).all()
    assert len(rows) == 1


@pytest.mark.postgres_only
async def test_happened_before_gate_disabled_at_zero(densifier, db, settings):
    """threshold 0 disables the gate: unrelated dated facts still chain
    (pre-fix date-order-only behaviour preserved)."""
    from datetime import date

    settings.happened_before_relatedness_threshold = 0.0
    agent = densifier._agent_id
    async with db.session() as s:
        ep = await _insert_episode(s, agent, "unrelated but dated")
        await _insert_dated_fact(s, agent, "X", _vec(1.0), date(2024, 1, 1), ep)
        await _insert_dated_fact(s, agent, "Y", _vec(0.0, 1.0), date(2024, 1, 2), ep)
        await s.commit()

    n = await densifier._build_happened_before_edges()
    assert n == 1, "gate disabled -> unrelated pair still links on date order"


@pytest.mark.postgres_only
async def test_find_orphans_episode_liveness(db, settings, mock_embeddings):
    """2026-07-12: a closed edge-less episode IS an orphan; a trivial
    discard and an abandoned episode (prod shape: ended_at SET per F060.2)
    are NOT — they're genuinely deleted."""
    from datetime import UTC, datetime

    agent_id = f"f040-ep-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as s:
        ep_closed = await _insert_lifecycle_episode(
            s, agent_id, "closed episode", active=False, ended_at=now,
            outcome="success",
        )
        ep_trivial = await _insert_lifecycle_episode(
            s, agent_id, "trivial discard", active=False, ended_at=None,
            outcome=None,
        )
        ep_abandoned = await _insert_lifecycle_episode(
            s, agent_id, "abandoned mark", active=False, ended_at=now,
            outcome="abandoned",
        )
        await s.commit()

    async with db.session() as s:
        orphans = await densifier.find_orphans(
            "episode", 50, s, require_embedding=False,
        )
    orphan_ids = {oid for oid, _ in orphans}
    assert ep_closed in orphan_ids
    assert ep_trivial not in orphan_ids
    assert ep_abandoned not in orphan_ids


@pytest.mark.postgres_only
async def test_same_type_backfill_links_orphan_to_closed_episode(
    db, settings, mock_embeddings,
):
    """2026-07-12 Task 4: two closed episodes with identical stored
    embeddings and no edges — backfilling must link them episode↔episode
    even though both have active=false (closed lifecycle state). Before
    the carve-out, hybrid_search's `AND t.active = true` excluded the
    closed candidate (the orphan itself is found thanks to the Task-3
    liveness extra_where)."""
    from datetime import UTC, datetime

    agent_id = f"f040-tgt-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    settings.ce_backfill_enabled = False
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    emb = _vec(1.0, 0.5, 0.25)
    async with db.session() as s:
        for _ in range(2):
            await _insert_lifecycle_episode(
                s, agent_id, "deploying the nous agent to production",
                active=False, ended_at=now, outcome="success", embedding=emb,
            )
        await s.commit()

    created = await densifier.backfill_orphan_episodes(max_count=5)
    assert created >= 1, (
        "orphan closed episode must link to the other closed episode"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_returns_unlinked(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """find_orphans returns facts that have no graph edges."""
    agent_id = f"test-orphan-find-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("test fact content")
        fact_id = await _insert_fact(session, agent_id, "test orphan fact", emb)
        await session.commit()

    async with db.session() as session:
        orphans = await densifier.find_orphans("fact", 10, session)
        orphan_ids = [oid for oid, _ in orphans]
        assert fact_id in orphan_ids


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_excludes_linked(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """Already-linked nodes must NOT appear in orphan results."""
    agent_id = f"test-orphan-excl-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as session:
        emb1 = await mock_embeddings.embed("linked fact A")
        emb2 = await mock_embeddings.embed("linked fact B")
        fact_a = await _insert_fact(session, agent_id, "linked fact A", emb1)
        fact_b = await _insert_fact(session, agent_id, "linked fact B", emb2)
        await _insert_edge(session, agent_id, fact_a, fact_b, "fact", "fact")
        await session.commit()

    async with db.session() as session:
        orphans = await densifier.find_orphans("fact", 100, session)
        orphan_ids = [oid for oid, _ in orphans]
        assert fact_a not in orphan_ids
        assert fact_b not in orphan_ids


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_a_link_to_its_conversation_does_not_hide_a_fact_from_the_backfill(db, settings, mock_embeddings):
    """Every fact has a deterministic extracted_from edge. It must not stop sleep from linking the fact, or the
    conversation, to similar ones; an extracted_from edge made by similarity still counts as a link."""
    from datetime import UTC, datetime

    agent_id = f"test-orphan-origin-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)
    async with db.session() as session:
        fact = await _insert_fact(session, agent_id, "a fact", await mock_embeddings.embed("a fact"))
        similar = await _insert_fact(session, agent_id, "another", await mock_embeddings.embed("another"))
        episode = await _insert_lifecycle_episode(
            session, agent_id, "its conversation", active=False, ended_at=datetime.now(UTC), outcome="success"
        )
        assert len(await linker.link_episode_deterministic(episode, [], [fact], session)) == 1
        other = await _insert_lifecycle_episode(
            session, agent_id, "another one", active=False, ended_at=datetime.now(UTC), outcome="success"
        )
        await session.execute(
            text(
                "INSERT INTO brain.graph_edges (source_id, target_id, source_type, target_type, agent_id, relation, "
                "weight, auto_linked, extraction_method) "
                "VALUES (:f, :e, 'fact', 'episode', :a, 'extracted_from', 0.4, true, 'inferred')"
            ),
            {"f": similar, "e": other, "a": agent_id},
        )
        await session.commit()

    async with db.session() as session:
        facts = {i for i, _ in await densifier.find_orphans("fact", 10, session)}
        episodes = {i for i, _ in await densifier.find_orphans("episode", 10, session, require_embedding=False)}
    assert facts == {fact} and episodes == {episode}


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_ignores_comention_edges(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """F076 (codex P2-C): a fact whose ONLY edge is co_mention must still be an orphan.

    co_mention links fact<->fact on a shared entity but gives no cross-type
    (fact->decision/episode) connectivity; counting it would permanently skip the
    fact from later F040 backfill cycles. A NON-co_mention edge still masks (control)."""
    agent_id = f"test-orphan-cm-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("cm")
        cm_a = await _insert_fact(session, agent_id, "co_mention only fact A", emb)
        cm_b = await _insert_fact(session, agent_id, "co_mention only fact B", emb)
        await session.execute(text(
            "INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type, "
            "target_type, relation, weight, auto_linked, extraction_method) "
            "VALUES (:a, :s, :t, 'fact', 'fact', 'related_to', 0.9, true, 'co_mention')"
        ), {"a": agent_id, "s": cm_a, "t": cm_b})
        # control: a fact linked by a non-co_mention (NULL extraction_method) edge
        cos_a = await _insert_fact(session, agent_id, "cosine-linked fact A", emb)
        cos_b = await _insert_fact(session, agent_id, "cosine-linked fact B", emb)
        await _insert_edge(session, agent_id, cos_a, cos_b, "fact", "fact")
        await session.commit()

    async with db.session() as session:
        orphan_ids = [oid for oid, _ in await densifier.find_orphans("fact", 100, session)]
    assert cm_a in orphan_ids and cm_b in orphan_ids   # co_mention does NOT mask
    assert cos_a not in orphan_ids and cos_b not in orphan_ids  # control still masks


async def test_find_orphans_ignores_supersedes_edges(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """2026-06-13 audit: a replacement fact whose ONLY edge is supersedes must
    still be an orphan. supersedes is lineage, not traversable connectivity
    (_neighbors + spreading both skip it), so if it masked orphan status the
    F040 backfill would never densify the replacement and it would stay
    graph-isolated. A non-supersedes edge still masks (control)."""
    agent_id = f"test-orphan-sup-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("sup")
        # new (replacement, active) supersedes old (superseded) — new's only edge.
        new_fact = await _insert_fact(session, agent_id, "replacement fact new", emb)
        old_fact = await _insert_fact(session, agent_id, "superseded fact old", emb)
        await session.execute(text(
            "INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type, "
            "target_type, relation, weight, auto_linked, extraction_method) "
            "VALUES (:a, :s, :t, 'fact', 'fact', 'supersedes', 1.0, true, 'deterministic')"
        ), {"a": agent_id, "s": new_fact, "t": old_fact})
        # control: a fact linked by a non-supersedes edge still masks.
        cos_a = await _insert_fact(session, agent_id, "cosine-linked fact A2", emb)
        cos_b = await _insert_fact(session, agent_id, "cosine-linked fact B2", emb)
        await _insert_edge(session, agent_id, cos_a, cos_b, "fact", "fact")
        await session.commit()

    async with db.session() as session:
        orphan_ids = [oid for oid, _ in await densifier.find_orphans("fact", 100, session)]
    assert new_fact in orphan_ids   # supersedes does NOT mask the replacement
    assert cos_a not in orphan_ids and cos_b not in orphan_ids  # control still masks


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_ignores_co_occurred_and_contradicts(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """2b: co_occurred / contradicts / happened_before are not associative
    connectivity for densification — a fact whose only edge is one of them must
    still be an orphan (else F040 never densifies it)."""
    agent_id = f"test-orphan-2b-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("co")
        f_cooc = await _insert_fact(session, agent_id, "co-occurred only fact here", emb)
        f_other = await _insert_fact(session, agent_id, "co-occurred partner fact here", emb)
        await session.execute(text(
            "INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type, "
            "target_type, relation, weight, auto_linked, extraction_method) "
            "VALUES (:a, :s, :t, 'fact', 'fact', 'co_occurred', 1.0, true, 'co_occurrence')"
        ), {"a": agent_id, "s": f_cooc, "t": f_other})
        # control
        cos_a = await _insert_fact(session, agent_id, "cosine masked fact A3", emb)
        cos_b = await _insert_fact(session, agent_id, "cosine masked fact B3", emb)
        await _insert_edge(session, agent_id, cos_a, cos_b, "fact", "fact")
        await session.commit()

    async with db.session() as session:
        orphan_ids = [oid for oid, _ in await densifier.find_orphans("fact", 100, session)]
    assert f_cooc in orphan_ids   # co_occurred does NOT mask
    assert cos_a not in orphan_ids  # control still masks


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_comention_skips_pair_with_contradicts_edge(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """F076 (codex P2-D): build_comention_edges must NOT add a related_to edge over a
    pair that already has a contradicts edge — adjacency-boost/spreading filter only
    `relation != 'contradicts'`, so that would let contradictory facts reinforce."""
    agent_id = f"test-cm-contra-{uuid4().hex[:8]}"
    s = settings.model_copy(update={"comention_linking_enabled": True})
    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("x")
        a = await _insert_fact(session, agent_id, "Dara Velen leads Project Helios.", emb)
        b = await _insert_fact(session, agent_id, "Dara Velen never touched Project Helios.", emb)
        await session.execute(text(
            "INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type, "
            "target_type, relation, weight, auto_linked) "
            "VALUES (:a, :s, :t, 'fact', 'fact', 'contradicts', 1.0, true)"
        ), {"a": agent_id, "s": a, "t": b})
        await session.commit()

    n = await densifier.build_comention_edges()

    async with db.session() as session:
        cm = (await session.execute(text(
            "SELECT count(*) FROM brain.graph_edges WHERE agent_id=:a AND extraction_method='co_mention'"
        ), {"a": agent_id})).scalar()
    assert n == 0 and cm == 0, "co_mention must skip a pair already joined by contradicts"


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_comention_links_clean_shared_entity_pair(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """Positive control: the P2-D 'skip any prior fact-fact edge' change must NOT break
    the happy path — a shared-entity pair with no prior edge still gets exactly 1 edge."""
    agent_id = f"test-cm-clean-{uuid4().hex[:8]}"
    s = settings.model_copy(update={"comention_linking_enabled": True})
    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("x")
        await _insert_fact(session, agent_id, "Dara Velen leads Project Helios.", emb)
        await _insert_fact(session, agent_id, "Dara Velen studied at the Halvorsen Institute.", emb)
        await session.commit()

    n = await densifier.build_comention_edges()
    async with db.session() as session:
        cm = (await session.execute(text(
            "SELECT count(*) FROM brain.graph_edges WHERE agent_id=:a AND extraction_method='co_mention'"
        ), {"a": agent_id})).scalar()
    assert n == 1 and cm == 1


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_build_comention_dry_run_previews_without_writing(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """F076 backfill: dry_run returns the would-build count and writes nothing; a real
    run then inserts exactly that many."""
    agent_id = f"test-cm-dry-{uuid4().hex[:8]}"
    s = settings.model_copy(update={"comention_linking_enabled": True})
    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        emb = await mock_embeddings.embed("x")
        await _insert_fact(session, agent_id, "Dara Velen leads Project Helios.", emb)
        await _insert_fact(session, agent_id, "Dara Velen studied at the Halvorsen Institute.", emb)
        await session.commit()

    would = await densifier.build_comention_edges(dry_run=True)
    async with db.session() as session:
        after_dry = (await session.execute(text(
            "SELECT count(*) FROM brain.graph_edges WHERE agent_id=:a AND extraction_method='co_mention'"
        ), {"a": agent_id})).scalar()
    assert would == 1 and after_dry == 0  # previewed, nothing written

    built = await densifier.build_comention_edges()
    assert built == would


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_episode_with_only_plain_summary_is_returned(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F058 regression: episodes with NULL structured_summary but a
    populated `summary` field MUST be returned by find_orphans.

    Pre-F058 the entity-config filter was
    ``t.active = true AND t.structured_summary IS NOT NULL`` which
    silently excluded 100% of stuck-open prod episodes (76/76 in the
    eval-scratch snapshot, identical shape to prod nous-default).
    The fix dropped the structured_summary filter and added a
    COALESCE(structured_summary->>'summary', summary) content fallback
    so F040 can densify these orphans.
    """
    from datetime import UTC, datetime
    agent_id = f"test-f058-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    plain_only_ep = uuid4()
    structured_ep = uuid4()
    emb1 = await mock_embeddings.embed("plain summary only")
    emb2 = await mock_embeddings.embed("with structured summary")
    emb1_str = "[" + ",".join(str(float(v)) for v in emb1) + "]"
    emb2_str = "[" + ",".join(str(float(v)) for v in emb2) + "]"

    async with db.session() as session:
        # Episode with plain summary only — pre-F058 was excluded
        await session.execute(text("""
            INSERT INTO heart.episodes
              (id, agent_id, summary, structured_summary, started_at,
               active, tags, embedding)
            VALUES (:id, :aid, :s, NULL, :t, true, '{}',
                    CAST(:emb AS vector))
        """), {
            "id": plain_only_ep, "aid": agent_id,
            "s": "stuck-open episode with no structured_summary",
            "t": datetime.now(UTC), "emb": emb1_str,
        })
        # Episode with structured_summary populated (pre-F058 also
        # included; ensure F058 still includes it)
        await session.execute(text("""
            INSERT INTO heart.episodes
              (id, agent_id, summary, structured_summary, started_at,
               active, tags, embedding)
            VALUES (:id, :aid, :s, CAST(:ss AS jsonb), :t, true, '{}',
                    CAST(:emb AS vector))
        """), {
            "id": structured_ep, "aid": agent_id,
            "s": "fallback summary text", "ss": '{"summary": "structured-version"}',
            "t": datetime.now(UTC), "emb": emb2_str,
        })
        await session.commit()

    try:
        async with db.session() as session:
            orphans = await densifier.find_orphans("episode", 50, session)
            ids_to_content = {oid: content for oid, content in orphans}

        # Both episodes must be returned — F058 fix
        assert plain_only_ep in ids_to_content, (
            "plain-summary-only episode missing from find_orphans → "
            "F058 COALESCE/filter regression"
        )
        assert structured_ep in ids_to_content

        # Content extractor must return the right text per episode:
        # - plain_only_ep: COALESCE picks `summary` (structured is NULL)
        # - structured_ep: COALESCE picks `structured_summary->>'summary'`
        assert ids_to_content[plain_only_ep] == \
            "stuck-open episode with no structured_summary"
        assert ids_to_content[structured_ep] == "structured-version"
    finally:
        async with db.session() as cs:
            await cs.execute(text(
                "DELETE FROM heart.episodes WHERE agent_id=:aid"
            ), {"aid": agent_id})
            await cs.commit()


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_creates_edges(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """backfill_orphan_facts creates edges between similar orphan facts."""
    agent_id = f"test-backfill-{uuid4().hex[:8]}"
    # Use very low thresholds so mock embeddings can match
    settings_copy = settings.model_copy(update={
        "graph_threshold_fact_fact": 0.01,
        "graph_threshold_fact_decision": 0.01,
        "cross_type_threshold": 0.01,
    })
    linker = GraphLinker(db, mock_embeddings, settings_copy, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings_copy, agent_id)

    # Insert two similar facts (same content = same embedding = similarity 1.0)
    async with db.session() as session:
        emb = await mock_embeddings.embed("Python is great for data science")
        await _insert_fact(session, agent_id, "Python is great for data science", emb)
        # Slightly different but same base text for near-match
        emb2 = await mock_embeddings.embed_near("Python is great for data science", noise=0.01)
        await _insert_fact(session, agent_id, "Python is excellent for data science", emb2)
        await session.commit()

    edges_created = await densifier.backfill_orphan_facts(max_count=10)
    # With threshold 0.01, near-identical embeddings should link
    assert edges_created >= 1


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_disabled_returns_zero(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """When graph_backfill_enabled is False, backfill returns 0."""
    agent_id = f"test-disabled-{uuid4().hex[:8]}"
    settings_off = settings.model_copy(update={"graph_backfill_enabled": False})
    linker = GraphLinker(db, mock_embeddings, settings_off, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings_off, agent_id)

    result = await densifier.backfill_orphan_facts()
    assert result == 0


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_respects_interrupt(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """run_backfill_cycle stops when interrupt flag is set."""
    agent_id = f"test-interrupt-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    densifier.interrupt()
    results = await densifier.run_backfill_cycle()
    # Should return early, facts might be 0 since interrupt is checked per-orphan
    assert isinstance(results, dict)
    assert "facts" in results


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_discover_clusters_empty_graph(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """discover_clusters with no edges returns 0."""
    agent_id = f"test-cluster-empty-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    result = await densifier.discover_clusters()
    assert result == 0


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_discover_clusters_rate_limited(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """discover_clusters skips if called within 7 days."""
    agent_id = f"test-cluster-rate-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    # Simulate a recent run
    densifier._last_cluster_discovery = datetime.now(UTC) - timedelta(days=1)
    result = await densifier.discover_clusters()
    assert result == 0


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_discover_clusters_runs_after_7_days(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """discover_clusters runs if last run was > 7 days ago."""
    agent_id = f"test-cluster-old-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    # Simulate an old run
    densifier._last_cluster_discovery = datetime.now(UTC) - timedelta(days=8)
    result = await densifier.discover_clusters()
    # Empty graph = 0, but it should have run (not skipped)
    assert result == 0
    # Verify timestamp was updated
    assert densifier._last_cluster_discovery is not None
    assert (datetime.now(UTC) - densifier._last_cluster_discovery).seconds < 10


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_discover_clusters_ignores_supersedes_edges(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """2026-06-13 audit: a supersedes edge must not union the replacement with
    its inactive predecessor into a connected component. Two 2-node components
    bridged ONLY by a supersedes edge must stay separate (no 3+ component =>
    no cluster). If supersedes counted, all 4 would merge into one cluster."""
    agent_id = f"test-cluster-sup-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)
    densifier._last_cluster_discovery = datetime.now(UTC) - timedelta(days=8)

    a, b, c, d = uuid4(), uuid4(), uuid4(), uuid4()
    async with db.session() as session:
        await _insert_edge(session, agent_id, a, b, "decision", "decision")  # related_to
        await _insert_edge(session, agent_id, c, d, "decision", "decision")  # related_to
        # bridge the two 2-node components with ONLY a supersedes edge
        await session.execute(text(
            "INSERT INTO brain.graph_edges (agent_id, source_id, target_id, source_type,"
            " target_type, relation, weight, auto_linked, extraction_method) "
            "VALUES (:a, :s, :t, 'decision', 'decision', 'supersedes', 1.0, true, 'deterministic')"
        ), {"a": agent_id, "s": str(b), "t": str(c)})
        await session.commit()

    result = await densifier.discover_clusters()
    # supersedes excluded => {a,b} and {c,d} stay separate, both < 3 => no cluster
    assert result == 0


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_returns_all_types(db, settings, mock_embeddings, _fix_stale_relation_constraint):
    """run_backfill_cycle returns dict with all entity types."""
    agent_id = f"test-cycle-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    results = await densifier.run_backfill_cycle()
    assert "facts" in results
    assert "decisions" in results
    assert "episodes" in results
    assert "procedures" in results


# ---------------------------------------------------------------------------
# F043: CE rerank integration with backfill (require Postgres)
# ---------------------------------------------------------------------------


def _install_fake_ce(monkeypatch, fake):
    """Force CE availability and install fake loader on both reranker + adapter modules."""
    import nous.heart.reranker as reranker_mod
    from nous.brain import backfill_rerank as br

    monkeypatch.setattr(reranker_mod, "CROSS_ENCODER_AVAILABLE", True)
    monkeypatch.setattr(br, "CROSS_ENCODER_AVAILABLE", True)
    monkeypatch.setattr(reranker_mod, "_load_cross_encoder", lambda name: fake)


class _FakeCE:
    """Fake CrossEncoder; predict returns a precomputed list of raw logits."""

    def __init__(self, scores):
        self._scores = scores
        self.calls = 0

    def predict(self, pairs):
        self.calls += 1
        # Return scores aligned with however many pairs we got.
        n = len(list(pairs))
        if n <= len(self._scores):
            return self._scores[:n]
        # Pad with very high logits so extras pass.
        return list(self._scores) + [10.0] * (n - len(self._scores))


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_same_type_with_ce_rerank(
    db, settings, mock_embeddings, _fix_stale_relation_constraint, monkeypatch
):
    """CE rerank prunes low-score candidates; only above-floor survivors get edges."""
    agent_id = f"test-ce-rerank-{uuid4().hex[:8]}"
    s = settings.model_copy(update={
        "graph_threshold_fact_fact": 0.01,
        "graph_threshold_fact_decision": 0.01,
        "ce_backfill_enabled": True,
        "ce_backfill_top_k": 10,
        "ce_backfill_min_score": 0.5,
        # F045: fixture uses short synthetic content ("candidate 0"...) that
        # would be dropped by the default 80-char guard. Disable it here so
        # the F043 test semantics are preserved.
        "ce_backfill_min_content_chars": 0,
    })
    # 2 high logits (sigmoid >> 0.5), 2 low logits (sigmoid < 0.5).
    fake = _FakeCE(scores=[5.0, 5.0, -5.0, -5.0])
    _install_fake_ce(monkeypatch, fake)

    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        base_emb = await mock_embeddings.embed("Python is great for data science")
        await _insert_fact(session, agent_id, "Python orphan seed", base_emb)
        for i in range(4):
            near = await mock_embeddings.embed_near(
                "Python is great for data science", noise=0.005
            )
            await _insert_fact(session, agent_id, f"candidate {i}", near)
        await session.commit()

    ce_stats = {"survived": 0, "pruned": 0}
    # max_count=1: process exactly one orphan so ce_stats reflects a single CE call.
    # With max_count>1, every near-duplicate becomes its own orphan and ce_stats
    # accumulates across all of them (5 orphans × 2 survivors = 10, not 2).
    edges = await densifier.backfill_orphan_facts(max_count=1, ce_stats=ce_stats)
    # 2 survivors above floor, 2 pruned below floor.
    assert ce_stats["survived"] == 2
    assert ce_stats["pruned"] == 2
    # At most as many edges as survivors (cosine gate may drop further).
    assert edges <= 2


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_ce_disabled_matches_baseline(
    db, settings, mock_embeddings, _fix_stale_relation_constraint
):
    """ce_backfill_enabled=False → ce_stats stays zero AND edges still get created."""
    agent_id = f"test-ce-disabled-{uuid4().hex[:8]}"
    s = settings.model_copy(update={
        "graph_threshold_fact_fact": 0.01,
        "graph_threshold_fact_decision": 0.01,
        "ce_backfill_enabled": False,
    })
    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        base_emb = await mock_embeddings.embed("Identical fact text")
        await _insert_fact(session, agent_id, "Identical fact text", base_emb)
        near = await mock_embeddings.embed_near("Identical fact text", noise=0.005)
        await _insert_fact(session, agent_id, "Identical fact text v2", near)
        await session.commit()

    ce_stats = {"survived": 0, "pruned": 0}
    edges = await densifier.backfill_orphan_facts(max_count=10, ce_stats=ce_stats)
    # CE disabled → counters never incremented.
    assert ce_stats == {"survived": 0, "pruned": 0}
    # Baseline behavior: low threshold + near-identical embeddings → at least one edge.
    assert edges >= 1


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_returns_ce_stats(
    db, settings, mock_embeddings, _fix_stale_relation_constraint
):
    """run_backfill_cycle includes a `_ce_stats` dict with int survived/pruned."""
    agent_id = f"test-ce-stats-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    result = await densifier.run_backfill_cycle()
    assert "_ce_stats" in result
    assert isinstance(result["_ce_stats"], dict)
    assert isinstance(result["_ce_stats"].get("survived"), int)
    assert isinstance(result["_ce_stats"].get("pruned"), int)
    # Per-type counts remain ints.
    for k in ("facts", "decisions", "episodes", "procedures"):
        assert isinstance(result[k], int)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_sum_values_unchanged(
    db, settings, mock_embeddings, _fix_stale_relation_constraint
):
    """Regression guard for P1: summing edge counts must EXCLUDE _ce_stats."""
    agent_id = f"test-ce-sum-{uuid4().hex[:8]}"
    linker = GraphLinker(db, mock_embeddings, settings, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_id)

    result = await densifier.run_backfill_cycle()

    # Mimic the sleep_handler aggregation rule.
    edge_sum = sum(v for k, v in result.items() if not k.startswith("_"))
    expected = (
        result["facts"]
        + result["decisions"]
        + result["episodes"]
        + result["procedures"]
    )
    assert edge_sum == expected
    # And the dict still carries the underscored key.
    assert "_ce_stats" in result


# ---------------------------------------------------------------------------
# F045: CE-aware threshold dispatch
# ---------------------------------------------------------------------------


def test_get_threshold_ce_mode(settings):
    """When ce_backfill_enabled=True, _get_threshold returns the relaxed CE-mode values."""
    from nous.brain.graph_densifier import _get_threshold

    s = settings.model_copy(update={"ce_backfill_enabled": True})

    cases = [
        (("fact", "fact"), s.ce_backfill_threshold_fact_fact),
        (("fact", "decision"), s.ce_backfill_threshold_fact_decision),
        (("decision", "fact"), s.ce_backfill_threshold_fact_decision),  # order-agnostic
        (("fact", "episode"), s.ce_backfill_threshold_fact_episode),
        (("decision", "decision"), s.ce_backfill_threshold_decision_decision),
        (("episode", "episode"), s.ce_backfill_threshold_episode_episode),
        (("fact", "procedure"), s.ce_backfill_threshold_procedure_any),
        (("procedure", "procedure"), s.ce_backfill_threshold_procedure_any),
    ]
    for (a, b), expected in cases:
        got = _get_threshold(s, a, b)
        assert got == expected, (
            f"CE-mode threshold for ({a},{b}) should be {expected}, got {got}"
        )


def test_get_threshold_strict_mode(settings):
    """When ce_backfill_enabled=False, _get_threshold returns the existing strict values.

    Regression guard: the F045 split must not change any pre-existing strict threshold.
    """
    from nous.brain.graph_densifier import _get_threshold

    s = settings.model_copy(update={"ce_backfill_enabled": False})

    cases = [
        (("fact", "fact"), s.graph_threshold_fact_fact),
        (("fact", "decision"), s.graph_threshold_fact_decision),
        (("decision", "fact"), s.graph_threshold_fact_decision),  # order-agnostic
        (("fact", "episode"), s.graph_threshold_fact_episode),
        (("decision", "decision"), s.graph_threshold_decision_decision),
        (("episode", "episode"), s.graph_threshold_episode_episode),
        (("fact", "procedure"), s.graph_threshold_procedure_any),
        (("procedure", "procedure"), s.graph_threshold_procedure_any),
    ]
    for (a, b), expected in cases:
        got = _get_threshold(s, a, b)
        assert got == expected, (
            f"strict threshold for ({a},{b}) should be {expected}, got {got}"
        )


def test_get_threshold_default_flag_off(settings):
    """Out-of-box settings have ce_backfill_enabled=False → strict thresholds."""
    from nous.brain.graph_densifier import _get_threshold

    # Untouched settings — default must route to strict mode.
    assert _get_threshold(settings, "fact", "fact") == settings.graph_threshold_fact_fact


_THRESHOLD_PAIRS = [
    ("fact", "fact"), ("fact", "decision"), ("fact", "episode"), ("decision", "decision"),
    ("episode", "episode"), ("fact", "procedure"), ("procedure", "procedure"), ("chunk", "chunk"),
]


def test_get_threshold_min_cosine_raises_low_thresholds(settings):
    """Review J-6: graph_backfill_min_cosine is a floor under the resolved
    threshold. At 0.55 it stops CE mode admitting at 0.45 (procedure) and 0.50
    (decision and episode pairs), and leaves thresholds at or above it alone."""
    from nous.brain.graph_densifier import _get_threshold

    ce = settings.model_copy(update={"ce_backfill_enabled": True})
    floored = ce.model_copy(update={"graph_backfill_min_cosine": 0.55})
    assert _get_threshold(ce, "procedure", "fact") == 0.45, "non-vacuous: CE mode admits at 0.45"
    for a, b in _THRESHOLD_PAIRS:
        assert _get_threshold(floored, a, b) == max(_get_threshold(ce, a, b), 0.55), (a, b)
    assert _get_threshold(floored, "procedure", "fact") == 0.55
    assert _get_threshold(floored, "decision", "decision") == 0.55
    strict = settings.model_copy(update={"graph_backfill_min_cosine": 0.55})
    for a, b in _THRESHOLD_PAIRS:
        assert _get_threshold(strict, a, b) == _get_threshold(settings, a, b), "strict thresholds are all >= 0.70"


def test_get_threshold_min_cosine_default_changes_nothing(settings):
    """The default 0.0 returns what settings without the field return, in both modes."""
    from types import SimpleNamespace

    from nous.brain.graph_densifier import _get_threshold

    assert settings.graph_backfill_min_cosine == 0.0
    for ce_on in (False, True):
        s = settings.model_copy(update={"ce_backfill_enabled": ce_on})
        lacking = SimpleNamespace(
            **{k: getattr(s, k) for k in type(s).model_fields if k != "graph_backfill_min_cosine"})
        for a, b in _THRESHOLD_PAIRS:
            assert _get_threshold(s, a, b) == _get_threshold(lacking, a, b), (ce_on, a, b)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_uses_ce_mode_threshold_end_to_end(
    db, settings, mock_embeddings, _fix_stale_relation_constraint, monkeypatch
):
    """F045 P2-3: end-to-end proof that CE-mode dispatch reaches _backfill_same_type.

    We set the strict fact-fact threshold to 0.99 (impossible) and the CE-mode
    fact-fact threshold to 0.01 (always passes). With ``ce_backfill_enabled=True``,
    ``_get_threshold`` must route to the CE-mode value — which is the ONLY way
    edges can form. If a future refactor ever bypasses the helper and reads the
    strict setting directly, this test produces 0 edges and fails loudly.
    """
    agent_id = f"test-f045-dispatch-{uuid4().hex[:8]}"
    s = settings.model_copy(update={
        # Strict defaults turned WAY up — unreachable if dispatch is broken.
        "graph_threshold_fact_fact": 0.99,
        "graph_threshold_fact_decision": 0.99,
        # CE-mode defaults turned WAY down — always passes.
        "ce_backfill_threshold_fact_fact": 0.01,
        "ce_backfill_threshold_fact_decision": 0.01,
        "ce_backfill_enabled": True,
        "ce_backfill_top_k": 10,
        "ce_backfill_min_score": 0.1,
        # Disable content guard so short test-fact content flows through.
        "ce_backfill_min_content_chars": 0,
    })

    # Fake CE returns high raw logits for all candidates → sigmoid ≈ 0.99.
    fake = _FakeCE(scores=[5.0, 5.0, 5.0, 5.0])
    _install_fake_ce(monkeypatch, fake)

    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        base_emb = await mock_embeddings.embed("F045 wiring seed")
        await _insert_fact(session, agent_id, "F045 wiring seed fact text", base_emb)
        for i in range(2):
            near = await mock_embeddings.embed_near("F045 wiring seed", noise=0.005)
            await _insert_fact(
                session, agent_id, f"F045 wiring candidate {i}", near,
            )
        await session.commit()

    ce_stats = {"survived": 0, "pruned": 0}
    edges = await densifier.backfill_orphan_facts(max_count=1, ce_stats=ce_stats)

    # CE survived (sigmoid(5.0) > 0.1 floor) and dispatched to the 0.01 CE-mode
    # gate, so at least one edge should have formed. If dispatch were broken,
    # the strict 0.99 floor would have blocked everything.
    assert ce_stats["survived"] >= 1, (
        f"F045: CE should have kept >=1 candidate (fake scores 5.0, "
        f"sigmoid~0.99, min_score=0.1) — got ce_stats={ce_stats}"
    )
    assert edges >= 1, (
        f"F045: CE-mode threshold dispatch is broken. With "
        f"ce_backfill_enabled=True, strict fact_fact=0.99 is unreachable and "
        f"CE-mode fact_fact=0.01 should always pass. Got {edges} edges, "
        f"ce_stats={ce_stats}."
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_min_cosine_blocks_end_to_end(
    db, settings, mock_embeddings, _fix_stale_relation_constraint, monkeypatch
):
    """Review J-6: the F045 dispatch test's setup (CE-mode fact_fact 0.01, every
    candidate passing the CE) with graph_backfill_min_cosine at 1.0: the near
    duplicates (cosine just below 1) are no longer linked."""
    agent_id = f"test-j6-floor-{uuid4().hex[:8]}"
    s = settings.model_copy(update={
        "graph_threshold_fact_fact": 0.99,
        "graph_threshold_fact_decision": 0.99,
        "ce_backfill_threshold_fact_fact": 0.01,
        "ce_backfill_threshold_fact_decision": 0.01,
        "ce_backfill_enabled": True,
        "ce_backfill_top_k": 10,
        "ce_backfill_min_score": 0.1,
        "ce_backfill_min_content_chars": 0,
        "graph_backfill_min_cosine": 1.0,
    })
    _install_fake_ce(monkeypatch, _FakeCE(scores=[5.0, 5.0, 5.0, 5.0]))

    linker = GraphLinker(db, mock_embeddings, s, agent_id)
    densifier = GraphDensifier(db, linker, mock_embeddings, s, agent_id)

    async with db.session() as session:
        base_emb = await mock_embeddings.embed("J6 floor seed")
        await _insert_fact(session, agent_id, "J6 floor seed fact text", base_emb)
        for i in range(2):
            # embed_near seeds its noise on (text, noise): equal arguments would make the two
            # candidates exact twins (cosine 1.0), and the floor admits 1.0 whenever the
            # backfill happens to pick a candidate rather than the seed as its orphan.
            near = await mock_embeddings.embed_near("J6 floor seed", noise=0.005 + 0.001 * i)
            await _insert_fact(session, agent_id, f"J6 floor candidate {i}", near)
        await session.commit()

    ce_stats = {"survived": 0, "pruned": 0}
    edges = await densifier.backfill_orphan_facts(max_count=1, ce_stats=ce_stats)

    assert ce_stats["survived"] >= 1, f"non-vacuous: the CE kept candidates, ce_stats={ce_stats}"
    assert edges == 0, f"the 1.0 floor admits no near duplicate; got {edges} edges"


# ============================================================================
# F070 — Chunk-aware sleep consolidation
# ============================================================================


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_chunk_consolidation_disabled_skips(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070: master flag off → backfill returns 0, no edges created."""
    agent_id = f"test-chunk-disabled-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": False,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "test")
        emb = await mock_embeddings.embed("chunk content")
        await _insert_chunk(s, agent_id, ep, 0, "chunk content", emb)
        await s.commit()

    edges = await d.backfill_orphan_chunks()
    assert edges == 0


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_chunk_to_episode_edge_created(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070: orphan chunk gets a chunk→episode 'part_of' edge."""
    agent_id = f"test-chunk-ep-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_backfill_max_chunks": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "test")
        emb = await mock_embeddings.embed("chunk content here is long enough to be real")
        chunk_id = await _insert_chunk(s, agent_id, ep, 0, "chunk content here is long enough to be real", emb)
        await s.commit()

    edges_created = await d.backfill_orphan_chunks()
    assert edges_created >= 1

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id::text, target_id::text, source_type, target_type, relation "
            "FROM brain.graph_edges WHERE agent_id = :a"
        ), {"a": agent_id})).all()
    # Should have a chunk→episode edge
    chunk_ep = [r for r in rows
                if r.source_type == "chunk" and r.target_type == "episode"]
    assert len(chunk_ep) == 1
    assert chunk_ep[0].source_id == str(chunk_id)
    assert chunk_ep[0].target_id == str(ep)
    assert chunk_ep[0].relation == "part_of"


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_chunk_to_fact_same_episode_links(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070: chunk gets chunk→fact edge to facts with same source_episode_id
    where cosine ≥ threshold. Cross-episode facts must NOT be linked."""
    agent_id = f"test-chunk-fact-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact": 0.5,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        # Same embedding for chunk and same-episode fact (high cosine)
        ident_emb = await mock_embeddings.embed("user likes dark roast coffee")
        chunk_a = await _insert_chunk(
            s, agent_id, ep_a, 0,
            "user likes dark roast coffee in this snippet",
            ident_emb,
        )
        # Same-episode fact (should link)
        same_ep_fact = await _insert_fact_with_episode(
            s, agent_id, "user likes dark roast coffee", ident_emb, ep_a,
        )
        # Cross-episode fact (must NOT link even with same embedding)
        cross_ep_fact = await _insert_fact_with_episode(
            s, agent_id, "user likes dark roast coffee", ident_emb, ep_b,
        )
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT target_id::text FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' "
            "  AND target_type = 'fact' AND source_id = :c "
        ), {"a": agent_id, "c": chunk_a})).all()
    fact_targets = {r.target_id for r in rows}
    assert str(same_ep_fact) in fact_targets, "same-episode fact should link"
    assert str(cross_ep_fact) not in fact_targets, "cross-episode fact must NOT link"


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_chunk_to_fact_skips_inactive_facts(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070 (codex P2): inactive facts (active=false, e.g. superseded) must
    NOT be linked even if they meet the cosine threshold."""
    agent_id = f"test-chunk-inactive-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact": 0.5,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "ep")
        ident_emb = await mock_embeddings.embed("user likes dark roast coffee")
        chunk_id = await _insert_chunk(
            s, agent_id, ep, 0,
            "user likes dark roast coffee in this snippet", ident_emb,
        )
        active_fact = await _insert_fact_with_episode(
            s, agent_id, "user likes dark roast coffee", ident_emb, ep,
            active=True,
        )
        superseded_fact = await _insert_fact_with_episode(
            s, agent_id, "user likes dark roast coffee", ident_emb, ep,
            active=False,
        )
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT target_id::text FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' "
            "  AND target_type = 'fact' AND source_id = :c "
        ), {"a": agent_id, "c": chunk_id})).all()
    fact_targets = {r.target_id for r in rows}
    assert str(active_fact) in fact_targets, "active fact should link"
    assert str(superseded_fact) not in fact_targets, (
        "inactive (superseded) fact must NOT link"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_chunk_intra_episode_sequential_always_linked(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070: adjacent chunks (chunk_index ± 1) always get linked at weight=1.0
    regardless of cosine similarity."""
    agent_id = f"test-chunk-seq-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        # Very high threshold so cosine alone won't link adjacent chunks
        "graph_threshold_chunk_chunk_intra": 0.99,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "test")
        # Different embeddings — would NOT pass cosine threshold
        emb_a = await mock_embeddings.embed("apple")
        emb_b = await mock_embeddings.embed("zebra")
        c0 = await _insert_chunk(s, agent_id, ep, 0, "apple chunk content here", emb_a)
        c1 = await _insert_chunk(s, agent_id, ep, 1, "zebra chunk content here", emb_b)
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id::text, target_id::text, weight "
            "FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' AND target_type = 'chunk'"
        ), {"a": agent_id})).all()
    # Expect at least one chunk↔chunk edge between c0 and c1 (sequential)
    pair = {(str(c0), str(c1)), (str(c1), str(c0))}
    found = [(r.source_id, r.target_id, r.weight) for r in rows]
    has_pair = any((s_id, t_id) in pair for s_id, t_id, _ in found)
    assert has_pair, f"sequential adjacent chunks must link, got {found}"


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_adjacent_chunk_links_even_when_sibling_embedding_null(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070 (codex P2): adjacency is structural, not embedding-derived.
    When an adjacent sibling chunk has NULL embedding (e.g. embed call
    failed), the guaranteed sequential edge must still be created."""
    agent_id = f"test-chunk-null-emb-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_chunk_intra": 0.5,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "test-null-emb")
        emb = await mock_embeddings.embed("apple")
        # c0 has embedding (orphan that find_orphans will pick up),
        # c1 is its adjacent sibling but has NULL embedding (embed failed).
        c0 = await _insert_chunk(s, agent_id, ep, 0, "apple chunk", emb)
        c1 = await _insert_chunk(s, agent_id, ep, 1, "zebra chunk", None)
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id::text, target_id::text "
            "FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type='chunk' AND target_type='chunk'"
        ), {"a": agent_id})).all()
    pair = {(str(c0), str(c1)), (str(c1), str(c0))}
    found = {(r.source_id, r.target_id) for r in rows}
    assert pair & found, (
        f"adjacent chunks must link even when sibling embedding is NULL, "
        f"got {found}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_null_embedding_chunk_still_gets_part_of_edge(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070 (codex P2): chunks whose embed call failed (embedding IS NULL)
    must still receive the structural chunk→episode part_of edge — that's
    the whole point of v1 being 'edges only, embedding-tolerant'."""
    agent_id = f"test-null-emb-orphan-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "ep")
        # Chunk with NULL embedding (failed embed call scenario).
        chunk = await _insert_chunk(s, agent_id, ep, 0, "content here", None)
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT target_id::text, relation FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_id = :c "
            "  AND source_type = 'chunk'"
        ), {"a": agent_id, "c": chunk})).all()
    relations = {(r.target_id, r.relation) for r in rows}
    assert (str(ep), "part_of") in relations, (
        f"NULL-embedded chunk must still receive chunk→episode part_of edge, "
        f"got {relations}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_sequential_chunk_edge_persisted_at_weight_1_0(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070 (codex P2): adjacent chunk→chunk edges use the related_to
    relation (multiplier 0.8) but the documented structural weight is 1.0.
    Verify the multiplier override on create_edge keeps the persisted
    weight at 1.0 for sequential pairs."""
    agent_id = f"test-seq-weight-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        # High cosine threshold so only the adjacency branch fires.
        "graph_threshold_chunk_chunk_intra": 0.99,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "ep")
        emb_a = await mock_embeddings.embed("apple")
        emb_b = await mock_embeddings.embed("zebra")
        c0 = await _insert_chunk(s, agent_id, ep, 0, "apple chunk", emb_a)
        c1 = await _insert_chunk(s, agent_id, ep, 1, "zebra chunk", emb_b)
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT weight FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' "
            "  AND target_type = 'chunk' "
            "  AND ((source_id = :c0 AND target_id = :c1) "
            "    OR (source_id = :c1 AND target_id = :c0))"
        ), {"a": agent_id, "c0": c0, "c1": c1})).all()
    assert rows, "sequential edge should exist"
    weights = [float(r.weight) for r in rows]
    assert all(abs(w - 1.0) < 1e-6 for w in weights), (
        f"sequential chunk edges must persist at structural weight 1.0, "
        f"got {weights}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_structural_chunk_edges_tagged_deterministic(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070 (codex P2): structural chunk edges (chunk→episode part_of and
    adjacent chunk→chunk) must persist with extraction_method='deterministic'
    so `graph_inferred_edge_penalty` does not down-weight them at recall time.
    Cosine-derived chunk→fact summarized_by stays 'inferred' (auto_linker)."""
    agent_id = f"test-prov-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact": 0.5,
        "graph_threshold_chunk_chunk_intra": 0.99,  # only adjacency fires
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "ep")
        ident_emb = await mock_embeddings.embed("user likes dark roast coffee")
        c0 = await _insert_chunk(s, agent_id, ep, 0, "coffee chunk", ident_emb)
        c1 = await _insert_chunk(s, agent_id, ep, 1, "next chunk", ident_emb)
        fact = await _insert_fact_with_episode(
            s, agent_id, "user likes dark roast coffee", ident_emb, ep,
        )
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT target_id::text, target_type, relation, extraction_method "
            "FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_id = :c0 AND source_type = 'chunk'"
        ), {"a": agent_id, "c0": c0})).all()
        # PR-J1: a chunk↔chunk pair is stored once, in id order, so the
        # adjacency edge may have c1 as its source.
        sibling_rows = (await s.execute(text(
            "SELECT extraction_method FROM brain.graph_edges "
            "WHERE agent_id = :a AND relation = 'related_to' "
            "  AND ((source_id = :c0 AND target_id = :c1) "
            "    OR (source_id = :c1 AND target_id = :c0))"
        ), {"a": agent_id, "c0": c0, "c1": c1})).all()
    by_target = {(r.target_id, r.relation): r.extraction_method for r in rows}
    assert by_target.get((str(ep), "part_of")) == "deterministic", (
        f"chunk→episode part_of must be deterministic, got {by_target}"
    )
    assert [r.extraction_method for r in sibling_rows] == ["deterministic"], (
        f"adjacent chunk↔chunk must be one deterministic edge, got {sibling_rows}"
    )
    assert by_target.get((str(fact), "summarized_by")) == "inferred", (
        f"cosine-derived chunk→fact summarized_by must remain inferred, "
        f"got {by_target}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_includes_chunks_key(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070: run_backfill_cycle results dict includes a 'chunks' entry."""
    agent_id = f"test-cycle-chunks-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "graph_backfill_enabled": True,
        "chunk_consolidation_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    result = await d.run_backfill_cycle()
    assert "chunks" in result
    # _ce_stats prefix-underscored — must not be confused with per-type entries
    assert "chunks" in {k for k in result if not k.startswith("_")}


# ---------------------------------------------------------------------------
# F070.1 — Cross-episode chunk graph edges
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_links_chunk_to_fact_in_other_episode(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1: chunk → fact summarized_by must fire for facts in
    OTHER episodes when cosine ≥ threshold. Same-episode facts handled
    by F070 v1 path; cross-episode is the new code path."""
    agent_id = f"test-f070-1-cef-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact_cross": 0.4,
        "chunk_cross_episode_top_k": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "episode A")
        ep_b = await _insert_episode(s, agent_id, "episode B")
        ident_emb = await mock_embeddings.embed("coffee preferences")
        chunk_a = await _insert_chunk(
            s, agent_id, ep_a, 0, "user likes coffee strong", ident_emb,
        )
        # Fact lives in DIFFERENT episode (ep_b) — must still link.
        other_ep_fact = await _insert_fact_with_episode(
            s, agent_id, "user prefers dark roast coffee", ident_emb, ep_b,
        )
        # Give chunk_a a part_of edge so it's NOT classified as same-ep
        # orphan (avoids it being picked up by the wrong path).
        await _insert_edge(s, agent_id, chunk_a, ep_a, "chunk", "episode")
        await s.commit()

    created, _attempted = await d.backfill_orphan_chunks_cross_episode()
    assert created >= 1, "expected at least 1 cross-episode chunk→fact edge"

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT target_id::text, relation, extraction_method "
            "FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_id = :c "
            "  AND source_type = 'chunk' AND target_type = 'fact'"
        ), {"a": agent_id, "c": chunk_a})).all()
    edges = {(r.target_id, r.relation, r.extraction_method) for r in rows}
    assert (str(other_ep_fact), "summarized_by", "inferred") in edges, (
        f"cross-episode chunk→fact missing or wrong tier: {edges}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_links_chunk_to_chunk_in_other_episode(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1: chunk ↔ chunk related_to ACROSS episodes when cosine ≥
    threshold. Same-episode siblings handled by F070 v1 intra path."""
    agent_id = f"test-f070-1-cec-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_chunk_cross": 0.4,
        "chunk_cross_episode_top_k": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "episode A")
        ep_b = await _insert_episode(s, agent_id, "episode B")
        emb = await mock_embeddings.embed("shared topic")
        c_a = await _insert_chunk(s, agent_id, ep_a, 0, "topic content A", emb)
        c_b = await _insert_chunk(s, agent_id, ep_b, 0, "topic content B", emb)
        # Both already have a part_of edge → cross-episode orphans, not v1 orphans.
        await _insert_edge(s, agent_id, c_a, ep_a, "chunk", "episode")
        await _insert_edge(s, agent_id, c_b, ep_b, "chunk", "episode")
        await s.commit()

    created, _attempted = await d.backfill_orphan_chunks_cross_episode()
    assert created >= 1

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id::text, target_id::text "
            "FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' "
            "  AND target_type = 'chunk' AND relation = 'related_to'"
        ), {"a": agent_id})).all()
    pair = {(str(c_a), str(c_b)), (str(c_b), str(c_a))}
    found = {(r.source_id, r.target_id) for r in rows}
    assert pair & found, (
        f"cross-episode chunk↔chunk missing, got {found}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_skips_below_threshold(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1: candidates below the cosine threshold must NOT be linked
    even when they're in the top-K HNSW scan."""
    agent_id = f"test-f070-1-thr-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact_cross": 0.99,  # very high — nothing should pass
        "graph_threshold_chunk_chunk_cross": 0.99,
        "chunk_cross_episode_top_k": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        emb_a = await mock_embeddings.embed("apple")
        emb_b = await mock_embeddings.embed("zebra")  # different embedding
        c_a = await _insert_chunk(s, agent_id, ep_a, 0, "apple", emb_a)
        f_b = await _insert_fact_with_episode(
            s, agent_id, "zebra story", emb_b, ep_b,
        )
        c_b = await _insert_chunk(s, agent_id, ep_b, 0, "zebra", emb_b)
        await _insert_edge(s, agent_id, c_a, ep_a, "chunk", "episode")
        await _insert_edge(s, agent_id, c_b, ep_b, "chunk", "episode")
        await s.commit()

    created, _attempted = await d.backfill_orphan_chunks_cross_episode()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT COUNT(*) AS n FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' "
            "  AND (target_type = 'fact' OR target_type = 'chunk') "
            "  AND relation IN ('summarized_by', 'related_to')"
        ), {"a": agent_id})).all()
    assert rows[0].n == 0, (
        f"expected 0 cross-ep edges with 0.99 threshold and dissimilar "
        f"embeddings, got {rows[0].n} (created counter said {created})"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_finder_covers_both_chunk_chunk_directions(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1 (codex P1): find_chunks_lacking_cross_episode_edges must
    detect cross-episode connectivity whether the chunk is on the SOURCE
    or TARGET side of a chunk→chunk edge. Otherwise idempotency breaks
    and the script re-processes the same chunk forever."""
    agent_id = f"test-f070-1-dir-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        emb = await mock_embeddings.embed("x")
        # c_a has cross-episode edge where c_a is SOURCE (c_a → c_b).
        c_a = await _insert_chunk(s, agent_id, ep_a, 0, "A", emb)
        # c_b has cross-episode edge where c_b is TARGET (c_a → c_b).
        c_b = await _insert_chunk(s, agent_id, ep_b, 0, "B", emb)
        # Both have at-least-one-edge (the cross-episode edge itself
        # satisfies the EXISTS clause).
        await _insert_edge(s, agent_id, c_a, c_b, "chunk", "chunk")
        await s.commit()

    async with db.session() as s:
        candidates = await d.find_chunks_lacking_cross_episode_edges(
            limit=100, session=s,
        )
    candidate_ids = {str(cid) for cid, _content, _ep in candidates}
    assert str(c_a) not in candidate_ids, (
        f"c_a (source of cross-ep edge) wrongly classified as lacking "
        f"cross-ep edges: {candidate_ids}"
    )
    assert str(c_b) not in candidate_ids, (
        f"c_b (target of cross-ep edge) wrongly classified as lacking "
        f"cross-ep edges: {candidate_ids}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_idempotent_rerun(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1: re-running backfill_orphan_chunks_cross_episode must NOT
    create duplicate edges (ON CONFLICT DO NOTHING) and the second call
    must return 0 since find_chunks_lacking_cross_episode_edges now
    excludes already-linked chunks."""
    agent_id = f"test-f070-1-idem-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact_cross": 0.4,
        "graph_threshold_chunk_chunk_cross": 0.4,
        "chunk_cross_episode_top_k": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        emb = await mock_embeddings.embed("shared")
        c_a = await _insert_chunk(s, agent_id, ep_a, 0, "shared content A", emb)
        f_b = await _insert_fact_with_episode(
            s, agent_id, "shared content B", emb, ep_b,
        )
        # Pre-existing part_of edges (post-F070 v1 backfill state).
        await _insert_edge(s, agent_id, c_a, ep_a, "chunk", "episode")
        await s.commit()

    first_created, _first_attempted = await d.backfill_orphan_chunks_cross_episode()
    second_created, second_attempted = await d.backfill_orphan_chunks_cross_episode()
    assert first_created >= 1, "first run must create edges"
    assert second_created == 0, (
        f"second run must be a no-op (idempotent), created {second_created}"
    )
    assert second_attempted == [], (
        f"second run must report no attempted chunks (all already linked), "
        f"got {second_attempted}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_finder_excludes_null_embedding_chunks(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1 (codex round-2 P2): chunks without embeddings can never
    produce cross-episode edges (both link queries require embedding
    NOT NULL). The finder must exclude them so they don't occupy the
    LIMIT window forever."""
    agent_id = f"test-f070-1-nullemb-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        emb = await mock_embeddings.embed("topic")
        null_emb_chunk = await _insert_chunk(
            s, agent_id, ep_a, 0, "missing embedding", None,
        )
        ok_chunk = await _insert_chunk(s, agent_id, ep_b, 0, "ok content", emb)
        await _insert_edge(s, agent_id, null_emb_chunk, ep_a, "chunk", "episode")
        await _insert_edge(s, agent_id, ok_chunk, ep_b, "chunk", "episode")
        await s.commit()

    async with db.session() as s:
        candidates = await d.find_chunks_lacking_cross_episode_edges(
            limit=100, session=s,
        )
    candidate_ids = {str(cid) for cid, _content, _ep in candidates}
    assert str(null_emb_chunk) not in candidate_ids, (
        f"NULL-embedded chunk must NOT be returned by finder; got "
        f"{candidate_ids}"
    )
    assert str(ok_chunk) in candidate_ids, (
        f"embedded chunk must be returned by finder; got {candidate_ids}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_finder_honors_exclude_ids(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1 (codex round-3 P1): the finder accepts an ``exclude_ids``
    set so callers can paginate without skipping unprocessed candidates.
    Insert 3 candidates and verify each batch with cumulative exclusion
    returns a previously-unseen row, with the 4th call empty."""
    agent_id = f"test-f070-1-excl-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "ep")
        emb = await mock_embeddings.embed("topic")
        chunk_ids = []
        for i in range(3):
            cid = await _insert_chunk(s, agent_id, ep, i, f"chunk {i}", emb)
            await _insert_edge(s, agent_id, cid, ep, "chunk", "episode")
            chunk_ids.append(cid)
        await s.commit()

    seen: set = set()
    async with db.session() as s:
        for _ in range(3):
            results = await d.find_chunks_lacking_cross_episode_edges(
                limit=1, session=s, exclude_ids=seen,
            )
            assert len(results) == 1, (
                f"expected 1 row with exclude_ids={seen}, got {len(results)}"
            )
            seen.add(results[0][0])
        empty = await d.find_chunks_lacking_cross_episode_edges(
            limit=1, session=s, exclude_ids=seen,
        )
        assert empty == [], f"empty result expected with all excluded, got {empty}"

    assert seen == set(chunk_ids), (
        f"three exclusion-paginated batches must expose each chunk once; "
        f"got {seen} vs expected {set(chunk_ids)}"
    )


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_backfill_visits_every_chunk_even_when_some_link(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """F070.1 (codex round-3 P1): regression for the bug where
    successful batches caused the offset-based pager to skip
    still-unlinked candidates. Scenario: 3 candidates A, B, C.
    A and C have matching cross-episode neighbors (will link);
    B does NOT (hard negative — only same-episode neighbors).
    With ``effective_batch=2`` over multiple batches and
    ``exclude_ids`` tracking, all 3 chunks must be ATTEMPTED — the
    backfill must not exit while B is still un-visited.
    """
    agent_id = f"test-f070-1-visit-all-{uuid4().hex[:8]}"
    settings_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_fact_cross": 0.4,
        "graph_threshold_chunk_chunk_cross": 0.4,
        "chunk_cross_episode_top_k": 10,
    })
    linker = GraphLinker(db, mock_embeddings, settings_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, settings_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "ep A")
        ep_b = await _insert_episode(s, agent_id, "ep B")
        # Three chunks in ep_a. A and C share embedding with a fact in
        # ep_b → both will link cross-episode. B has a unique embedding
        # with no cross-episode neighbor → hard negative.
        emb_shared = await mock_embeddings.embed("shared topic")
        emb_unique = await mock_embeddings.embed("zebra unique content")
        chunk_a = await _insert_chunk(s, agent_id, ep_a, 0, "shared A", emb_shared)
        chunk_b = await _insert_chunk(s, agent_id, ep_a, 1, "zebra B", emb_unique)
        chunk_c = await _insert_chunk(s, agent_id, ep_a, 2, "shared C", emb_shared)
        # Cross-episode fact in ep_b that matches A and C.
        await _insert_fact_with_episode(
            s, agent_id, "shared topic content", emb_shared, ep_b,
        )
        for cid, ep in [(chunk_a, ep_a), (chunk_b, ep_a), (chunk_c, ep_a)]:
            await _insert_edge(s, agent_id, cid, ep, "chunk", "episode")
        await s.commit()

    # Simulate the script's loop with effective_batch=2 + exclude_ids tracking.
    attempted: set = set()
    total_created = 0
    seen_attempted: list = []
    for _ in range(5):  # safety cap
        created, attempted_ids = await d.backfill_orphan_chunks_cross_episode(
            max_count=2, exclude_ids=attempted,
        )
        if not attempted_ids:
            break
        attempted.update(attempted_ids)
        seen_attempted.extend(attempted_ids)
        total_created += created

    attempted_str = {str(x) for x in attempted}
    expected = {str(chunk_a), str(chunk_b), str(chunk_c)}
    assert attempted_str == expected, (
        f"every candidate must be attempted at least once across batches; "
        f"got {attempted_str} vs expected {expected} (created={total_created})"
    )


# ---------------------------------------------------------------------------
# 2026-07-12 F053 remediation — restore_episode_anchor_edges
# ---------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_restore_is_complete_scoped_idempotent_and_prune_safe(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """The full F053 damage shape, plus the invariants around it:

    Agent A fixture:
      - LIVE closed episode: 2 chunks, 1 active fact, 1 inactive fact,
        1 decision recorded inside its session window, 1 fact with NULL
        source_episode_id (must contribute nothing).
      - DEAD (trivial) episode: 1 chunk, 1 active fact (all skipped).
    Agent B fixture: identical minimal live shape (1 chunk) — must be
    untouched by agent A's run and excluded from A's dry-run counts.

    Asserts: dry_run counts == real-run counts and dry_run writes
    nothing; restored rows have exact endpoints, weight 1.0,
    extraction_method='deterministic'; re-run inserts 0 (idempotent);
    and — the invariant this whole plan exists for — running
    _phase_prune_dead_edges AFTER the restore deletes none of the
    restored edges (episode_dead_sql and episode_live_sql stay
    complements)."""
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock

    from nous.events import EventBus
    from nous.handlers.sleep_handler import SleepHandler
    from nous.heart import Heart

    # The discussed_in leg is gated by the episode<->decision rollout flag
    # (codex r4), which defaults off. This test asserts the leg's output, so it
    # states the premise explicitly rather than inheriting a default.
    settings.decision_session_id_enabled = True

    agent_a = f"f053-ra-{uuid4().hex[:8]}"
    agent_b = f"f053-rb-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    started = now - timedelta(hours=1)
    in_window = now - timedelta(minutes=30)
    # session_id is NOT agent-namespaced in prod (heartbeat-<hex> /
    # subtask-<hex> are generated identically per agent), so agent A and
    # agent B deliberately share one here.
    shared_session = f"f053-session-{uuid4().hex[:8]}"
    decision_id = uuid4()

    async with db.session() as fs:
        for aid in (agent_a, agent_b):
            await fs.execute(text(
                "INSERT INTO nous_system.agents (id, name) VALUES "
                "(:aid, 'x') ON CONFLICT (id) DO NOTHING"
            ), {"aid": aid})
        await fs.commit()

    async with db.session() as fs:
        ep_live = await _insert_lifecycle_episode(
            fs, agent_a, "live closed episode", active=False, ended_at=now,
            outcome="success", session_id=shared_session, started_at=started,
        )
        ep_dead = await _insert_lifecycle_episode(
            fs, agent_a, "trivial discard", active=False, ended_at=None,
            outcome=None,
        )
        ep_b = await _insert_lifecycle_episode(
            fs, agent_b, "agent B closed episode", active=False, ended_at=now,
            outcome="success", session_id=shared_session, started_at=started,
        )
        chunk_l1 = await _insert_chunk(fs, agent_a, ep_live, 0, "chunk one", None)
        chunk_l2 = await _insert_chunk(fs, agent_a, ep_live, 1, "chunk two", None)
        await _insert_chunk(fs, agent_a, ep_dead, 0, "dead chunk", None)
        await _insert_chunk(fs, agent_b, ep_b, 0, "agent B chunk", None)

        async def _fact(aid, eid, active):
            fid = uuid4()
            await fs.execute(text(
                "INSERT INTO heart.facts "
                "(id, agent_id, content, active, source_episode_id) "
                "VALUES (:id, :aid, 'restore fact fixture', :a, :eid)"
            ), {"id": fid, "aid": aid, "a": active, "eid": eid})
            return fid

        fact_live = await _fact(agent_a, ep_live, True)
        await _fact(agent_a, ep_live, False)   # inactive — skipped
        await _fact(agent_a, ep_dead, True)    # dead parent — skipped
        await _fact(agent_a, None, True)       # NULL FK — contributes nothing
        await fs.execute(text(
            "INSERT INTO brain.decisions "
            "(id, agent_id, description, confidence, category, stakes, "
            " session_id, created_at) "
            "VALUES (:id, :aid, 'restore decision fixture', 0.8, "
            "        'process', 'low', :sid, :ts)"
        ), {
            "id": decision_id, "aid": agent_a, "sid": shared_session,
            "ts": in_window,
        })
        # Codex PR #557 P2, restated for the session_id join: session_id is
        # NOT agent-namespaced, so a decision owned by agent B in the SAME
        # session must be SKIPPED, not materialized as a cross-agent
        # discussed_in edge. Only `d.agent_id = ep.agent_id` prevents that.
        cross_agent_decision = uuid4()
        await fs.execute(text(
            "INSERT INTO brain.decisions "
            "(id, agent_id, description, confidence, category, stakes, "
            " session_id, created_at) "
            "VALUES (:id, :aid, 'agent B decision', 0.8, 'process', 'low', "
            "        :sid, :ts)"
        ), {
            "id": cross_agent_decision, "aid": agent_b,
            "sid": shared_session, "ts": in_window,
        })
        # Same session + same agent, but recorded AFTER the episode closed —
        # outside the window, so it must not produce an edge either.
        out_of_window_decision = uuid4()
        await fs.execute(text(
            "INSERT INTO brain.decisions "
            "(id, agent_id, description, confidence, category, stakes, "
            " session_id, created_at) "
            "VALUES (:id, :aid, 'after the episode closed', 0.8, 'process', "
            "        'low', :sid, :ts)"
        ), {
            "id": out_of_window_decision, "aid": agent_a,
            "sid": shared_session, "ts": now + timedelta(hours=1),
        })
        await fs.commit()

    linker = GraphLinker(db, mock_embeddings, settings, agent_a)
    densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent_a)

    expected = {"part_of": 2, "extracted_from": 1, "discussed_in": 1}

    # dry_run: report without writing, agent-scoped
    dry = await densifier.restore_episode_anchor_edges(dry_run=True)
    assert dry == expected
    async with db.session() as vs:
        n = (await vs.execute(text(
            "SELECT count(*) FROM brain.graph_edges "
            "WHERE agent_id IN (:a, :b)"
        ), {"a": agent_a, "b": agent_b})).scalar()
    assert n == 0, "dry_run must not write"

    # real run
    created = await densifier.restore_episode_anchor_edges()
    assert created == expected

    async with db.session() as vs:
        rows = (await vs.execute(text(
            "SELECT source_id, target_id, relation, weight, "
            "       extraction_method, agent_id "
            "FROM brain.graph_edges "
            "WHERE agent_id IN (:a, :b)"
        ), {"a": agent_a, "b": agent_b})).all()
    assert all(r.agent_id == agent_a for r in rows), "agent B must be untouched"
    by_rel: dict = {}
    for r in rows:
        by_rel.setdefault(r.relation, []).append(r)
    assert {r.source_id for r in by_rel["part_of"]} == {chunk_l1, chunk_l2}
    assert all(r.target_id == ep_live for r in by_rel["part_of"])
    assert by_rel["extracted_from"][0].source_id == fact_live
    assert by_rel["extracted_from"][0].target_id == ep_live
    assert by_rel["discussed_in"][0].source_id == ep_live
    assert by_rel["discussed_in"][0].target_id == decision_id
    assert all(
        float(r.weight) == 1.0 and r.extraction_method == "deterministic"
        for r in rows
    )

    # idempotent re-run
    again = await densifier.restore_episode_anchor_edges()
    assert again == {"part_of": 0, "extracted_from": 0, "discussed_in": 0}

    # restore → prune interplay: the prune must NOT delete what the
    # restore just wrote (dead/live predicates stay complements).
    handler_settings = Settings()
    object.__setattr__(handler_settings, "agent_id", agent_a)
    object.__setattr__(handler_settings, "dead_edge_pruning_enabled", True)
    object.__setattr__(handler_settings, "dead_edge_pruning_max_per_cycle", 1000)
    heart = Heart(db, handler_settings, embedding_provider=mock_embeddings)
    bus = MagicMock(spec=EventBus)
    bus.on = MagicMock()
    bus.emit = AsyncMock()
    handler = SleepHandler(AsyncMock(), heart, handler_settings, bus, AsyncMock())
    assert await handler._phase_prune_dead_edges({}) is True
    async with db.session() as vs:
        n_after = (await vs.execute(text(
            "SELECT count(*) FROM brain.graph_edges WHERE agent_id = :a"
        ), {"a": agent_a})).scalar()
    assert n_after == sum(expected.values()), (
        "prune deleted restored edges — dead/live predicates drifted"
    )
    await heart.close()


@pytest.mark.postgres_only
async def test_discussed_in_leg_is_gated_by_the_rollout_flag(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """With the flag off, the restore emits no episode->decision edges.

    Codex r4: DeliberationProtocol.start sets session_id unconditionally, so
    without this gate the densifier would emit discussed_in edges for the 87
    existing matchable prod decisions while the flag still claimed the
    correlation was dark. These edges also do not revert with the commit --
    they permanently de-orphan their decisions out of backfill_orphan_decisions.
    """
    settings.decision_session_id_enabled = False
    agent = f"f053-gate-{uuid4().hex[:8]}"
    session_id = f"f053-gate-session-{uuid4().hex[:8]}"
    now = datetime.now(UTC)
    started = now - timedelta(hours=1)
    ep = uuid4()
    dec = uuid4()

    try:
        async with db.session() as s:
            await s.execute(text(
                "INSERT INTO nous_system.agents (id, name) "
                "VALUES (:aid, 'x') ON CONFLICT (id) DO NOTHING"
            ), {"aid": agent})
            await s.execute(text(
                "INSERT INTO heart.episodes "
                "(id, agent_id, summary, started_at, ended_at, active, "
                " session_id, tags) "
                "VALUES (:id, :aid, 'gate fixture', :st, :en, true, :sid, '{}')"
            ), {"id": ep, "aid": agent, "st": started,
                "en": started + timedelta(minutes=30), "sid": session_id})
            await s.execute(text(
                "INSERT INTO brain.decisions "
                "(id, agent_id, description, confidence, category, stakes, "
                " session_id, created_at) "
                "VALUES (:id, :aid, 'gated', 0.5, 'process', 'low', :sid, :ts)"
            ), {"id": dec, "aid": agent, "sid": session_id,
                "ts": started + timedelta(minutes=5)})
            await s.commit()

        linker = GraphLinker(db, mock_embeddings, settings, agent)
        densifier = GraphDensifier(db, linker, mock_embeddings, settings, agent)
        counts = await densifier.restore_episode_anchor_edges(
            dry_run=True,
        )
        assert counts.get("discussed_in", 0) == 0, counts

        settings.decision_session_id_enabled = True
        counts_on = await densifier.restore_episode_anchor_edges(
            dry_run=True,
        )
        assert counts_on.get("discussed_in", 0) == 1, counts_on
    finally:
        async with db.session() as cs:
            await cs.execute(text(
                "DELETE FROM brain.graph_edges WHERE agent_id = :a"
            ), {"a": agent})
            await cs.execute(text(
                "DELETE FROM brain.decisions WHERE agent_id = :a"
            ), {"a": agent})
            await cs.execute(text(
                "DELETE FROM heart.episodes WHERE agent_id = :a"
            ), {"a": agent})
            await cs.execute(text(
                "DELETE FROM nous_system.agents WHERE id = :a"
            ), {"a": agent})
            await cs.commit()


# ---------------------------------------------------------------------------
# PR-J1 graph hygiene: edge orientation (J-4), one row per same-type pair
# (C3), and the orphan window that moves past unlinkable orphans (J-7).
# ---------------------------------------------------------------------------


class TestOrient:
    """``_orient`` returns ``(src_type, src_id, dst_type, dst_id, relation)``
    oriented the way ``_RELATION_MAP`` defines the relation."""

    def test_orient_fact_chunk_is_chunk_to_fact(self):
        from nous.brain.graph_densifier import _orient

        f, c = uuid4(), uuid4()
        assert _orient("fact", f, "chunk", c) == ("chunk", c, "fact", f, "summarized_by")

    def test_orient_decision_fact_is_fact_to_decision(self):
        from nous.brain.graph_densifier import _orient

        d, f = uuid4(), uuid4()
        assert _orient("decision", d, "fact", f) == ("fact", f, "decision", d, "evidence_for")

    def test_orient_keeps_an_order_already_in_the_map(self):
        from nous.brain.graph_densifier import _orient

        f, e = uuid4(), uuid4()
        assert _orient("fact", f, "episode", e) == ("fact", f, "episode", e, "extracted_from")

    def test_orient_unmapped_pair_keeps_input_order(self):
        from nous.brain.graph_densifier import _orient

        c, d = uuid4(), uuid4()
        assert _orient("chunk", c, "decision", d) == ("chunk", c, "decision", d, "related_to")

    def test_orient_same_type_is_canonical_by_id(self):
        from nous.brain.graph_densifier import _orient

        a, b = sorted([uuid4(), uuid4()], key=str)
        expected = ("fact", a, "fact", b, "related_to")
        assert _orient("fact", a, "fact", b) == expected
        assert _orient("fact", b, "fact", a) == expected


class _ConstEmbedder:
    """Embeds every text to one fixed unit vector, so every cosine is 1.0."""

    def __init__(self, vec: list[float]) -> None:
        self._vec = vec

    async def embed(self, text: str, fail_fast: bool = False) -> list[float]:
        return list(self._vec)

    async def embed_batch(self, texts: list[str], fail_fast: bool = False) -> list[list[float]]:
        return [list(self._vec) for _ in texts]

    async def close(self) -> None:
        pass


async def _pair_edges(db, agent_id: str, a, b) -> list:
    """Every edge between ``a`` and ``b``, in either direction."""
    async with db.session() as s:
        return (await s.execute(text(
            "SELECT source_id, source_type, target_id, target_type, relation, "
            "       weight, extraction_method, ltp_count "
            "FROM brain.graph_edges WHERE agent_id = :a "
            "  AND ((source_id = :x AND target_id = :y) "
            "    OR (source_id = :y AND target_id = :x))"
        ), {"a": agent_id, "x": a, "y": b})).all()


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_type_backfill_writes_fact_to_decision_for_decision_orphan(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-4: a decision orphan linked to a fact is stored fact -> decision
    ``evidence_for`` (the map's direction, and the event-time linker's), with
    each id written under its own type."""
    agent_id = f"test-j1-xtype-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    emb = _ConstEmbedder(vec)
    s_local = settings.model_copy(update={"ce_backfill_enabled": False})
    linker = GraphLinker(db, emb, s_local, agent_id)
    d = GraphDensifier(db, linker, emb, s_local, agent_id)

    async with db.session() as s:
        dec = await _insert_decision(s, agent_id, "choose postgres for the store", vec)
        fact = await _insert_fact(s, agent_id, "postgres is the chosen store", vec)
        # The fact is linked already, so only the decision is an orphan.
        await _insert_edge(s, agent_id, fact, uuid4(), "fact", "fact")
        await s.commit()

    await d.backfill_orphan_decisions(max_count=5)

    rows = await _pair_edges(db, agent_id, dec, fact)
    assert [(r.source_type, r.source_id, r.target_type, r.target_id, r.relation)
            for r in rows] == [("fact", fact, "decision", dec, "evidence_for")]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cluster_bridge_chunk_hub_uses_related_to(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-4: a bridge between a chunk hub and a fact hub is ``related_to``
    (a cosine bridge is not the structural ``summarized_by``), chunk -> fact."""
    agent_id = f"test-j1-bridge-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    emb = _ConstEmbedder(vec)
    linker = GraphLinker(db, emb, settings, agent_id)
    d = GraphDensifier(db, linker, emb, settings, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "bridge episode")
        chunk = await _insert_chunk(s, agent_id, ep, 0, "the deploy runbook chunk", vec)
        fact = await _insert_fact(s, agent_id, "the deploy runbook lives in ops", vec)
        # Two 3-node components; the chunk and the fact are their hubs.
        await _insert_edge(s, agent_id, chunk, uuid4(), "chunk", "chunk")
        await _insert_edge(s, agent_id, chunk, uuid4(), "chunk", "chunk")
        await _insert_edge(s, agent_id, fact, uuid4(), "fact", "fact")
        await _insert_edge(s, agent_id, fact, uuid4(), "fact", "fact")
        await s.commit()

    assert await d.discover_clusters() == 1

    rows = await _pair_edges(db, agent_id, chunk, fact)
    assert [(r.source_type, r.source_id, r.target_type, r.target_id, r.relation)
            for r in rows] == [("chunk", chunk, "fact", fact, "related_to")]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_same_type_backfill_writes_one_edge_per_pair(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """C3: two orphan facts that find each other in one cycle store ONE
    ``related_to`` row, source < target by id, not one row per direction."""
    agent_id = f"test-j1-pair-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    emb = _ConstEmbedder(vec)
    linker = GraphLinker(db, emb, settings, agent_id)
    d = GraphDensifier(db, linker, emb, settings, agent_id)

    async with db.session() as s:
        a = await _insert_fact(s, agent_id, "the build cache lives on the nvme disk", vec)
        b = await _insert_fact(s, agent_id, "the nvme disk holds the build cache", vec)
        await s.commit()

    await d.backfill_orphan_facts(max_count=10)

    lo, hi = sorted([a, b], key=str)
    rows = await _pair_edges(db, agent_id, a, b)
    assert [(r.source_id, r.target_id, r.relation) for r in rows] == [
        (lo, hi, "related_to"),
    ]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_intra_episode_siblings_write_one_edge_per_pair(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """C3: processing every sibling of an episode stores each chunk pair once,
    in id order, written by ONE side: the lower-id sibling of the pass. With
    tinyHippo-Lite on (prod), a second write would hit ON CONFLICT and count
    a re-derivation, so no pair, cosine (c0-c2) or adjacent, starts with an
    ltp_count."""
    agent_id = f"test-j1-sib-{uuid4().hex[:8]}"
    s_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_chunk_intra": 0.5,
        "tinyhippo_lite_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, s_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, s_local, agent_id)

    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "sibling episode")
        same = await mock_embeddings.embed(f"{agent_id}-same")
        other = await mock_embeddings.embed(f"{agent_id}-other")
        c0 = await _insert_chunk(s, agent_id, ep, 0, "chunk zero", same)
        c1 = await _insert_chunk(s, agent_id, ep, 1, "chunk one", other)
        c2 = await _insert_chunk(s, agent_id, ep, 2, "chunk two", same)
        await s.commit()

    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id, target_id, extraction_method, ltp_count "
            "FROM brain.graph_edges WHERE agent_id = :a "
            "  AND source_type = 'chunk' AND target_type = 'chunk'"
        ), {"a": agent_id})).all()
    got = {frozenset((r.source_id, r.target_id)): r for r in rows}
    assert len(rows) == 3, f"one row per chunk pair, got {len(rows)}"
    assert all(str(r.source_id) < str(r.target_id) for r in rows)
    assert got[frozenset((c0, c1))].extraction_method == "deterministic"
    assert got[frozenset((c1, c2))].extraction_method == "deterministic"
    cosine = got[frozenset((c0, c2))]
    assert cosine.extraction_method == "inferred"
    assert [r.ltp_count for r in rows] == [0, 0, 0]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_appended_chunk_links_to_an_already_linked_lower_id_sibling(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """N2 guard: a chunk appended to an episode whose older chunk is already
    linked (so not an orphan, never processed again) still gets its pair,
    even when the older chunk has the lower id. Only a lower-id sibling in
    the same pass is left to write the pair."""
    agent_id = f"test-j1-append-{uuid4().hex[:8]}"
    s_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, s_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, s_local, agent_id)

    old_id, new_id = sorted([uuid4(), uuid4()], key=str)
    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "episode that grows")
        for cid, idx in ((old_id, 0), (new_id, 1)):
            await s.execute(text("""
                INSERT INTO heart.episode_chunks
                    (id, agent_id, episode_id, chunk_index, content, embedding)
                VALUES (:id, :a, :ep, :idx, :c, NULL)
            """), {"id": cid, "a": agent_id, "ep": ep, "idx": idx, "c": f"chunk {idx}"})
        # The older chunk was linked in an earlier cycle.
        await _insert_edge(s, agent_id, old_id, ep, "chunk", "episode")
        await s.commit()

    await d.backfill_orphan_chunks()

    rows = await _pair_edges(db, agent_id, old_id, new_id)
    assert [(r.source_id, r.target_id, r.extraction_method) for r in rows] == [
        (old_id, new_id, "deterministic"),
    ]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_intra_episode_pair_survives_an_interrupted_pass(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Codex P2 on #846: siblings A < B < C (by id) are fetched C, A, B
    (newest first) and an interrupt stops the pass after C and A. B must
    not lose B-C: a pair is left only to a chunk the pass has not reached,
    which then stays an orphan and writes its pairs in the next pass."""
    agent_id = f"test-j1-intr-sib-{uuid4().hex[:8]}"
    s_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_chunk_intra": 0.5,
        "tinyhippo_lite_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, s_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, s_local, agent_id)

    a, b, c = sorted([uuid4(), uuid4(), uuid4()], key=str)
    vec = await mock_embeddings.embed(agent_id)
    now = datetime.now(UTC)
    async with db.session() as s:
        ep = await _insert_episode(s, agent_id, "interrupted episode")
        # Indexes make A-B and B-C adjacent, A-C a cosine pair; created_at
        # makes the fetch order C, A, B.
        for cid, idx, age in ((a, 0, 1), (b, 1, 2), (c, 2, 0)):
            await s.execute(text("""
                INSERT INTO heart.episode_chunks
                    (id, agent_id, episode_id, chunk_index, content, embedding, created_at)
                VALUES (:id, :a, :ep, :idx, :c, CAST(:e AS vector), :t)
            """), {
                "id": cid, "a": agent_id, "ep": ep, "idx": idx, "c": f"chunk {idx}",
                "e": "[" + ",".join(str(v) for v in vec) + "]",
                "t": now - timedelta(minutes=age),
            })
        await s.commit()

    real_link = d._link_chunk_to_intra_episode_chunks
    calls: list = []

    async def _link_then_interrupt(chunk_id, *args, **kwargs):
        calls.append(chunk_id)
        created = await real_link(chunk_id, *args, **kwargs)
        if len(calls) == 2:
            d._interrupted = True
        return created

    d._link_chunk_to_intra_episode_chunks = _link_then_interrupt
    await d.backfill_orphan_chunks()
    assert calls == [c, a]

    d._interrupted = False
    await d.backfill_orphan_chunks()

    async with db.session() as s:
        rows = (await s.execute(text(
            "SELECT source_id, target_id, ltp_count FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_type = 'chunk' AND target_type = 'chunk'"
        ), {"a": agent_id})).all()
        b_part_of = (await s.execute(text(
            "SELECT count(*) FROM brain.graph_edges "
            "WHERE agent_id = :a AND source_id = :b AND relation = 'part_of'"
        ), {"a": agent_id, "b": b})).scalar_one()
    assert sorted((r.source_id, r.target_id) for r in rows) == sorted(
        [(a, b), (a, c), (b, c)], key=str,
    )
    assert [r.ltp_count for r in rows] == [0, 0, 0]
    assert b_part_of == 1


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_same_type_pass_writes_each_pair_once_and_later_rederivation_counts(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Codex P2 on #846: two orphan facts of one pass that find each other
    write their pair once, so with tinyHippo-Lite on the edge starts at
    ltp_count 0. Finding the pair again in a later pass still counts."""
    agent_id = f"test-j1-pass-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    emb = _ConstEmbedder(vec)
    s_local = settings.model_copy(update={"tinyhippo_lite_enabled": True})
    linker = GraphLinker(db, emb, s_local, agent_id)
    d = GraphDensifier(db, linker, emb, s_local, agent_id)

    content_b = "the nvme disk holds the build cache"
    async with db.session() as s:
        a = await _insert_fact(s, agent_id, "the build cache lives on the nvme disk", vec)
        b = await _insert_fact(s, agent_id, content_b, vec)
        await s.commit()

    await d.backfill_orphan_facts(max_count=10)

    rows = await _pair_edges(db, agent_id, a, b)
    assert [(r.relation, r.ltp_count) for r in rows] == [("related_to", 0)]

    async with db.session() as s:
        await d._backfill_same_type("fact", b, content_b, s)
        await s.commit()

    rows = await _pair_edges(db, agent_id, a, b)
    assert [(r.relation, r.ltp_count) for r in rows] == [("related_to", 1)]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_pass_writes_each_pair_once(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Same class in the F070.1 cross-episode pass: two chunks of one pass
    that find each other write the pair once (ltp_count 0 with
    tinyHippo-Lite on)."""
    agent_id = f"test-j1-xpass-{uuid4().hex[:8]}"
    s_local = settings.model_copy(update={
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "graph_threshold_chunk_chunk_cross": 0.4,
        "chunk_cross_episode_top_k": 10,
        "tinyhippo_lite_enabled": True,
    })
    linker = GraphLinker(db, mock_embeddings, s_local, agent_id)
    d = GraphDensifier(db, linker, mock_embeddings, s_local, agent_id)

    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "episode A")
        ep_b = await _insert_episode(s, agent_id, "episode B")
        emb = await mock_embeddings.embed(agent_id)
        c_a = await _insert_chunk(s, agent_id, ep_a, 0, "topic content A", emb)
        c_b = await _insert_chunk(s, agent_id, ep_b, 0, "topic content B", emb)
        await _insert_edge(s, agent_id, c_a, ep_a, "chunk", "episode")
        await _insert_edge(s, agent_id, c_b, ep_b, "chunk", "episode")
        await s.commit()

    await d.backfill_orphan_chunks_cross_episode()

    rows = await _pair_edges(db, agent_id, c_a, c_b)
    assert [(r.relation, r.ltp_count) for r in rows] == [("related_to", 0)]


# J-7: the orphan window. The spies record which orphans each cycle visits;
# linking itself is stubbed out, so every orphan stays unlinkable.


def _spy_on_linking(d: GraphDensifier, *, interrupt_after: int | None = None) -> list:
    """Replace the per-orphan linkers with spies and return the visit log of
    ``(entity_type, orphan_id)``. ``interrupt_after`` raises the interrupt flag
    once that many orphans were visited."""
    visits: list = []

    async def _same(entity_type, orphan_id, content, session, ce_stats=None, **kwargs):
        visits.append((entity_type, orphan_id))
        if interrupt_after is not None and len(visits) >= interrupt_after:
            d._interrupted = True
        return 0

    async def _cross(*args, **kwargs):
        return 0

    d._backfill_same_type = _same
    d._backfill_cross_type = _cross
    return visits


async def _insert_aged_facts(db, embedder, agent_id: str, n: int) -> list:
    """``n`` embedded orphan facts, newest first (fact i is i minutes old)."""
    now = datetime.now(UTC)
    ids = []
    async with db.session() as s:
        for i in range(n):
            fid = uuid4()
            vec = await embedder.embed(f"{agent_id}-{i}")
            await s.execute(text("""
                INSERT INTO heart.facts (id, agent_id, content, active, embedding, created_at)
                VALUES (:id, :a, :c, true, CAST(:e AS vector), :t)
            """), {
                "id": fid, "a": agent_id, "c": f"orphan fact number {i}",
                "e": "[" + ",".join(str(v) for v in vec) + "]",
                "t": now - timedelta(minutes=i),
            })
            ids.append(fid)
        await s.commit()
    return ids


def _plain_densifier(db, settings, embedder, agent_id: str, **overrides) -> GraphDensifier:
    s_local = settings.model_copy(update=overrides) if overrides else settings
    linker = GraphLinker(db, embedder, s_local, agent_id)
    return GraphDensifier(db, linker, embedder, s_local, agent_id)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_find_orphans_exclude_ids_skips_attempted(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    agent_id = f"test-j1-excl-{uuid4().hex[:8]}"
    f = await _insert_aged_facts(db, mock_embeddings, agent_id, 4)
    d = _plain_densifier(db, settings, mock_embeddings, agent_id)

    async with db.session() as s:
        orphans = await d.find_orphans("fact", 10, s, exclude_ids={f[0], f[1]})

    assert [oid for oid, _ in orphans] == [f[2], f[3]]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_backfill_visits_older_orphans_when_newest_unlinkable(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-7: when the newest orphans never link, the next cycle visits the
    older ones instead of the same newest window again."""
    agent_id = f"test-j1-starve-{uuid4().hex[:8]}"
    f = await _insert_aged_facts(db, mock_embeddings, agent_id, 5)
    d = _plain_densifier(db, settings, mock_embeddings, agent_id)
    visits = _spy_on_linking(d)

    await d.backfill_orphan_facts(max_count=3)
    assert [oid for _, oid in visits] == f[:3]
    visits.clear()

    await d.backfill_orphan_facts(max_count=3)
    assert [oid for _, oid in visits] == f[3:]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_orphan_window_wraps_and_restarts_newest_first(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-7: once the window is exhausted (fewer orphans left than the cap),
    the next cycle starts newest-first again. The cycle reports the orphans
    it visited and the wraps under underscore keys (not edge counts)."""
    agent_id = f"test-j1-wrap-{uuid4().hex[:8]}"
    f = await _insert_aged_facts(db, mock_embeddings, agent_id, 5)
    d = _plain_densifier(
        db, settings, mock_embeddings, agent_id, graph_backfill_max_facts=3,
    )
    visits = _spy_on_linking(d)

    seen_per_cycle, reported = [], []
    for _ in range(3):
        visits.clear()
        result = await d.run_backfill_cycle()
        seen_per_cycle.append([oid for etype, oid in visits if etype == "fact"])
        reported.append((result.get("_orphans_visited"), result.get("_orphan_window_wraps")))

    assert seen_per_cycle == [f[:3], f[3:], f[:3]]
    assert reported == [(3, 0), (2, 1), (3, 0)]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_orphan_seen_set_not_shared_across_entity_types(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-7: each entity type keeps its own window, so exhausting the decision
    window does not restart the fact window."""
    agent_id = f"test-j1-types-{uuid4().hex[:8]}"
    f = await _insert_aged_facts(db, mock_embeddings, agent_id, 3)
    async with db.session() as s:
        await _insert_decision(
            s, agent_id, "a lone decision", await mock_embeddings.embed(agent_id),
        )
        await s.commit()
    d = _plain_densifier(db, settings, mock_embeddings, agent_id)
    visits = _spy_on_linking(d)

    await d.backfill_orphan_facts(max_count=2)
    await d.backfill_orphan_decisions(max_count=2)  # exhausts its own window
    visits.clear()
    await d.backfill_orphan_facts(max_count=2)

    assert [oid for _, oid in visits] == [f[2]]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_interrupted_cycle_marks_only_processed_and_keeps_window(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """J-7 / C4: an interrupted cycle marks only the orphans it processed and
    does not clear the window, so the next cycle resumes at the first orphan
    it did not reach."""
    agent_id = f"test-j1-intr-{uuid4().hex[:8]}"
    f = await _insert_aged_facts(db, mock_embeddings, agent_id, 2)
    d = _plain_densifier(db, settings, mock_embeddings, agent_id)
    visits = _spy_on_linking(d, interrupt_after=1)

    await d.backfill_orphan_facts(max_count=3)
    assert [oid for _, oid in visits] == [f[0]]

    d._interrupted = False
    visits.clear()
    await d.backfill_orphan_facts(max_count=3)
    assert [oid for _, oid in visits] == [f[1]]


# ---------------------------------------------------------------------------
# PR-J3: the F070.1 cross-episode chunk pass on the live sleep cycle, behind
# chunk_cross_episode_live_enabled (default off).
# ---------------------------------------------------------------------------


def _live_densifier(db, settings, embedder, agent_id: str, **overrides) -> GraphDensifier:
    """Densifier with chunk consolidation on and the live cross pass as asked."""
    update = {
        "chunk_consolidation_enabled": True,
        "graph_backfill_enabled": True,
        "chunk_cross_episode_top_k": 10,
    }
    update.update(overrides)
    s_local = settings.model_copy(update=update)
    linker = GraphLinker(db, embedder, s_local, agent_id)
    return GraphDensifier(db, linker, embedder, s_local, agent_id)


async def _insert_cross_candidates(db, embedder, agent_id: str, vecs: list) -> list:
    """One episode per vector, each with one chunk that already has a
    non-cross edge (so it is a cross-episode candidate, not a v1 orphan).
    Chunk i is i minutes old, newest first."""
    now = datetime.now(UTC)
    chunks = []
    async with db.session() as s:
        for i, vec in enumerate(vecs):
            ep = await _insert_episode(s, agent_id, f"cross candidate episode {i}")
            cid = uuid4()
            await s.execute(text("""
                INSERT INTO heart.episode_chunks
                    (id, agent_id, episode_id, chunk_index, content, embedding, created_at)
                VALUES (:id, :a, :ep, 0, :c, CAST(:e AS vector), :t)
            """), {
                "id": cid, "a": agent_id, "ep": ep, "c": f"cross candidate chunk {i}",
                "e": "[" + ",".join(str(float(v)) for v in vec) + "]",
                "t": now - timedelta(minutes=i),
            })
            await _insert_edge(s, agent_id, cid, ep, "chunk", "episode")
            chunks.append(cid)
        await s.commit()
    return chunks


def _spy_on_cross_linking(d: GraphDensifier) -> list:
    """Record which chunks the cross-episode pass visits; link nothing."""
    visits: list = []

    async def _chunks(chunk_id, source_episode_id, threshold, top_k, session, **kwargs):
        visits.append(chunk_id)
        return 0

    async def _facts(chunk_id, source_episode_id, threshold, top_k, session):
        return 0

    d._link_chunk_to_cross_episode_chunks = _chunks
    d._link_chunk_to_cross_episode_facts = _facts
    return visits


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_runs_cross_episode_pass_when_live_flag_on(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    agent_id = f"test-j3-on-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    c_a, c_b = await _insert_cross_candidates(db, mock_embeddings, agent_id, [vec, vec])
    d = _live_densifier(
        db, settings, mock_embeddings, agent_id,
        chunk_cross_episode_live_enabled=True,
        graph_threshold_chunk_chunk_cross=0.4,
    )

    result = await d.run_backfill_cycle()

    assert result.get("chunks_cross_episode", 0) >= 1
    rows = await _pair_edges(db, agent_id, c_a, c_b)
    assert [r.relation for r in rows] == ["related_to"]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_skips_cross_episode_pass_when_live_flag_off(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    agent_id = f"test-j3-off-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    c_a, c_b = await _insert_cross_candidates(db, mock_embeddings, agent_id, [vec, vec])
    d = _live_densifier(
        db, settings, mock_embeddings, agent_id, graph_threshold_chunk_chunk_cross=0.4,
    )

    result = await d.run_backfill_cycle()

    assert result.get("chunks_cross_episode") == 0
    assert await _pair_edges(db, agent_id, c_a, c_b) == []


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_live_pass_respects_its_cap(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """The live pass visits at most chunk_cross_episode_live_max chunks per
    cycle (not the script's graph_backfill_max_chunks_cross_episode)."""
    agent_id = f"test-j3-cap-{uuid4().hex[:8]}"
    vecs = [await mock_embeddings.embed(f"{agent_id}-{i}") for i in range(3)]
    chunks = await _insert_cross_candidates(db, mock_embeddings, agent_id, vecs)
    d = _live_densifier(
        db, settings, mock_embeddings, agent_id,
        chunk_cross_episode_live_enabled=True, chunk_cross_episode_live_max=2,
    )
    visits = _spy_on_cross_linking(d)

    await d.run_backfill_cycle()

    assert visits == chunks[:2]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_live_pass_skips_attempted_and_wraps(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Same window as J-7: chunks visited without a cross edge are skipped
    until the window is exhausted, then the next cycle starts newest-first."""
    agent_id = f"test-j3-wrap-{uuid4().hex[:8]}"
    vecs = [await mock_embeddings.embed(f"{agent_id}-{i}") for i in range(3)]
    chunks = await _insert_cross_candidates(db, mock_embeddings, agent_id, vecs)
    d = _live_densifier(
        db, settings, mock_embeddings, agent_id,
        chunk_cross_episode_live_enabled=True, chunk_cross_episode_live_max=2,
    )
    visits = _spy_on_cross_linking(d)

    per_cycle = []
    for _ in range(3):
        visits.clear()
        await d.run_backfill_cycle()
        per_cycle.append(list(visits))

    assert per_cycle == [chunks[:2], chunks[2:], chunks[:2]]


class _SpySession:
    """Wraps an AsyncSession and records every statement it executes."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session
        self.statements: list = []

    async def execute(self, stmt, params=None, *args, **kwargs):
        self.statements.append((str(stmt), params))
        return await self._s.execute(stmt, params, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._s, name)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_chunk_query_can_use_the_hnsw_index(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """C9: the chunk -> chunk neighbour query orders by distance to a bound
    vector, so the HNSW index can serve its ORDER BY. (An ORDER BY on two
    columns of a join cannot use it.) Which plan wins depends on table size,
    so the plan is read with seq scans and sorts disabled: the HNSW scan is
    then the only cheap way to deliver the order."""
    agent_id = f"test-j3-plan-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    c_a, _ = await _insert_cross_candidates(db, mock_embeddings, agent_id, [vec, vec])
    d = _live_densifier(db, settings, mock_embeddings, agent_id)

    async with db.session() as s:
        ep = (await s.execute(text(
            "SELECT episode_id FROM heart.episode_chunks WHERE id = :i"
        ), {"i": c_a})).scalar_one()
        spy = _SpySession(s)
        await d._link_chunk_to_cross_episode_chunks(c_a, ep, 0.99, 10, spy)
        query, params = next(
            (q, p) for q, p in spy.statements
            if "heart.episode_chunks" in q and "ORDER BY" in q
        )
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        await s.execute(text("SET LOCAL enable_sort = off"))
        plan = "\n".join(
            r[0] for r in (await s.execute(text("EXPLAIN " + query), params)).all()
        )
        await s.rollback()

    assert "idx_episode_chunks_embedding" in plan, plan


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_queries_keep_default_ef_search_and_reset(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """C8: the neighbour queries run at pgvector's default ef_search (a wider
    horizon sends the planner back to a seq scan on this table) with the
    strict_order iterative scan, and leave the transaction at the defaults
    even when an earlier query had widened it."""
    agent_id = f"test-j3-ef-{uuid4().hex[:8]}"
    vec = await mock_embeddings.embed(agent_id)
    c_a, _ = await _insert_cross_candidates(db, mock_embeddings, agent_id, [vec, vec])
    d = _live_densifier(db, settings, mock_embeddings, agent_id)

    async with db.session() as s:
        ep = (await s.execute(text(
            "SELECT episode_id FROM heart.episode_chunks WHERE id = :i"
        ), {"i": c_a})).scalar_one()
        await s.execute(text("SET LOCAL hnsw.ef_search = 100"))
        spy = _SpySession(s)
        await d._link_chunk_to_cross_episode_chunks(c_a, ep, 0.99, 10, spy)
        await d._link_chunk_to_cross_episode_facts(c_a, ep, 0.99, 10, spy)
        ef = (await s.execute(text("SELECT current_setting('hnsw.ef_search')"))).scalar_one()
        it = (await s.execute(text("SELECT current_setting('hnsw.iterative_scan')"))).scalar_one()
        # pgvector's own default: off before 1.0.0, strict_order since.
        default_scan = (await s.execute(text(
            "SELECT boot_val FROM pg_settings WHERE name = 'hnsw.iterative_scan'"
        ))).scalar_one()
        await s.rollback()

    sets = [q for q, _ in spy.statements if q.startswith("SET LOCAL hnsw.")]
    assert "SET LOCAL hnsw.ef_search = 40" in sets
    assert "SET LOCAL hnsw.iterative_scan = strict_order" in sets
    assert not any("ef_search = " in q and not q.endswith("= 40") for q in sets)
    assert (ef, it) == ("40", default_scan)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_chunk_found_past_same_episode_horizon(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Guard for the HNSW rewrite: 120 same-episode siblings sit nearer to
    the chunk than its cross-episode matches, filling a 40-candidate horizon
    that the episode filter then empties. The iterative scan must keep going
    and still find a match. Seq scans and sorts are off so the HNSW path
    runs (on a small table an exact scan would win and hide the horizon).
    HNSW search is approximate in both directions, so the siblings are three
    times the horizon (a few unreachable ones cannot leave it room for a
    match) and the three matches go in first (a crowded cluster can leave a
    late match without incoming links)."""
    agent_id = f"test-j3-horizon-{uuid4().hex[:8]}"
    base = await mock_embeddings.embed(f"{agent_id}-base")
    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "episode with many siblings")
        ep_b = await _insert_episode(s, agent_id, "episode with the matches")
        matches = set()
        for j in range(3):
            match_vec = await mock_embeddings.embed_near(
                f"{agent_id}-base", noise=0.01 + j * 0.001,
            )
            matches.add(await _insert_chunk(s, agent_id, ep_b, j, f"match {j}", match_vec))
        probe = await _insert_chunk(s, agent_id, ep_a, 0, "probe chunk", base)
        for i in range(120):
            # Distinct vectors: pgvector's HNSW stores identical vectors as one
            # element, which would widen the horizon in tuples.
            sibling = await mock_embeddings.embed_near(
                f"{agent_id}-base", noise=0.001 + i * 0.00001,
            )
            await _insert_chunk(s, agent_id, ep_a, i + 1, f"sibling {i}", sibling)
        await s.commit()
    d = _live_densifier(db, settings, mock_embeddings, agent_id)

    async with db.session() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        await s.execute(text("SET LOCAL enable_sort = off"))
        created = await d._link_chunk_to_cross_episode_chunks(probe, ep_a, 0.5, 5, s)
        await s.commit()

    assert created >= 1
    async with db.session() as s:
        linked = {
            r.other for r in (await s.execute(text(
                "SELECT CASE WHEN source_id = :p THEN target_id ELSE source_id END AS other "
                "FROM brain.graph_edges WHERE agent_id = :a AND relation = 'related_to' "
                "  AND (source_id = :p OR target_id = :p)"
            ), {"a": agent_id, "p": probe})).all()
        }
    assert linked and linked <= matches


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_cross_episode_fact_found_past_same_episode_horizon(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """The chunk -> fact twin of the guard above: 120 facts from the chunk's
    own episode sit nearer than a fact from another episode. The fact query
    can use the facts HNSW index too, so the iterative scan must get past
    them and still find a match (three, inserted first, as above)."""
    agent_id = f"test-j3-fhorizon-{uuid4().hex[:8]}"
    base = await mock_embeddings.embed(f"{agent_id}-base")
    async with db.session() as s:
        ep_a = await _insert_episode(s, agent_id, "episode with many facts")
        ep_b = await _insert_episode(s, agent_id, "episode with the matching facts")
        matches = set()
        for j in range(3):
            match_vec = await mock_embeddings.embed_near(
                f"{agent_id}-base", noise=0.01 + j * 0.001,
            )
            matches.add(await _insert_fact_with_episode(
                s, agent_id, f"matching fact {j}", match_vec, ep_b,
            ))
        probe = await _insert_chunk(s, agent_id, ep_a, 0, "probe chunk", base)
        for i in range(120):
            near = await mock_embeddings.embed_near(
                f"{agent_id}-base", noise=0.001 + i * 0.00001,
            )
            await _insert_fact_with_episode(s, agent_id, f"same-episode fact {i}", near, ep_a)
        await s.commit()
    d = _live_densifier(db, settings, mock_embeddings, agent_id)

    async with db.session() as s:
        await s.execute(text("SET LOCAL enable_seqscan = off"))
        await s.execute(text("SET LOCAL enable_sort = off"))
        created = await d._link_chunk_to_cross_episode_facts(probe, ep_a, 0.5, 5, s)
        await s.commit()

    assert created >= 1
    async with db.session() as s:
        linked = {
            r.target_id for r in (await s.execute(text(
                "SELECT target_id FROM brain.graph_edges WHERE agent_id = :a "
                "  AND source_id = :p AND relation = 'summarized_by'"
            ), {"a": agent_id, "p": probe})).all()
        }
    assert linked and linked <= matches


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_run_backfill_cycle_survives_a_failing_cross_episode_pass(
    db, settings, mock_embeddings, _fix_stale_relation_constraint,
):
    """Review P2 on #850: an error in the live cross-episode pass is logged
    and counted as 0 edges; the cycle still runs its later passes, so the
    sleep phase still records what the earlier passes committed."""
    agent_id = f"test-j3-fail-{uuid4().hex[:8]}"
    d = _live_densifier(
        db, settings, mock_embeddings, agent_id, chunk_cross_episode_live_enabled=True,
    )

    async def _boom(*args, **kwargs):
        raise RuntimeError("neighbour query failed")

    d._cross_episode_pass = _boom

    result = await d.run_backfill_cycle()

    assert result["chunks_cross_episode"] == 0
    assert "_happened_before" in result
    assert "_co_mention" in result
