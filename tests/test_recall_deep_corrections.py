"""recall_deep conversation passages (recall quality C): correction labels, conversation dates, one chunk per
conversation. All three switches are off by default, and then the text is byte-identical to the P1 golden.

The label tests call ``_apply_source_rules`` on hand-built result lists over real rows whose vectors are written by
hand (the old claim on one axis, the new on another), so no embedder runs. Every row is inserted under an agent of
its own and removed after.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from test_recall_deep_precision import GOLDEN, _agent, corpus_settings, render_corpus

from nous.api.retrieval_pipeline import PipelineResult, PipelineStats, _apply_max_items, _apply_source_rules
from nous.api.tools import _format_pipeline_text

pytestmark = [pytest.mark.postgres_only, pytest.mark.asyncio]

NOW = datetime.now(UTC)


def _vec(old: float, new: float, other: float = 0.0) -> str:
    """A unit vector with these weights on the old-claim, new-claim and an unrelated axis."""
    n = math.sqrt(old * old + new * new + other * other)
    v = [old / n, new / n, other / n] + [0.0] * 1533
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


class _Trace:
    def __init__(self) -> None:
        self.drops: list[tuple] = []

    def drop(self, *args) -> None:
        self.drops.append(args)


def _settings(**on) -> SimpleNamespace:
    return SimpleNamespace(
        recall_deep_correction_labels_enabled=on.get("labels", False),
        recall_deep_source_dates_enabled=on.get("dates", False),
        recall_deep_chunk_per_episode_enabled=on.get("per_episode", False),
        recall_deep_correction_label_min_similarity=0.6,
        recall_deep_chunk_repeat_threshold=on.get("repeat", 0.9),
        recall_deep_chunk_per_episode_max=on.get("cap", 0),
    )


class _World:
    """Rows of one agent: ``episode``, ``chunk``, ``fact`` insert and return the id; ``clear`` removes them all."""

    def __init__(self, db) -> None:
        self.db, self.agent = db, f"test-rqc-{uuid4().hex[:8]}"
        self.heart = SimpleNamespace(db=db, agent_id=self.agent)

    async def _run(self, sql: str, **p) -> None:
        async with self.db.session() as s:
            await s.execute(text(sql), {"a": self.agent, **p})
            await s.commit()

    async def episode(self, days_ago: float, vec: str | None = None, ended: bool = True):
        eid = uuid4()
        start = NOW - timedelta(days=days_ago)
        await self._run(
            "INSERT INTO heart.episodes (id, agent_id, summary, embedding, active, started_at, ended_at) "
            "VALUES (:id, :a, 'talk', CAST(:v AS vector), false, :s, :e)",
            id=eid,
            v=vec,
            s=start,
            e=start + timedelta(hours=1) if ended else None,
        )
        return eid

    async def chunk(self, episode, vec: str, kind: str = "dialogue", index: int = 0):
        cid = uuid4()
        await self._run(
            "INSERT INTO heart.episode_chunks (id, agent_id, episode_id, chunk_index, content, embedding, source_kind) "
            "VALUES (:id, :a, :e, :i, 'piece', CAST(:v AS vector), :k)",
            id=cid,
            e=episode,
            i=index,
            v=vec,
            k=kind,
        )
        return cid

    async def fact(
        self,
        vec: str,
        *,
        source="user_direct",
        episode=None,
        said=None,
        active=True,
        superseded_by=None,
        reason=None,
        event_date=None,
    ):
        fid = uuid4()
        await self._run(
            "INSERT INTO heart.facts (id, agent_id, content, category, source, source_episode_id, mentioned_at, "
            "embedding, active, superseded_by, deactivation_reason, event_date) "
            "VALUES (:id, :a, 'claim', 'technical', :src, :ep, :said, CAST(:v AS vector), :act, :sup, :r, :day)",
            id=fid,
            src=source,
            ep=episode,
            said=said,
            v=vec,
            act=active,
            sup=superseded_by,
            r=reason,
            day=event_date,
        )
        return fid

    async def clear(self) -> None:
        for table in ("heart.facts", "heart.episode_chunks", "heart.episodes"):
            await self._run(f"DELETE FROM {table} WHERE agent_id = :a")


def _row(rid, rtype: str, score: float) -> PipelineResult:
    return PipelineResult(id=rid, type=rtype, description=f"{rtype} {str(rid)[:8]}", score=score)


def _text(rows: list[PipelineResult]) -> str:
    return _format_pipeline_text(rows, PipelineStats(), ["all"])


def _line(txt: str, rid) -> str:
    return next(line for line in txt.splitlines() if str(rid) in line)


@pytest_asyncio.fixture
async def world(db):
    w = _World(db)
    yield w
    await w.clear()


# ---------------------------------------------------------------------------
# Off: byte-identical; dates on the real recall_deep text
# ---------------------------------------------------------------------------


async def test_switches_off_text_is_byte_identical(db):
    s = corpus_settings(
        _agent(),
        recall_deep_chunk_per_episode_enabled=False,
        recall_deep_source_dates_enabled=False,
        recall_deep_correction_labels_enabled=False,
        recall_deep_correction_label_min_similarity=0.6,
    )
    txt, _ = await render_corpus(db, s)
    assert txt == GOLDEN.read_text(encoding="utf-8")


async def test_dates_show_on_chunk_and_episode_lines_and_apply_without_restart(db):
    from nous.autonomy.store import AutonomyStore

    s = corpus_settings(_agent())
    AutonomyStore(None, s)._set("recall_deep_source_dates_enabled", True)  # the screen's live write
    txt, _ = await render_corpus(db, s)
    day = datetime.now(UTC).date().isoformat()  # the corpus episodes start now(); NOW is from import time
    rows = [line for line in txt.splitlines() if re.match(r"^\d+\. \[(chunk|episode)\]", line)]
    assert rows and all(f" [{day}] (id: " in line for line in rows), rows
    fact_rows = [line for line in txt.splitlines() if re.match(r"^\d+\. \[fact\]", line)]
    assert fact_rows and not any(f" [{day}] (id: " in line for line in fact_rows)
    AutonomyStore(None, s)._set("recall_deep_source_dates_enabled", False)
    txt, _ = await render_corpus(db, s)
    assert txt == GOLDEN.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# One chunk per conversation
# ---------------------------------------------------------------------------


async def test_two_chunks_of_one_episode_become_one(world):
    ep = await world.episode(3)
    best, second = await world.chunk(ep, _vec(1, 0), index=0), await world.chunk(ep, _vec(1, 0), index=1)
    doc_a, doc_b = await world.chunk(ep, _vec(1, 0), "document", 2), await world.chunk(ep, _vec(1, 0), "document", 3)
    unknown = uuid4()
    rows = [
        _row(best, "chunk", 0.9),
        _row(doc_a, "chunk", 0.85),
        _row(second, "chunk", 0.8),
        _row(doc_b, "chunk", 0.75),
        _row(unknown, "chunk", 0.7),
    ]
    tr = _Trace()
    out = await _apply_source_rules(world.heart, rows, _settings(per_episode=True), tr)
    assert [r.id for r in out] == [best, doc_a, doc_b, unknown]
    assert [(d[0], d[2], d[3]) for d in tr.drops] == [(second, "deduped", "chunk_per_episode")]
    assert await _apply_source_rules(world.heart, rows, _settings(), tr) is rows  # off: untouched, no query


async def test_a_different_piece_of_the_same_episode_stays_and_the_cap_holds(world):
    ep = await world.episode(3)
    best = await world.chunk(ep, _vec(1, 0), index=0)
    other = await world.chunk(ep, _vec(0, 1), index=1)  # cosine 0 to best: says something else
    near = await world.chunk(ep, _vec(1, 0.3), index=2)  # cosine 0.958 to best: a repeat at 0.9
    third = await world.chunk(ep, _vec(0, 0, 1), index=3)
    rows = [_row(c, "chunk", 0.9 - i / 10) for i, c in enumerate((best, other, near, third))]
    tr = _Trace()
    out = await _apply_source_rules(world.heart, rows, _settings(per_episode=True), tr)
    assert [r.id for r in out] == [best, other, third]
    assert [(d[0], d[2], d[3]) for d in tr.drops] == [(near, "deduped", "chunk_per_episode")]
    tr = _Trace()  # a higher threshold keeps the near repeat too
    out = await _apply_source_rules(world.heart, rows, _settings(per_episode=True, repeat=0.99), tr)
    assert [r.id for r in out] == [best, other, near, third] and tr.drops == []
    tr = _Trace()  # the cap keeps the first two kept pieces of the conversation
    out = await _apply_source_rules(world.heart, rows, _settings(per_episode=True, cap=2), tr)
    assert [r.id for r in out] == [best, other]
    assert [d[0] for d in tr.drops] == [near, third]


# ---------------------------------------------------------------------------
# Correction labels
# ---------------------------------------------------------------------------


async def test_f041_old_chunk_is_labelled_below_the_correction_and_its_own_chunk_is_not(world):
    """An old fact superseded by a correction; an older chunk repeats the old claim; the correction's own chunk quotes
    it. The first is labelled and listed below the correction, the second is not labelled."""
    old_ep = await world.episode(10)
    corr_ep = await world.episode(1)
    old_chunk = await world.chunk(old_ep, _vec(1, 0.05))
    quoting_chunk = await world.chunk(corr_ep, _vec(1, 0.3))  # quotes the mistake: closer to the old claim
    unrelated = await world.chunk(old_ep, _vec(0, 0, 1), index=1)
    correction = await world.fact(
        _vec(0, 1), source="inline_correction", episode=corr_ep, said=NOW - timedelta(days=1) + timedelta(minutes=5)
    )
    await world.fact(_vec(1, 0), episode=old_ep, active=False, superseded_by=correction, reason="superseded")
    rows = [
        _row(old_chunk, "chunk", 0.9),
        _row(quoting_chunk, "chunk", 0.85),
        _row(unrelated, "chunk", 0.8),
        _row(correction, "fact", 0.7),
    ]
    out = await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace())
    assert [r.id for r in out] == [quoting_chunk, unrelated, correction, old_chunk]
    assert out[-1].score == 0.9  # moved, not rescored
    txt = _text(out)
    assert _line(txt, old_chunk).endswith(
        f"(older; corrected later by fact {str(correction)[:8]}, listed in this result) "
        f"(id: {old_chunk}, score: 0.900 [chunk])"
    )
    assert "older" not in _line(txt, quoting_chunk) and "older" not in _line(txt, unrelated)
    assert txt.index(str(correction)) < txt.index(str(old_chunk))


async def test_wrong_episode_summary_is_labelled_and_plain_update_says_newer(world):
    old_ep = await world.episode(10, vec=_vec(1, 0.1))
    newer = await world.fact(_vec(0, 1), said=NOW)  # a plain update, not a correction
    # pre-094 loser (NULL reason) with no source episode, said during the summarised conversation
    said = NOW - timedelta(days=10) + timedelta(minutes=30)
    await world.fact(_vec(1, 0), said=said, active=False, superseded_by=newer)
    out = await _apply_source_rules(
        world.heart, [_row(old_ep, "episode", 0.9), _row(newer, "fact", 0.5)], _settings(labels=True), _Trace()
    )
    assert [r.id for r in out] == [newer, old_ep]
    assert out[1].metadata["correction_label"] == (
        f"older; a newer fact exists (fact {str(newer)[:8]}, listed in this result)"
    )


async def test_no_label_without_evidence(world):
    """Merged predecessor, passage closer to the new claim, passage newer than the fact, successor not in the
    result, document chunk, below the floor: none labelled."""
    old_ep, late_ep = await world.episode(10), await world.episode(0.01)
    merged_into = await world.fact(_vec(0, 1), said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0), episode=old_ep, active=False, superseded_by=merged_into, reason="merged")
    corr = await world.fact(_vec(0, 1, 0.2), source="inline_correction", said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0, 0.2), episode=old_ep, active=False, superseded_by=corr, reason="superseded")
    closer_to_new = await world.chunk(old_ep, _vec(0.5, 1))
    newer_passage = await world.chunk(late_ep, _vec(1, 0))
    document = await world.chunk(old_ep, _vec(1, 0), "document", 1)
    weak = await world.chunk(old_ep, _vec(0.4, 0, 1), index=2)  # cos to either old claim < 0.6
    rows = [_row(c, "chunk", 0.9) for c in (closer_to_new, newer_passage, document, weak)]
    rows += [_row(merged_into, "fact", 0.5), _row(corr, "fact", 0.4)]
    out = await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace())
    assert out == rows


async def test_next_entry_of_a_recurring_log_labels_no_other_conversation(world):
    """A sweep log: the Jul 19 entry (stated in another conversation, or with no source and said outside this one) is
    superseded by the next entry. A Jul 25 conversation about its own sweep, alike to the old entry, is not labelled:
    it never stated the old entry."""
    talk, other = await world.episode(10), await world.episode(12)
    passage = await world.chunk(talk, _vec(1, 0.05))
    next_entry = await world.fact(_vec(0, 1), said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0), episode=other, active=False, superseded_by=next_entry, reason="superseded")
    no_source = await world.fact(_vec(0, 1, 0.1), said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0, 0.1), said=NOW - timedelta(days=12), active=False, superseded_by=no_source)
    rows = [_row(passage, "chunk", 0.9), _row(next_entry, "fact", 0.5), _row(no_source, "fact", 0.4)]
    assert await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace()) == rows


async def test_a_dated_log_entry_is_not_updated_by_the_next_days_entry(world):
    """The conversation that wrote the Jul 30 entry, against the Jul 31 entry: different event days, no label.
    Known residual: with no event day on either fact, that conversation is still labelled."""
    own = await world.episode(10)
    passage = await world.chunk(own, _vec(1, 0.05))
    jul31 = await world.fact(_vec(0, 1), said=NOW - timedelta(days=1), event_date=date(2026, 7, 31))
    await world.fact(
        _vec(1, 0), episode=own, active=False, superseded_by=jul31, reason="superseded", event_date=date(2026, 7, 30)
    )
    rows = [_row(passage, "chunk", 0.9), _row(jul31, "fact", 0.5)]
    assert await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace()) == rows
    undated = await world.fact(_vec(0, 1, 0.1), said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0, 0.1), episode=own, active=False, superseded_by=undated, reason="superseded")
    out = await _apply_source_rules(
        world.heart, [_row(passage, "chunk", 0.9), _row(undated, "fact", 0.5)], _settings(labels=True), _Trace()
    )
    assert str(undated)[:8] in out[-1].metadata["correction_label"]


async def test_a_reflection_restating_the_claim_labels_nothing(world):
    old_ep = await world.episode(10)
    passage = await world.chunk(old_ep, _vec(1, 0.05))
    restated = await world.fact(_vec(0, 1), source="sleep_reflection", said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0), episode=old_ep, active=False, superseded_by=restated, reason="superseded")
    rows = [_row(passage, "chunk", 0.9), _row(restated, "fact", 0.5)]
    assert await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace()) == rows


# ---------------------------------------------------------------------------
# Across switches: the cap, one chunk per conversation, scope
# ---------------------------------------------------------------------------


async def _corrected_world(world):
    """An old conversation whose best chunk repeats the old claim and whose other chunk does not, and a correction."""
    old_ep, corr_ep = await world.episode(10), await world.episode(1)
    best = await world.chunk(old_ep, _vec(1, 0.05))
    sibling = await world.chunk(old_ep, _vec(0.4, 0, 1), index=1)  # too weak to be labelled
    correction = await world.fact(
        _vec(0, 1), source="inline_correction", episode=corr_ep, said=NOW - timedelta(days=1) + timedelta(minutes=5)
    )
    await world.fact(_vec(1, 0), episode=old_ep, active=False, superseded_by=correction, reason="superseded")
    return best, sibling, correction


async def test_a_label_whose_fact_the_cap_cut_says_not_shown_here(world):
    best, _sibling, correction = await _corrected_world(world)
    rows = await _apply_source_rules(
        world.heart, [_row(best, "chunk", 0.9), _row(correction, "fact", 0.7)], _settings(labels=True), _Trace()
    )
    assert [r.id for r in rows] == [correction, best]
    cap = SimpleNamespace(recall_deep_max_items=1, recall_deep_type_min={}, recall_deep_min_chunks=1)
    out = _apply_max_items(rows, cap, _Trace(), ["all"])
    assert [r.id for r in out] == [best]
    assert out[0].metadata["correction_label"] == f"older; corrected later by fact {correction}, not shown here"
    # the fact kept: the label is unchanged
    cap.recall_deep_max_items, cap.recall_deep_min_chunks = 2, 0
    assert _apply_max_items(rows + [_row(uuid4(), "fact", 0.1)], cap, _Trace(), ["all"])[1] is rows[1]


async def test_one_chunk_per_conversation_keeps_the_best_ranked_before_the_label_moves_it(world):
    best, sibling, correction = await _corrected_world(world)
    rows = [_row(best, "chunk", 0.9), _row(sibling, "chunk", 0.85), _row(correction, "fact", 0.7)]
    tr = _Trace()
    out = await _apply_source_rules(world.heart, rows, _settings(labels=True, per_episode=True, cap=1), tr)
    assert [r.id for r in out] == [correction, best]
    assert "correction_label" in out[1].metadata
    assert [(d[0], d[2]) for d in tr.drops] == [(sibling, "deduped")]


async def test_a_fact_the_text_does_not_show_anchors_no_label(world):
    best, _sibling, correction = await _corrected_world(world)
    hidden = PipelineResult(id=correction, type="fact", description="fact", score=0.7, source="graph_expanded")
    rows = [_row(best, "chunk", 0.9), hidden]
    assert await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace()) == rows
    # the same fact on a heart row, but a decision-only scope: the text shows no heart row
    rows = [_row(best, "chunk", 0.9), _row(correction, "fact", 0.7)]
    out = await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace(), search_types=["decision"])
    assert out == rows
