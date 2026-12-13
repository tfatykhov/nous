"""Graph fixes 2026-12-13 (Codex GRAPH-FIXES-DESIGN-REVIEW), four switches, all off by default:

- ``graph_skip_inactive_walk_enabled`` (the guard): spreading and the untyped one-hop window walk only through facts
  and procedures that are active rows of the agent;
- ``graph_prune_keep_history_enabled`` (retention, only with the guard): the dead-edge prune keeps fact-to-fact
  ``contradicts`` and ``happened_before``;
- ``graph_adjacency_max_per_pair_enabled``: the adjacency boost counts a pair once, by its heaviest row;
- ``graph_contradiction_veto_enabled``: no positive link between a conflicting pair in the boost, one-hop, spreading or
  the recall touch, and Stage 5 checks each served end on its own.

Each switch off is today's behaviour (the spreading SQL snapshot pins the text). Nodes of a type with no row check
(decision) are bare UUIDs; ``graph_edges`` has no foreign key.
"""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from spreading_v2_helpers import SNAPSHOT, insert_edge, render
from sqlalchemy import text

from nous.api.retrieval_pipeline import (
    PipelineResult,
    _apply_graph_adjacency_boost,
    _contradiction_select,
    _record_recall_reactivation,
)
from nous.brain.brain import Brain
from nous.brain.spreading_activation import spreading_activation_search
from nous.config import Settings
from nous.events import EventBus
from nous.handlers.sleep_handler import SleepHandler

FLAGS = (
    "graph_skip_inactive_walk_enabled",
    "graph_prune_keep_history_enabled",
    "graph_adjacency_max_per_pair_enabled",
    "graph_contradiction_veto_enabled",
)


def _settings(agent: str = "x", **over: Any) -> Settings:
    return Settings(_env_file=None, agent_id=agent, **over)


def _agent() -> str:
    return f"ghist-{uuid4().hex[:8]}"


async def _fact(session, agent: str, *, active: bool = True) -> UUID:
    fid = uuid4()
    await session.execute(
        text("INSERT INTO heart.facts (id, agent_id, content, active) VALUES (:i, :a, :c, :act)"),
        {"i": str(fid), "a": agent, "c": f"fact {fid}", "act": active},
    )
    return fid


async def _proc(session, agent: str, *, active: bool = True) -> UUID:
    pid = uuid4()
    await session.execute(
        text("INSERT INTO heart.procedures (id, agent_id, name, active) VALUES (:i, :a, :n, :act)"),
        {"i": str(pid), "a": agent, "n": f"proc {pid}", "act": active},
    )
    return pid


async def _ff(session, agent: str, src: UUID, tgt: UUID, relation: str = "related_to", **kw: Any) -> None:
    await insert_edge(session, agent, src, tgt, relation=relation, src_type="fact", tgt_type="fact", **kw)


class _Db:
    """``db.session()`` yields the test's rollback session (so code under test sees the fixture rows)."""

    def __init__(self, session) -> None:
        self._session = session

    @contextlib.asynccontextmanager
    async def session(self):
        yield self._session


def test_every_switch_defaults_off():
    s = _settings()
    assert [getattr(s, f) for f in FLAGS] == [False] * 4


async def test_spreading_sql_with_every_switch_off_is_the_snapshot():
    off = _settings(**dict.fromkeys(FLAGS, False))
    assert await render(off) == SNAPSHOT.read_text(encoding="utf-8")
    on = await render(_settings(graph_skip_inactive_walk_enabled=True, graph_contradiction_veto_enabled=True))
    assert "heart.facts lf" in on and "ce.relation = 'contradicts'" in on and "WHERE (seeds.node_type" in on


# ---- spreading -----------------------------------------------------------------------------------------------------


async def _spread(session, agent: str, seeds, **flags: Any) -> dict[UUID, int]:
    rows = await spreading_activation_search(session, agent, seeds, _settings(agent, **flags), limit=100)
    return {r[0]: r[3] for r in rows}


@pytest.mark.postgres_only
async def test_spreading_guard_stops_at_a_dead_intermediate(session):
    agent = _agent()
    s, d, t = await _fact(session, agent), await _fact(session, agent, active=False), await _fact(session, agent)
    await _ff(session, agent, s, d)
    await _ff(session, agent, d, t)
    seeds = [(s, "fact", 0.8)]
    assert await _spread(session, agent, seeds) == {s: 0, d: 1, t: 2}
    assert await _spread(session, agent, seeds, graph_skip_inactive_walk_enabled=True) == {s: 0}


@pytest.mark.postgres_only
async def test_spreading_guard_drops_stale_seeds_missing_and_foreign_ends_but_not_other_types(session):
    agent = _agent()
    stale, y = await _fact(session, agent, active=False), await _fact(session, agent)
    await _ff(session, agent, stale, y)
    assert y in await _spread(session, agent, [(stale, "fact", 0.8)])
    assert await _spread(session, agent, [(stale, "fact", 0.8)], graph_skip_inactive_walk_enabled=True) == {}

    s, t = await _fact(session, agent), await _fact(session, agent)
    missing, foreign = uuid4(), await _fact(session, "someone-else")
    for mid in (missing, foreign):
        await _ff(session, agent, s, mid)
        await _ff(session, agent, mid, t)
    got = await _spread(session, agent, [(s, "fact", 0.8)], graph_skip_inactive_walk_enabled=True)
    assert got == {s: 0}

    # a decision whose id is also a retired fact's id is still a decision: the check is typed
    reused = await _fact(session, agent, active=False)
    d0, d2 = uuid4(), uuid4()
    await insert_edge(session, agent, d0, reused)
    await insert_edge(session, agent, reused, d2)
    got = await _spread(session, agent, [(d0, "decision", 0.8)], graph_skip_inactive_walk_enabled=True)
    assert got.get(d2) == 2

    # a retired procedure stops the walk too
    dp, dq = uuid4(), uuid4()
    p = await _proc(session, agent, active=False)
    await insert_edge(session, agent, dp, p, tgt_type="procedure")
    await insert_edge(session, agent, p, dq, src_type="procedure")
    got = await _spread(session, agent, [(dp, "decision", 0.8)], graph_skip_inactive_walk_enabled=True)
    assert got == {dp: 0}


@pytest.mark.postgres_only
async def test_spreading_guard_leaves_dead_edges_out_of_a_hubs_fan_count(session):
    agent = _agent()
    s, h = uuid4(), uuid4()
    leaves = [uuid4() for _ in range(10)]
    await insert_edge(session, agent, s, h)
    for leaf in leaves:
        await insert_edge(session, agent, h, leaf)
    for _ in range(5):
        await insert_edge(session, agent, h, await _fact(session, agent, active=False), tgt_type="fact")
    fan = {"spreading_fan_normalisation_enabled": True}

    async def leaf_act(**flags: Any) -> float:
        rows = await spreading_activation_search(
            session, agent, [(s, "decision", 0.8)], _settings(agent, **fan, **flags), limit=100
        )
        return {r[0]: r[2] for r in rows}[leaves[0]]

    assert await leaf_act() == pytest.approx(0.8 * 0.5 * 0.5 * (10 / 16) ** 0.5)
    assert await leaf_act(graph_skip_inactive_walk_enabled=True) == pytest.approx(0.8 * 0.5 * 0.5 * (10 / 11) ** 0.5)


@pytest.mark.postgres_only
async def test_spreading_veto_skips_positive_edges_of_a_conflicting_pair(session):
    agent = _agent()
    s, a, b = await _fact(session, agent), await _fact(session, agent), await _fact(session, agent)
    await _ff(session, agent, s, a)
    await _ff(session, agent, a, b)
    await _ff(session, agent, b, a, "contradicts")  # reverse direction to the positive edge
    seeds = [(s, "fact", 0.8)]
    assert b in await _spread(session, agent, seeds)
    assert await _spread(session, agent, seeds, graph_contradiction_veto_enabled=True) == {s: 0, a: 1}


# ---- one-hop (Brain._neighbors) ------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_one_hop_guard_keeps_retired_neighbours_out_of_the_window(db, session):
    agent = _agent()
    n, live = await _fact(session, agent), await _fact(session, agent)
    for _ in range(5):
        await _ff(session, agent, n, await _fact(session, agent, active=False), weight=0.9)
    await _ff(session, agent, n, live, weight=0.5)
    nxt = await _fact(session, agent)
    await _ff(session, agent, n, nxt, "happened_before", method="deterministic", weight=0.4)

    async def ids(limit: int, **flags: Any) -> list[UUID]:
        brain = Brain(database=db, settings=_settings(agent, **flags))
        return [r.id for r in await brain.neighbors(n, "fact", limit=limit, session=session)]

    assert await ids(1) == []  # the 3-row window is all retired facts, which the resolver then drops
    assert await ids(1, graph_skip_inactive_walk_enabled=True) == [live]
    assert await ids(5, graph_skip_inactive_walk_enabled=True) == [live, nxt]  # happened_before is still walked


@pytest.mark.postgres_only
async def test_one_hop_veto_drops_a_conflicting_neighbour_but_not_an_explicit_relation(db, session):
    agent = _agent()
    n, p, q = await _fact(session, agent), await _fact(session, agent), await _fact(session, agent)
    await _ff(session, agent, n, p, weight=0.9)
    await _ff(session, agent, p, n, "contradicts")
    await _ff(session, agent, n, q, weight=0.5)

    async def ids(relation: str | None = None, **flags: Any) -> set[UUID]:
        brain = Brain(database=db, settings=_settings(agent, **flags))
        return {r.id for r in await brain.neighbors(n, "fact", relation=relation, session=session)}

    assert await ids() == {p, q}
    assert await ids(graph_contradiction_veto_enabled=True) == {q}
    assert await ids("related_to", graph_contradiction_veto_enabled=True) == {p, q}


# ---- adjacency boost and recall touch ------------------------------------------------------------------------------


def _results(*ids: UUID, kind: str = "fact") -> list[PipelineResult]:
    return [PipelineResult(id=i, type=kind, description="x", score=1.0) for i in ids]  # type: ignore[arg-type]


async def _boost(session, agent: str, ids: tuple[UUID, ...], kind: str = "fact", **flags: Any) -> dict[UUID, float]:
    brain = SimpleNamespace(agent_id=agent, settings=_settings(agent, **flags), db=_Db(session))
    out = await _apply_graph_adjacency_boost(brain, _results(*ids, kind=kind), alpha=1.0)  # type: ignore[arg-type]
    return {r.id: r.score for r in out}


@pytest.mark.postgres_only
async def test_max_per_pair_counts_a_refines_and_related_to_pair_once(session):
    agent = _agent()
    a, b, c = uuid4(), uuid4(), uuid4()
    await _ff(session, agent, a, b, "refines", weight=0.8)
    await _ff(session, agent, a, b, weight=0.9)
    await _ff(session, agent, b, a, weight=0.7)  # reverse copy of the same pair
    await _ff(session, agent, b, c, weight=0.9)
    off = await _boost(session, agent, (a, b, c))
    assert off == pytest.approx({a: 1 + 2.4 / 3.3, b: 2.0, c: 1 + 0.9 / 3.3})
    on = await _boost(session, agent, (a, b, c), graph_adjacency_max_per_pair_enabled=True)
    assert on == pytest.approx({a: 1.5, b: 2.0, c: 1.5})


@pytest.mark.postgres_only
async def test_veto_removes_a_conflicting_pair_from_the_boost_even_for_a_deterministic_conflict(session):
    agent = _agent()
    a, b, c = uuid4(), uuid4(), uuid4()
    await _ff(session, agent, a, b, weight=0.9)
    await _ff(session, agent, b, a, "contradicts", method="deterministic")
    await _ff(session, agent, c, a, weight=0.5)
    ids = (a, b, c)
    assert await _boost(session, agent, ids) == pytest.approx({a: 2.0, b: 1 + 0.9 / 1.4, c: 1 + 0.5 / 1.4})
    on = {"graph_contradiction_veto_enabled": True, "graph_adjacency_boost_exclude_deterministic": True}
    assert await _boost(session, agent, ids, **on) == pytest.approx({a: 2.0, b: 1.0, c: 2.0})


@pytest.mark.postgres_only
async def test_a_three_decision_group_with_one_conflicting_pair(session):
    agent = _agent()
    d1, d2, d3 = uuid4(), uuid4(), uuid4()
    for x, y in ((d1, d2), (d2, d3), (d1, d3)):
        await insert_edge(session, agent, x, y, weight=0.9)
    await insert_edge(session, agent, d3, d1, relation="contradicts")
    off = await _boost(session, agent, (d1, d2, d3), kind="decision")
    assert off[d1] == off[d2] == off[d3]  # all three equally linked: the first stays first
    on = await _boost(session, agent, (d1, d2, d3), kind="decision", graph_contradiction_veto_enabled=True)
    assert on == pytest.approx({d1: 1.5, d2: 2.0, d3: 1.5})  # the one linked to both, without the conflict, wins


@pytest.mark.postgres_only
async def test_veto_keeps_a_conflicting_pair_out_of_the_recall_touch(session):
    agent = _agent()
    a, b, c = uuid4(), uuid4(), uuid4()
    await _ff(session, agent, a, b)
    await _ff(session, agent, a, b, "contradicts")
    await _ff(session, agent, a, c)
    await _ff(session, agent, c, b, "part_of", method="deterministic")

    async def touched(**flags: Any) -> set[tuple[str, str, str]]:
        brain = SimpleNamespace(agent_id=agent, settings=_settings(agent, **flags), db=_Db(session))
        with patch("nous.brain.tinyhippo_lite.record_recall_touches") as rec:
            await _record_recall_reactivation(brain, _results(a, b, c))  # type: ignore[arg-type]
        return set(rec.call_args.args[0])

    assert await touched() == {(str(a), str(b), "related_to"), (str(a), str(c), "related_to")}
    assert await touched(graph_contradiction_veto_enabled=True) == {(str(a), str(c), "related_to")}


# ---- Stage 5 warnings ----------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_with_the_veto_a_served_end_warns_alone_but_never_about_a_retired_partner(session):
    agent = _agent()
    shown, other, hidden = [await _fact(session, agent) for _ in range(3)]
    retired = await _fact(session, agent, active=False)
    await _ff(session, agent, hidden, shown, "contradicts")  # the partner only its positive link brought in
    await _ff(session, agent, shown, retired, "contradicts")

    async def edges(ids: set[UUID], veto: bool) -> set[tuple[UUID, UUID]]:
        nodes = {(i, "fact") for i in ids}
        rows = (await session.execute(_contradiction_select(agent, nodes, veto=veto))).scalars().all()
        return {(r.source_id, r.target_id) for r in rows}

    assert await edges({shown, other}, veto=False) == set()
    assert await edges({shown, hidden}, veto=False) == {(hidden, shown)}
    assert await edges({shown, other}, veto=True) == {(hidden, shown)}
    assert await edges({shown}, veto=True) == {(hidden, shown)}


# ---- the prune -----------------------------------------------------------------------------------------------------


def _sleep(session, agent: str, **flags: Any) -> SleepHandler:
    settings = _settings(agent, dead_edge_pruning_enabled=True, dead_edge_pruning_max_per_cycle=1000, **flags)
    heart = SimpleNamespace(db=_Db(session))
    bus = MagicMock(spec=EventBus)
    bus.on = MagicMock()
    bus.emit = AsyncMock()
    return SleepHandler(AsyncMock(), heart, settings, bus, AsyncMock())  # type: ignore[arg-type]


async def _relations(session, agent: str) -> list[str]:
    rows = await session.execute(
        text("SELECT relation FROM brain.graph_edges WHERE agent_id = :a ORDER BY relation"), {"a": agent}
    )
    return [r.relation for r in rows]


async def _history_graph(session, agent: str) -> None:
    live, dead = await _fact(session, agent), await _fact(session, agent, active=False)
    await _ff(session, agent, live, dead, "contradicts")
    await _ff(session, agent, dead, live, "happened_before", method="deterministic")
    await _ff(session, agent, live, dead, "refines")  # not kept yet (shortcut in the prune)
    await _ff(session, agent, live, dead)
    await _ff(session, agent, live, uuid4(), "contradicts")  # missing endpoint: still removed


@pytest.mark.postgres_only
@pytest.mark.parametrize(
    ("flags", "kept"),
    [
        ({}, []),
        ({"graph_prune_keep_history_enabled": True}, []),  # rollback: the guard off makes retention ineffective
        ({"graph_skip_inactive_walk_enabled": True}, []),
        (
            {"graph_prune_keep_history_enabled": True, "graph_skip_inactive_walk_enabled": True},
            ["contradicts", "happened_before"],
        ),
    ],
)
async def test_prune_keeps_fact_history_only_with_retention_and_the_guard(session, flags, kept):
    agent = _agent()
    await _history_graph(session, agent)
    stats: dict = {}
    assert await _sleep(session, agent, **flags)._phase_prune_dead_edges(stats) is True
    assert await _relations(session, agent) == kept
    assert stats["dead_edges_missing_endpoint"] == 1


# ---- the rebuild script --------------------------------------------------------------------------------------------


@pytest.mark.postgres_only
async def test_rebuild_script_dry_run_counts_then_adds_once(db):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts/ops/rebuild_contradicts_edges.py"
    spec = importlib.util.spec_from_file_location("rebuild_contradicts_edges", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]

    agent = _agent()
    try:
        async with db.session() as s:
            f = [await _fact(s, agent, active=i % 2 == 0) for i in range(6)]
            sql = text("UPDATE heart.facts SET contradiction_of = :t WHERE id = :i")
            # contradiction_of has a foreign key, so the "missing" fact is another agent's
            foreign = await _fact(s, f"{agent}-other")
            for holder, target in ((f[0], f[1]), (f[2], f[3]), (f[3], f[2]), (f[4], f[4]), (f[5], foreign)):
                await s.execute(sql, {"i": str(holder), "t": str(target)})
            other = await _fact(s, agent)
            await s.execute(sql, {"i": str(other), "t": str(f[0])})
            await _ff(s, agent, f[0], other, "contradicts")  # already linked, reverse direction
            g0, g1 = await _fact(s, agent), await _fact(s, agent)
            await s.execute(sql, {"i": str(g0), "t": str(g1)})
            await _ff(s, agent, g0, g1, "contradicts")  # already linked both ways
            await _ff(s, agent, g1, g0, "contradicts")
            await s.commit()
        conf_sql = text("SELECT id, confidence FROM heart.facts WHERE agent_id = :a")
        async with db.session() as s:
            before = set((await s.execute(conf_sql, {"a": agent})).all())

        dry = await mod.run(db, agent, apply=False)
        assert dry == {
            "pointers": 7,
            "self": 1,
            "missing_fact": 1,
            "already_linked": 3,
            "to_add": 2,
            "added": 0,
            "raced": 0,
            "failed": 0,
            "both_ways": 1,
        }
        applied = await mod.run(db, agent, apply=True)
        assert (applied["to_add"], applied["added"], applied["failed"], applied["both_ways"]) == (2, 2, 0, 1)
        again = await mod.run(db, agent, apply=True)
        assert (again["to_add"], again["added"], again["already_linked"], again["both_ways"]) == (0, 0, 5, 1)
        async with db.session() as s:
            rows = await s.execute(
                text(
                    "SELECT source_id, target_id, weight FROM brain.graph_edges "
                    "WHERE agent_id = :a AND relation = 'contradicts'"
                ),
                {"a": agent},
            )
            got = {(r.source_id, r.target_id, float(r.weight)) for r in rows}
        assert (f[0], f[1], 1.0) in got and len(got) == 5  # one edge for the two pointers at each other
        assert {(f[2], f[3], 1.0), (f[3], f[2], 1.0)} & got
        async with db.session() as s:  # the script touches no confidence
            assert set((await s.execute(conf_sql, {"a": agent})).all()) == before
    finally:
        async with db.session() as s:
            await s.execute(text("DELETE FROM brain.graph_edges WHERE agent_id = :a"), {"a": agent})
            await s.execute(text("UPDATE heart.facts SET contradiction_of = NULL WHERE agent_id = :a"), {"a": agent})
            both = {"a": agent, "b": f"{agent}-other"}
            await s.execute(text("DELETE FROM heart.facts WHERE agent_id IN (:a, :b)"), both)
            await s.commit()


async def test_with_the_veto_one_served_fact_still_reaches_the_rendered_warning():
    # Stage 5 runs for a single served id only with the veto on, and its one-end edge reaches the recall_deep text.
    # The fake session returns the edge whatever the statement says: the SQL is pinned by the test above.
    from nous.api.tools import _format_pipeline_text
    from nous.heart.schemas import RecallResult
    from tests.test_retrieval_pipeline import _FakeContradictionEdge, _make_brain, _make_heart, _make_settings
    from tests.test_retrieval_pipeline import run_recall_pipeline as run

    shown, hidden = uuid4(), uuid4()

    async def warnings(veto: bool) -> list[str]:
        heart = _make_heart(recall_results=[RecallResult(type="fact", id=shown, summary="shown fact", score=0.9)])
        brain = _make_brain(
            neighbors_by_node={},
            contradictions=[_FakeContradictionEdge(hidden, "fact", shown, "fact")],
            decision_results=[],
        )
        settings = _make_settings()
        settings.graph_contradiction_veto_enabled = veto
        results, stats = await run(query="q", heart=heart, brain=brain, settings=settings, limit=10)
        text_out = _format_pipeline_text(results, stats, ["fact"])
        return [line for line in text_out.splitlines() if line.startswith("Warning:")]

    assert await warnings(False) == []
    assert await warnings(True) == [
        f"Warning: fact({str(shown)[:8]}) is contradicted by fact({hidden}), not shown here"
    ]


@pytest.mark.postgres_only
async def test_a_three_decision_group_with_one_conflict_renders_the_vetoed_winner(db):
    # Codex's eval fixture as a test: three near-identical decisions all linked, the oldest and newest in conflict.
    # Grouping keeps the conflicting two apart either way; the veto changes the boost, so the group shows another row.
    from tests.test_recall_decision_grouping import _clear, _decisions, _group, _rows

    agent = _agent()
    descs = ["Hold SOL now", "Hold SOL today", "Hold SOL here"]
    d1, d2, d3 = await _decisions(
        db, agent, [(descs[0], 0, 0, 10, "pending"), (descs[1], 5, 0, 9, "pending"), (descs[2], -5, 0, 8, "pending")]
    )
    try:
        async with db.session() as s:
            for x, y in ((d1, d2), (d2, d3), (d1, d3)):
                await insert_edge(s, agent, x, y, weight=0.9)
            await insert_edge(s, agent, d3, d1, relation="contradicts")
            await s.commit()

        async def rendered(**flags: Any) -> list[UUID]:
            brain = SimpleNamespace(agent_id=agent, settings=_settings(agent, **flags), db=db)
            boosted = await _apply_graph_adjacency_boost(brain, _rows([d1, d2, d3], descs))  # type: ignore[arg-type]
            out, _ = await _group(db, agent, boosted)
            return [r.id for r in out]

        assert await rendered() == [d1, d3]  # equal boosts: the newest stands for its group
        assert await rendered(graph_contradiction_veto_enabled=True) == [d2, d3]
    finally:
        await _clear(db, agent)


# ---- Codex post-merge review of #1073 (2026-12-13) -----------------------------------------------------------------


@pytest.mark.postgres_only
async def test_one_hop_guard_does_not_fan_out_from_a_retired_seed(db, session):
    agent = _agent()
    retired, live = await _fact(session, agent, active=False), await _fact(session, agent)
    await _ff(session, agent, retired, live, "happened_before", method="deterministic")
    foreign = await _fact(session, "someone-else")
    await _ff(session, agent, foreign, live)

    async def ids(seed: UUID, relation: str | None = None, **flags: Any) -> list[UUID]:
        brain = Brain(database=db, settings=_settings(agent, **flags))
        return [r.id for r in await brain.neighbors(seed, "fact", relation=relation, session=session)]

    guard = {"graph_skip_inactive_walk_enabled": True}
    assert await ids(retired) == [live]
    assert await ids(retired, **guard) == []
    assert await ids(foreign, **guard) == []  # another agent's fact is no seed either
    assert await ids(retired, "happened_before", **guard) == [live]  # explicit relation inspection is unchanged


@pytest.mark.postgres_only
async def test_one_hop_guard_with_retired_and_live_facts_and_procedures_both_ways(db, session):
    agent = _agent()
    n = await _fact(session, agent)
    f_out, f_in, p_out, p_in = (await _fact(session, agent), await _fact(session, agent),
                                await _proc(session, agent), await _proc(session, agent))
    await _ff(session, agent, n, f_out, weight=0.5)
    await _ff(session, agent, f_in, n, weight=0.5)
    await insert_edge(session, agent, n, p_out, src_type="fact", tgt_type="procedure", weight=0.5)
    await insert_edge(session, agent, p_in, n, src_type="procedure", tgt_type="fact", weight=0.5)
    for _ in range(2):  # heavier dead rows, both ways: retired facts and procedures, another agent's fact
        await _ff(session, agent, n, await _fact(session, agent, active=False), weight=0.9)
        await _ff(session, agent, await _fact(session, agent, active=False), n, weight=0.9)
        await insert_edge(session, agent, n, await _proc(session, agent, active=False),
                          src_type="fact", tgt_type="procedure", weight=0.9)
        await insert_edge(session, agent, await _proc(session, agent, active=False), n,
                          src_type="procedure", tgt_type="fact", weight=0.9)
        await _ff(session, agent, n, await _fact(session, "someone-else"), weight=0.9)
        await _ff(session, agent, await _fact(session, "someone-else"), n, weight=0.9)
    retired_p = await _proc(session, agent, active=False)
    await insert_edge(session, agent, retired_p, f_out, src_type="procedure", tgt_type="fact")

    async def ids(seed: UUID, seed_type: str, **flags: Any) -> set[UUID]:
        brain = Brain(database=db, settings=_settings(agent, **flags))
        return {r.id for r in await brain.neighbors(seed, seed_type, limit=4, session=session)}

    assert await ids(n, "fact") == set()  # off: the window is all dead rows
    assert await ids(n, "fact", graph_skip_inactive_walk_enabled=True) == {f_out, f_in, p_out, p_in}
    assert await ids(retired_p, "procedure") == {f_out}
    assert await ids(retired_p, "procedure", graph_skip_inactive_walk_enabled=True) == set()


NEIGHBORS_SNAPSHOT = Path(__file__).parent / "fixtures" / "neighbors_sql_default.sql"


async def _neighbors_sql(**flags: Any) -> str:
    from sqlalchemy.dialects import postgresql

    stmts: list[Any] = []

    async def execute(stmt: Any, params: Any = None) -> Any:
        stmts.append(stmt)
        return SimpleNamespace(all=lambda: [])

    brain = Brain(database=None, settings=_settings(**flags))  # type: ignore[arg-type]
    seed = UUID("00000000-0000-0000-0000-0000000000c1")
    await brain.neighbors(seed, "fact", session=SimpleNamespace(execute=execute))  # type: ignore[arg-type]
    (stmt,) = stmts
    return re.sub(r"::[A-Z]+", "", str(stmt.compile(dialect=postgresql.dialect())))


async def test_one_hop_sql_with_every_switch_off_is_the_snapshot():
    assert await _neighbors_sql(**dict.fromkeys(FLAGS, False)) == NEIGHBORS_SNAPSHOT.read_text(encoding="utf-8")
    on = await _neighbors_sql(graph_skip_inactive_walk_enabled=True)
    assert on.count("EXISTS (SELECT") == 8 and "IN (SELECT heart.facts.id" not in on  # correlated, per row


async def _reused_id_graph(session, agent: str) -> tuple[UUID, UUID]:
    """Codex's repro: facts A and B conflict, and decision D, which reuses A's UUID, links positively to B."""
    a, b = await _fact(session, agent), await _fact(session, agent)
    await _ff(session, agent, a, b, "contradicts")
    await insert_edge(session, agent, a, b, tgt_type="fact", weight=0.9)  # (a, decision) -> (b, fact)
    return a, b


ALL_ON = dict.fromkeys(("graph_skip_inactive_walk_enabled", "graph_contradiction_veto_enabled"), True)


@pytest.mark.postgres_only
async def test_a_reused_id_of_another_type_does_not_spread_past_the_veto(session):
    agent = _agent()
    a, b = await _reused_id_graph(session, agent)
    assert b in await _spread(session, agent, [(a, "fact", 0.8)])  # off: today's untyped walk
    assert await _spread(session, agent, [(a, "fact", 0.8)], **ALL_ON) == {a: 0}
    assert b in await _spread(session, agent, [(a, "decision", 0.8)], **ALL_ON)  # D's own link still walks


@pytest.mark.postgres_only
async def test_a_reused_id_of_another_type_stays_out_of_the_fan_count(session):
    agent = _agent()
    s, h = uuid4(), uuid4()
    leaves = [uuid4() for _ in range(10)]
    await insert_edge(session, agent, s, h)
    for leaf in leaves:
        await insert_edge(session, agent, h, leaf)
    for _ in range(5):  # an episode that reuses the hub's id
        await insert_edge(session, agent, h, uuid4(), src_type="episode")
    flags = {"spreading_fan_normalisation_enabled": True, "graph_contradiction_veto_enabled": True}
    rows = await spreading_activation_search(
        session, agent, [(s, "decision", 0.8)], _settings(agent, **flags), limit=100
    )
    assert {r[0]: r[2] for r in rows}[leaves[0]] == pytest.approx(0.8 * 0.5 * 0.5 * (10 / 11) ** 0.5)


@pytest.mark.postgres_only
async def test_a_reused_id_of_another_type_neither_boosts_nor_touches_a_conflicting_pair(session):
    agent = _agent()
    a, b = await _reused_id_graph(session, agent)
    on = {**ALL_ON, "graph_adjacency_max_per_pair_enabled": True}
    assert await _boost(session, agent, (a, b), **on) == pytest.approx({a: 1.0, b: 1.0})
    assert await _boost(session, agent, (a, b), graph_contradiction_veto_enabled=True) == pytest.approx(
        {a: 1.0, b: 1.0}
    )

    brain = SimpleNamespace(agent_id=agent, settings=_settings(agent, **on), db=_Db(session))
    with patch("nous.brain.tinyhippo_lite.record_recall_touches") as rec:
        await _record_recall_reactivation(brain, _results(a, b))  # type: ignore[arg-type]
    assert not rec.called


@pytest.mark.postgres_only
async def test_with_the_veto_stage5_matches_a_served_end_by_type(session):
    agent = _agent()
    a, b = await _reused_id_graph(session, agent)

    async def edges(nodes: set[tuple[UUID, str]], veto: bool) -> set[tuple[UUID, UUID]]:
        rows = (await session.execute(_contradiction_select(agent, nodes, veto=veto))).scalars().all()
        return {(r.source_id, r.target_id) for r in rows}

    assert await edges({(a, "decision")}, veto=True) == set()
    assert await edges({(a, "fact")}, veto=True) == {(a, b)}
    assert await edges({(a, "decision"), (b, "fact")}, veto=False) == {(a, b)}  # off: ids only, as today


def test_stage5_sql_with_the_veto_off_is_unchanged():
    from sqlalchemy.dialects import postgresql

    sql = str(_contradiction_select("x", {(uuid4(), "fact"), (uuid4(), "decision")}, veto=False).compile(
        dialect=postgresql.dialect()
    ))
    sql = re.sub(r"::[A-Z]+", "", sql)  # newer SQLAlchemy (CI) renders bind casts such as ::VARCHAR
    assert sql.endswith(
        "FROM brain.graph_edges \nWHERE brain.graph_edges.agent_id = %(agent_id_1)s AND brain.graph_edges.relation = "
        "%(relation_1)s AND brain.graph_edges.source_id IN (__[POSTCOMPILE_source_id_1]) AND "
        "brain.graph_edges.target_id IN (__[POSTCOMPILE_target_id_1])"
    )
