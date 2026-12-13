"""Recall quality B: linked decisions weighed by the query, rare keys first in the keyed leg.

Linked decisions: ``run_recall_pipeline`` over a real ``Brain`` (real ``neighbors``
and ``query_cosines``) on rows committed under a per-test agent id; the seeds come
from a mocked Heart and the query embedder returns e1, so a row embedded as
``c*e1 + sqrt(1-c^2)*e_k`` has cosine ``c`` to the query (the F106 harness).

Keyed leg: ``FactManager.fetch_by_entity_keys`` and the pipeline on facts committed
with per-test key names, so other tests' rows cannot change a key's count.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from test_f106_path_a_associative_gate import _Embedder, _fact, _vec  # noqa: E402  (test-local helper reuse)
from test_retrieval_pipeline import _make_heart, _make_settings  # noqa: E402

from nous.api.retrieval_pipeline import run_recall_pipeline
from nous.brain.brain import Brain
from nous.config import Settings
from nous.heart.schemas import RecallResult
from nous.observability.retrieval_trace import RetrievalTrace
from nous.storage.models import Decision, Fact, FactEntityKey, GraphEdge

# ---------------------------------------------------------------------------
# Linked decisions (Stage 2)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def world(db):
    agent = f"rqb-{uuid.uuid4().hex[:8]}"
    settings = Settings(_env_file=None).model_copy(update={"agent_id": agent})
    w = SimpleNamespace(agent_id=agent, db=db, brain=Brain(database=db, settings=settings), axis=2)
    yield w
    w.brain.embeddings = None
    await w.brain.close()
    async with db.session() as s:
        for model in (GraphEdge, Fact, Decision):
            await s.execute(delete(model).where(model.agent_id == agent))
        await s.commit()


async def _decision(world, cos_q: float | None, label: str) -> uuid.UUID:
    world.axis += 1
    did = uuid.uuid4()
    async with world.db.session() as s:
        await s.execute(
            text(
                "INSERT INTO brain.decisions (id, agent_id, description, confidence, category, stakes) "
                "VALUES (:id, :a, :d, 0.8, 'process', 'low')"
            ),
            {"id": did, "a": world.agent_id, "d": f"{label} {did}"},
        )
        if cos_q is not None:
            await s.execute(
                text("UPDATE brain.decisions SET embedding = CAST(:v AS vector) WHERE id = :id"),
                {"v": _vec(cos_q, world.axis), "id": did},
            )
        await s.commit()
    return did


async def _seed_fact(world, cos_q: float) -> uuid.UUID:
    world.axis += 1
    async with world.db.session() as s:
        fid = await _fact(s, world.agent_id, cos_q, world.axis, "seed")
        await s.commit()
    return fid


async def _link(world, fact_id: uuid.UUID, decision_id: uuid.UUID, weight: float = 0.9) -> None:
    async with world.db.session() as s:
        await s.execute(
            text(
                "INSERT INTO brain.graph_edges (source_id, target_id, source_type, target_type, agent_id, "
                "relation, weight, auto_linked, extraction_method) "
                "VALUES (:s, :t, 'fact', 'decision', :a, 'related_to', :w, true, 'inferred')"
            ),
            {"s": fact_id, "t": decision_id, "a": world.agent_id, "w": weight},
        )
        await s.commit()


async def _recall(world, seeds: list[uuid.UUID], **switches):
    settings = _make_settings()
    settings.graph_neighbor_seed_score_enabled = True
    settings.graph_inferred_edge_penalty = 1.0
    settings.graph_associative_query_gate_seed_min = 0.19
    for key, value in switches.items():
        setattr(settings, key, value)
    embedder = _Embedder()
    world.brain.embeddings = embedder
    heart = _make_heart(
        recall_results=[RecallResult(type="fact", id=sid, summary="seed", score=0.8) for sid in seeds]
    )
    tr = RetrievalTrace(query="q")
    results, _stats = await run_recall_pipeline(
        query="q", heart=heart, brain=world.brain, settings=settings, limit=10, memory_types=["fact"], trace=tr,
        rerank_by_score=True,
    )
    return results, tr, embedder


@pytest_asyncio.fixture
async def linked(world):
    """Seed S1 (cos 0.8) linked to U (unrelated, cos 0.05) and R (related, cos 0.6);
    seed S2 (cos 0.8) linked to N (no embedding); Stage 2 takes two decisions per
    seed. None of them is reachable except through a link."""
    s1, s2 = await _seed_fact(world, 0.8), await _seed_fact(world, 0.8)
    ids = {
        "U": await _decision(world, 0.05, "rehearsal note"),
        "R": await _decision(world, 0.6, "related decision"),
        "N": await _decision(world, None, "unembedded decision"),
    }
    await _link(world, s1, ids["U"])
    await _link(world, s1, ids["R"])
    await _link(world, s2, ids["N"])
    return [s1, s2], ids


def _decision_scores(results) -> dict[uuid.UUID, float]:
    return {r.id: r.score for r in results if r.type == "decision"}


@pytest.mark.postgres_only
class TestLinkedDecisionRelevance:
    async def test_switch_off_is_unchanged_and_embeds_nothing(self, world, linked):
        seed, _ids = linked
        absent, tr_a, emb_a = await _recall(world, seed)
        off, tr_o, emb_o = await _recall(
            world, seed,
            recall_deep_linked_decision_relevance_enabled=False,
            recall_deep_linked_decision_min_similarity=0.5,
        )
        assert [(r.id, r.type, r.score) for r in off] == [(r.id, r.type, r.score) for r in absent]
        assert emb_a.calls == emb_o.calls == 0
        assert tr_o.to_dict()["expansions"] == tr_a.to_dict()["expansions"]

    async def test_scaling_sinks_the_unrelated_decision_and_keeps_the_related_one(self, world, linked):
        seed, ids = linked
        before = _decision_scores((await _recall(world, seed))[0])
        # Today: all three inherit seed 0.8 x edge 0.9, the unrelated one included.
        assert before[ids["U"]] == pytest.approx(0.72) == before[ids["R"]]
        results, tr, emb = await _recall(world, seed, recall_deep_linked_decision_relevance_enabled=True)
        after = _decision_scores(results)
        assert emb.calls == 1
        # seed_relative factor = cos(decision, q) / cos(seed, q).
        assert after[ids["U"]] == pytest.approx(0.72 * 0.05 / 0.8, abs=1e-4)
        assert after[ids["R"]] == pytest.approx(0.72 * 0.6 / 0.8, abs=1e-4)
        # No embedding: kept unscaled, and visible in the trace as a null cosine.
        assert after[ids["N"]] == pytest.approx(0.72)
        exp = {e["neighbor_id"]: e for e in tr.to_dict()["expansions"] if e["stage"] == "stage2_heart_graph"}
        assert "query_cosine" not in exp[str(ids["N"])]  # serialized only when set
        assert exp[str(ids["N"])]["query_gate_factor"] == 1.0
        assert exp[str(ids["U"])]["query_cosine"] == pytest.approx(0.05, abs=1e-4)
        order = [r.id for r in results]
        assert order.index(ids["R"]) < order.index(ids["U"])

    async def test_hard_cutoff_drops_the_unrelated_one_and_keeps_the_link_only_related_one(self, world, linked):
        seed, ids = linked
        results, tr, _emb = await _recall(
            world, seed,
            recall_deep_linked_decision_relevance_enabled=True,
            recall_deep_linked_decision_min_similarity=0.2,
        )
        got = {r.id for r in results}
        assert ids["U"] not in got
        assert ids["R"] in got  # relevant and reachable only through the link
        assert ids["N"] in got  # no vector: never dropped by the cutoff
        cand = {c["id"]: c for c in tr.to_dict()["candidates"]}
        assert cand[str(ids["U"])]["disposition"] == "below_floor"
        assert cand[str(ids["U"])]["disposition_stage"] == "linked_decision_min_similarity"


# ---------------------------------------------------------------------------
# Keyed leg: rare keys first, common keys give way
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def keyed_corpus(heart):
    """Per-test keys: ``common`` on 30 facts (newest), ``mid`` on 5, ``rare`` on 2
    (oldest). Contents share no words with the queries and carry no embedding, so
    only the keyed leg can find them."""
    tag = uuid.uuid4().hex[:8]
    keys = {"common": f"commonname{tag}", "mid": f"midthing{tag}", "rare": f"rarething{tag}"}
    sizes = {"common": 30, "mid": 5, "rare": 2}
    base = datetime.now(UTC)
    ids: dict[str, list[uuid.UUID]] = {k: [] for k in keys}
    minute = 0
    async with heart.db.session() as s:
        for name in ("common", "mid", "rare"):  # newest first
            for _ in range(sizes[name]):
                fid = uuid.uuid4()
                ids[name].append(fid)
                minute += 1
                s.add(Fact(
                    id=fid, agent_id=heart.agent_id, active=True,
                    content=f"Unrelated filler line {tag} {minute}.",
                    learned_at=base - timedelta(minutes=minute),
                ))
        await s.flush()
        for name, fids in ids.items():
            for fid in fids:
                s.add(FactEntityKey(fact_id=fid, entity_key=keys[name], agent_id=heart.agent_id))
        await s.commit()
    yield SimpleNamespace(keys=keys, ids=ids, tag=tag)
    async with heart.db.session() as s:
        all_ids = [fid for fids in ids.values() for fid in fids]
        await s.execute(delete(FactEntityKey).where(FactEntityKey.fact_id.in_(all_ids)))
        await s.execute(delete(Fact).where(Fact.id.in_(all_ids)))
        await s.commit()


@pytest.mark.postgres_only
class TestKeyedRareFirst:
    async def test_off_keeps_recency_order(self, heart, keyed_corpus):
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        rows = await heart.facts.fetch_by_entity_keys([k["common"], k["rare"]], limit=8, track=False)
        assert [r.id for r in rows] == ids["common"][:8]

    async def test_rarest_key_first_and_common_gives_way(self, heart, keyed_corpus):
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        rows = await heart.facts.fetch_by_entity_keys(
            [k["common"], k["mid"], k["rare"]], limit=8, track=False, common_key_limit=25,
        )
        assert [r.id for r in rows] == ids["rare"] + ids["mid"]  # rarest, then recency; common left out

    async def test_lone_common_key_is_kept(self, heart, keyed_corpus):
        # A lookup of only that name (one person) still gets its facts, newest first.
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        rows = await heart.facts.fetch_by_entity_keys([k["common"]], limit=8, track=False, common_key_limit=25)
        assert [r.id for r in rows] == ids["common"][:8]

    async def test_lone_rare_key_works(self, heart, keyed_corpus):
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        rows = await heart.facts.fetch_by_entity_keys([k["rare"]], limit=8, track=False, common_key_limit=25)
        assert [r.id for r in rows] == ids["rare"]

    async def test_limit_counts_before_exclusions(self, heart, keyed_corpus):
        # Excluding 10 common facts leaves 20 <= 25, but the key is still common.
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        rows = await heart.facts.fetch_by_entity_keys(
            [k["common"], k["rare"]], limit=8, track=False, common_key_limit=25,
            exclude_fact_ids=ids["common"][:10],
        )
        assert [r.id for r in rows] == ids["rare"]

    async def test_pipeline_common_facts_come_in_through_no_path(self, heart, settings, keyed_corpus):
        k, ids = keyed_corpus.keys, keyed_corpus.ids
        brain = Brain(database=heart.db, settings=settings)
        try:
            query = f"What about {k['common']} and {k['rare']}?"
            base = settings.model_copy(update={"keyed_fact_leg_enabled": True, "keyed_fact_leg_rounds": 2})
            off, _ = await run_recall_pipeline(query, heart, brain, base)
            assert set(ids["common"]) & {r.id for r in off}  # today the common facts come in
            on_settings = base.model_copy(update={"keyed_fact_leg_rare_first_enabled": True})
            on, _ = await run_recall_pipeline(query, heart, brain, on_settings)
            got = {r.id for r in on}
            assert not set(ids["common"]) & got
            assert set(ids["rare"]) <= got
        finally:
            await brain.close()
