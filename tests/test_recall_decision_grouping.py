"""recall_deep_decision_grouping: one row per (type, id), then near-duplicate decisions as one line.

Off, the text is the P1 golden. On, the decisions are inserted with hand-built vectors (cosine = cos of the angle
between them) and explicit dates, and ``_group_decisions`` runs against them in Postgres.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.test_recall_deep_precision import D1, GOLDEN, _agent, _row_ids, corpus_settings, render_corpus


def _vec(deg: float, plane: int = 0) -> str:
    v = [0.0] * 1536
    v[2 * plane], v[2 * plane + 1] = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


async def _decisions(db, agent: str, rows: list[tuple]) -> list:
    """Insert (description, angle, plane, day, outcome) rows; return their ids in the same order."""
    ids = [uuid4() for _ in rows]
    async with db.session() as s:
        for did, (desc, deg, plane, day, outcome) in zip(ids, rows):
            await s.execute(
                text(
                    "INSERT INTO brain.decisions (id, agent_id, description, confidence, category, stakes, outcome, "
                    "embedding, created_at) VALUES (:id, :a, :d, 0.7, 'process', 'medium', :o, CAST(:v AS vector), :t)"
                ),
                {
                    "id": did,
                    "a": agent,
                    "d": desc,
                    "o": outcome,
                    "v": _vec(deg, plane),
                    "t": datetime(2026, 12, day, 12, tzinfo=UTC),
                },
            )
        await s.commit()
    return ids


async def _clear(db, agent: str) -> None:
    async with db.session() as s:
        await s.execute(text("DELETE FROM brain.graph_edges WHERE agent_id = :a"), {"a": agent})
        await s.execute(text("DELETE FROM brain.decisions WHERE agent_id = :a"), {"a": agent})
        await s.commit()


def _rows(ids: list, descs: list[str]) -> list:
    from nous.api.retrieval_pipeline import PipelineResult

    return [
        PipelineResult(
            id=i,
            type="decision",
            description=d,
            score=0.9,
            source="brain",
            metadata={"category": "process", "stakes": "medium", "confidence": 0.7, "raw_score": 0.9},
        )
        for i, d in zip(ids, descs)
    ]


async def _group(db, agent: str, rows: list, query: str = "SOL", threshold: float = 0.90):
    from nous.api.retrieval_pipeline import _group_decisions
    from nous.observability.retrieval_trace import RetrievalTrace

    tr = RetrievalTrace(query=query)
    for r in rows:
        tr.add(r.id, r.type, "brain", score=r.score)
    settings = SimpleNamespace(
        recall_deep_decision_grouping_enabled=True, recall_deep_decision_grouping_threshold=threshold
    )
    acc = SimpleNamespace(stage_errors={}, stage_error_msgs={})  # no Stage 5 edges: the grouping reads its own
    out = await _group_decisions(SimpleNamespace(db=db, agent_id=agent), rows, settings, tr, ["all"], query, acc)
    assert acc.stage_errors == {}
    tr.finalize(out)
    cands = {c["id"]: c for c in tr.to_dict()["candidates"]}
    return out, cands


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_switch_off_text_is_byte_identical(db):
    s = corpus_settings(
        _agent(), recall_deep_decision_grouping_enabled=False, recall_deep_decision_grouping_threshold=0.95
    )
    txt, _ = await render_corpus(db, s)
    assert txt == GOLDEN.read_text(encoding="utf-8")


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_a_decision_found_by_two_legs_renders_once_as_the_brain_row(db):
    golden_ids = _row_ids(GOLDEN.read_text(encoding="utf-8"))
    assert golden_ids.count(str(D1)) == 2  # Graph-Connected Decisions and Brain Decisions
    txt, emitted = await render_corpus(db, corpus_settings(_agent(), recall_deep_decision_grouping_enabled=True))
    assert _row_ids(txt).count(str(D1)) == 1
    assert [e for e in emitted if e[0] == D1] == [(D1, "decision")]
    assert "=== Graph-Connected Decisions ===" not in txt
    assert "Chose Grundfos drip irrigation for the orchard over sprinklers | architecture |" in txt
    # nothing else changed: the other rows are the golden's, in its order
    assert [i for i in _row_ids(txt)] == [i for k, i in enumerate(golden_ids) if not (i == str(D1) and k < 17)]


def test_the_trace_keeps_every_leg_that_found_a_row():
    from nous.observability.retrieval_trace import RetrievalTrace

    tr = RetrievalTrace()
    tr.add(D1, "decision", "heart_graph")
    tr.add(D1, "decision", "brain")
    tr.add(D1, "decision", "brain")
    (c,) = tr.to_dict()["candidates"]
    assert (c["entry_leg"], c["also_via"]) == ("heart_graph", ["brain"])
    tr2 = RetrievalTrace()
    tr2.add(D1, "decision", "brain")
    assert "also_via" not in tr2.to_dict()["candidates"][0]


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_three_paraphrases_group_under_the_newest_and_the_rule_stays(db):
    from nous.api.tools import _format_pipeline_text

    agent = _agent()
    descs = [
        "Hold SOL this cycle",  # oldest, best rank
        "Exit any position that falls 8% below entry",  # the rule: cosine 0.5 to the others
        "Continue holding the SOL position",
        "Keep holding SOL for now",  # newest
    ]
    ids = await _decisions(
        db,
        agent,
        [
            (descs[0], 15, 0, 8, "pending"),
            (descs[1], 60, 0, 9, "pending"),
            (descs[2], 8, 0, 9, None),
            (descs[3], 0, 0, 10, "pending"),
        ],
    )
    try:
        # a query that asks for history keeps every row
        out, _ = await _group(db, agent, _rows(ids, descs), query="history of the SOL decisions")
        assert [r.id for r in out] == ids
        out, cands = await _group(db, agent, _rows(ids, descs))
        # the newest represents the group, at the group's best place (the oldest's)
        assert [r.id for r in out] == [ids[3], ids[1]]
        assert out[0].metadata["similar"] == (2, "2026-12-08", "2026-12-10")
        for gid in (ids[0], ids[2]):
            assert (cands[str(gid)]["disposition"], cands[str(gid)]["grouped_under"]) == ("grouped", str(ids[3]))
        assert cands[str(ids[3])]["disposition"] == "rendered"
        stats = SimpleNamespace(contradiction_edges=[], n_stage_errors={}, stage_error_msgs={})
        txt = _format_pipeline_text(out, stats, ["decision"])
        assert "1. Keep holding SOL for now (+2 similar, 2026-12-08–2026-12-10) | process |" in txt
        assert "2. Exit any position that falls 8% below entry | process |" in txt
        assert "Hold SOL this cycle" not in txt and "Continue holding" not in txt
    finally:
        await _clear(db, agent)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_grouping_is_not_transitive(db):
    agent = _agent()
    descs = ["Plan alpha for the rollout", "Plan beta for the rollout", "Plan gamma for the rollout"]
    # A (newest) ~ B 0.94, B ~ C 0.94, A ~ C 0.77: C does not join A's group through B
    ids = await _decisions(
        db, agent, [(descs[0], 0, 0, 10, "pending"), (descs[1], 20, 0, 9, "pending"), (descs[2], 40, 0, 8, "pending")]
    )
    try:
        out, cands = await _group(db, agent, _rows(ids, descs))
        assert [r.id for r in out] == [ids[0], ids[2]]
        assert out[0].metadata["similar"] == (1, "2026-12-09", "2026-12-10")
        assert "similar" not in out[1].metadata
        assert cands[str(ids[1])]["grouped_under"] == str(ids[0])
        # the threshold is the setting's: at 0.95 A~B (0.94) is no longer a pair
        out, _ = await _group(db, agent, _rows(ids, descs), threshold=0.95)
        assert [r.id for r in out] == ids
    finally:
        await _clear(db, agent)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_a_changed_number_a_negation_or_an_outcome_blocks_grouping(db):
    agent = _agent()
    descs = [
        "SOL: HOLD position until price recovers to $150",
        "SOL: HOLD position until price recovers to $160",
        "SOL: HOLD position. Do not lower the exit threshold",
        "SOL: HOLD position. Lower the exit threshold",
        "Rebalance the stable sleeve",
        "Rebalance the stable sleeve",
    ]
    ids = await _decisions(
        db,
        agent,
        [
            (descs[0], 0, 0, 10, "pending"),
            (descs[1], 5, 0, 9, "pending"),
            (descs[2], 0, 1, 10, "pending"),
            (descs[3], 5, 1, 9, "pending"),
            (descs[4], 0, 2, 10, "pending"),
            (descs[5], 0, 2, 9, "failure"),
        ],
    )
    try:
        out, _ = await _group(db, agent, _rows(ids, descs))
        assert [r.id for r in out] == ids
        assert not any("similar" in r.metadata for r in out)
    finally:
        await _clear(db, agent)


def test_dates_and_clock_times_do_not_split_a_restatement():
    from nous.api.retrieval_pipeline import _may_group

    assert _may_group("SOL HOLD, tick 2026-12-10 14:30 UTC", "SOL HOLD, tick 2026-12-11T15:00:05Z")
    assert not _may_group("Risk 2% per trade", "Risk 3% per trade")
    assert not _may_group("Don't add to SOL", "Add to SOL")


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_a_supersession_or_a_contradiction_blocks_grouping(db):
    agent = _agent()
    descs = ["Hold SOL this cycle"] * 2 + ["Rotate into ETH"] * 2 + ["Trim the stable sleeve"] * 2
    ids = await _decisions(
        db,
        agent,
        [
            (d, 0, plane, day, "pending")
            for plane in (0, 1, 2)
            for d, day in ((descs[2 * plane], 10), (descs[2 * plane], 9))
        ],
    )
    try:
        async with db.session() as s:
            # pair 0: the older is superseded by an outside decision; pair 1: the newer supersedes one outside
            outside = await _decisions(db, agent, [("Unrelated", 0, 5, 1, "pending")] * 2)
            await s.execute(
                text("UPDATE brain.decisions SET superseded_by = :o WHERE id = :i"), {"o": outside[0], "i": ids[1]}
            )
            await s.execute(
                text("UPDATE brain.decisions SET superseded_by = :n WHERE id = :i"), {"n": ids[2], "i": outside[1]}
            )
            await s.commit()
        out, _ = await _group(db, agent, _rows(ids, descs))
        assert [r.id for r in out] == [*ids[:4], ids[4]]  # without an edge, pair 2 groups
        # pair 2 joined by a contradicts edge (older -> newer), with contradiction detection off
        async with db.session() as s:
            await s.execute(
                text(
                    "INSERT INTO brain.graph_edges (source_id, target_id, agent_id, relation) "
                    "VALUES (:s, :t, :a, 'contradicts')"
                ),
                {"s": ids[5], "t": ids[4], "a": agent},
            )
            await s.commit()
        out, _ = await _group(db, agent, _rows(ids, descs))
        assert [r.id for r in out] == ids
    finally:
        await _clear(db, agent)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_the_brain_hit_keeps_its_own_place_over_a_graph_copy(db):
    from nous.api.retrieval_pipeline import PipelineResult

    agent = _agent()
    ids = await _decisions(db, agent, [("X", 0, 0, 10, "pending"), ("Y", 0, 1, 10, "pending")])
    try:
        graph_x = PipelineResult(
            id=ids[0],
            type="decision",
            description="X",
            score=0.1,
            source="graph_expanded",
            metadata={"stage_origin": "heart_graph"},
        )
        brain_y, brain_x = _rows([ids[1], ids[0]], ["Y", "X"])
        out, _ = await _group(db, agent, [graph_x, brain_y, brain_x])
        assert out == [brain_y, brain_x]
    finally:
        await _clear(db, agent)


def test_a_representative_the_cap_cuts_takes_its_group_with_it():
    from nous.observability.retrieval_trace import RetrievalTrace

    rep, member, other = uuid4(), uuid4(), uuid4()
    tr = RetrievalTrace()
    for i in (rep, member, other):
        tr.add(i, "decision", "brain")
    tr.group(member, rep, "recall_deep_decision_grouping")
    tr.drop(other, "decision", "sliced_off", "recall_deep_max_items")

    def cand():
        return {x["id"]: x for x in tr.to_dict()["candidates"]}[str(member)]

    assert cand()["disposition"] == "grouped"  # another row's cut leaves the group alone
    tr.drop(rep, "decision", "sliced_off", "recall_deep_max_items")
    c = cand()
    assert (c["disposition"], c["disposition_stage"], c["grouped_under"]) == (
        "sliced_off",
        "recall_deep_max_items",
        str(rep),
    )


def test_a_contradiction_with_a_grouped_decision_names_its_representative():
    from nous.api.tools import _format_pipeline_text

    rep, member, other, gone = uuid4(), uuid4(), uuid4(), uuid4()
    rows = _rows([rep, other], ["Keep holding SOL", "Sell ETH"])
    rows[0].metadata.update(similar=(1, "2026-12-09", "2026-12-10"), grouped_ids=[str(member)])
    edges = [(other, "decision", member, "decision"), (gone, "decision", other, "decision")]
    stats = SimpleNamespace(contradiction_edges=edges, n_stage_errors={}, stage_error_msgs={})
    txt = _format_pipeline_text(rows, stats, ["decision"])
    grouped = f"is contradicted by decision({member}), grouped under decision({str(rep)[:8]})"
    assert f"decision({str(other)[:8]}) {grouped}" in txt
    assert f"decision({str(other)[:8]}) is contradicted by decision({gone}), not shown here" in txt


def test_signs_deadlines_actions_and_comparisons_block_grouping():
    from nous.api.retrieval_pipeline import _may_group

    assert not _may_group("HOLD SOL at -5%", "HOLD SOL at +5%")
    assert not _may_group("HOLD SOL until 2026-05-01", "HOLD SOL until 2026-06-01")
    assert not _may_group("HOLD SOL above 100", "SELL SOL below 100")
    assert not _may_group("HOLD SOL above 100", "HOLD SOL below 100")
    assert _may_group("Hold SOL this cycle", "Keep holding SOL for now")


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_a_join_must_pair_with_every_member_of_the_group(db):
    agent = _agent()
    descs = ["Hold SOL now", "Hold SOL today", "Hold SOL here"]
    # all three within 10 degrees (cosine >= 0.98), but the two older ones contradict each other
    ids = await _decisions(
        db, agent, [(descs[0], 0, 0, 10, "pending"), (descs[1], 5, 0, 9, "pending"), (descs[2], -5, 0, 8, "pending")]
    )
    try:
        async with db.session() as s:
            await s.execute(
                text(
                    "INSERT INTO brain.graph_edges (source_id, target_id, agent_id, relation) "
                    "VALUES (:s, :t, :a, 'contradicts')"
                ),
                {"s": ids[1], "t": ids[2], "a": agent},
            )
            await s.commit()
        out, cands = await _group(db, agent, _rows(ids, descs))
        assert [r.id for r in out] == [ids[0], ids[2]]
        assert out[0].metadata["similar"] == (1, "2026-12-09", "2026-12-10")
        assert cands[str(ids[2])]["disposition"] == "rendered"
    finally:
        await _clear(db, agent)


@pytest.mark.postgres_only
@pytest.mark.asyncio
async def test_the_group_shows_its_strongest_row_not_the_newest(db):
    """Codex's repro: an older Brain hit 0.88, another decision 0.80, a newer equivalent graph hit B scaled to 0.04.
    The group shows the 0.88 row with the newest day in its summary, and a one-row cap keeps it."""
    from nous.api.retrieval_pipeline import PipelineResult, _apply_max_items

    agent = _agent()
    ids = await _decisions(
        db, agent, [("Hold SOL", 0, 0, 8, "pending"), ("Trim ETH", 0, 1, 9, "pending"), ("Hold SOL", 0, 0, 10, None)]
    )
    try:
        brain_hit, other = (replace(r, score=x) for r, x in zip(_rows(ids[:2], ["Hold SOL", "Trim ETH"]), (0.88, 0.8)))
        graph_hit = PipelineResult(
            id=ids[2],
            type="decision",
            description="Hold SOL",
            score=0.04,
            source="graph_expanded",
            metadata={"stage_origin": "heart_graph"},
        )
        out, cands = await _group(db, agent, [brain_hit, other, graph_hit])
        assert [(r.id, r.score) for r in out] == [(ids[0], 0.88), (ids[1], 0.80)]
        assert out[0].metadata["similar"] == (1, "2026-12-08", "2026-12-10")
        assert out[0].metadata["grouped_ids"] == [str(ids[2])]
        assert cands[str(ids[2])]["grouped_under"] == str(ids[0])
        cap = SimpleNamespace(recall_deep_max_items=1, recall_deep_type_min={})
        assert [r.score for r in _apply_max_items(out, cap, SimpleNamespace(drop=lambda *a: None), ["all"])] == [0.88]
    finally:
        await _clear(db, agent)


def _f099(n: int, task: str, decision: str) -> str:
    return f"F099 arrival {n} on '{task[:120]}': {decision}"  # nous/brain/continuation.py's shape


def test_f099_arrivals_group_only_on_the_same_goal_task_and_decision():
    from nous.api.retrieval_pipeline import _may_group

    task = "Goal G-0005, session 20: Keep the site up to date"
    assert _may_group(_f099(1, task, "continue"), _f099(2, task.replace("session 20", "session 21"), "continue"))
    decisions = ("continue", "revise", "drop", "report", "ask")
    for i, x in enumerate(decisions):
        for y in decisions[i + 1 :]:
            assert not _may_group(_f099(1, task, x), _f099(2, task, y)), (x, y)
    assert not _may_group(_f099(1, task, "continue"), _f099(2, task.replace("G-0005", "G-0006"), "continue"))
    # Codex's merged pairs: the task text must match exactly
    for old, new in (
        ("Set exit price: 150", "Set exit price: 160"),
        ("Inspect arrival 3 on Monday", "Inspect arrival 4 on Monday"),
        ("Launch Nov 8", "Launch Dec 8"),
        ("Start the sync", "stop the sync"),
    ):
        assert not _may_group(_f099(1, old, "continue"), _f099(2, new, "continue")), old
    # a task cut at 120 characters groups only on the same recorded root intention
    long_task = "Goal G-0019, session 1: " + "review the memory system " * 6
    a, b = _f099(1, long_task, "continue"), _f099(2, long_task, "continue")
    assert not _may_group(a, b)
    assert not _may_group(a, b, "root-1", "root-2")
    assert _may_group(a, b, "root-1", "root-1")


def test_other_decisions_keep_the_vetoes():
    from nous.api.retrieval_pipeline import _f099_root, _may_group

    assert _may_group("session 412: HOLD SOL, no exit signal", "session #413: HOLD SOL, no exit signal")
    assert _may_group("14:30 UTC: HOLD SOL", "2026-12-11T15:00:05Z: HOLD SOL")
    # Codex's four, outside F099 too
    assert not _may_group("Set exit price: 150", "Set exit price: 160")
    assert not _may_group("Inspect arrival 3 on Monday", "Inspect arrival 4 on Monday")
    assert not _may_group("Launch Nov 8", "Launch Dec 8")
    assert not _may_group("Start the sync", "stop the sync")
    # no spot-price producer exists in the code, so a labelled price is a policy price
    assert not _may_group("HOLD SOL, price: 123.4", "HOLD SOL, price: 125.0")
    assert not _may_group("Ship F041 docs", "Ship F042 docs")
    assert not _may_group("session 412 had 3 errors", "session 413 had 3 errors")
    assert not _may_group("Nov 8 launch for SOL bot", "Nov 9 launch for SOL bot")
    assert not _may_group("HOLD SOL until 14:00", "HOLD SOL until 16:00")
    assert not _may_group("HOLD SOL until 2026-12-10 14:00 UTC", "HOLD SOL until 2026-12-11 14:00 UTC")
    assert not _may_group("SELL SOL if price >100", "SELL SOL if price >=100")
    assert not _may_group("buy SOL sell ETH", "buy ETH sell SOL")
    assert not _may_group("baseline 40, error_count 3: HOLD", "baseline 40, error_count 4: HOLD")
    assert _f099_root('{"root_id": "r1", "arrival_n": 2}') == "r1"
    assert _f099_root(None) is None and _f099_root("not json") is None
