"""recall_deep conversation passages (recall quality C): correction labels, conversation dates, one chunk per
conversation. All three switches are off by default, and then the text is byte-identical to the P1 golden.

The label tests call ``_apply_source_rules`` on hand-built result lists over real rows whose vectors are written by
hand (the old claim on one axis, the new on another), so no embedder runs. Every row is inserted under an agent of
its own and removed after.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from test_recall_deep_precision import GOLDEN, _agent, corpus_settings, render_corpus

from nous.api.retrieval_pipeline import PipelineResult, PipelineStats, _apply_source_rules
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
        self, vec: str, *, source="user_direct", episode=None, said=None, active=True, superseded_by=None, reason=None
    ):
        fid = uuid4()
        await self._run(
            "INSERT INTO heart.facts (id, agent_id, content, category, source, source_episode_id, mentioned_at, "
            "embedding, active, superseded_by, deactivation_reason) "
            "VALUES (:id, :a, 'claim', 'technical', :src, :ep, :said, CAST(:v AS vector), :act, :sup, :r)",
            id=fid,
            src=source,
            ep=episode,
            said=said,
            v=vec,
            act=active,
            sup=superseded_by,
            r=reason,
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
    day = NOW.date().isoformat()  # the corpus episodes start now()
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
    await world.fact(_vec(1, 0), active=False, superseded_by=correction, reason="superseded")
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
        f"(older; corrected later by fact {str(correction)[:8]}) (id: {old_chunk}, score: 0.900 [chunk])"
    )
    assert "older" not in _line(txt, quoting_chunk) and "older" not in _line(txt, unrelated)
    assert txt.index(str(correction)) < txt.index(str(old_chunk))


async def test_wrong_episode_summary_is_labelled_and_plain_update_says_newer(world):
    old_ep = await world.episode(10, vec=_vec(1, 0.1))
    newer = await world.fact(_vec(0, 1), said=NOW)  # a plain update, not a correction
    await world.fact(_vec(1, 0), active=False, superseded_by=newer, reason=None)  # pre-094 loser: NULL reason
    out = await _apply_source_rules(
        world.heart, [_row(old_ep, "episode", 0.9), _row(newer, "fact", 0.5)], _settings(labels=True), _Trace()
    )
    assert [r.id for r in out] == [newer, old_ep]
    assert out[1].metadata["correction_label"] == f"older; a newer fact exists (fact {str(newer)[:8]})"


async def test_no_label_without_evidence(world):
    """Merged predecessor, passage closer to the new claim, passage newer than the fact, successor not in the
    result, document chunk, below the floor: none labelled."""
    old_ep, late_ep = await world.episode(10), await world.episode(0.01)
    merged_into = await world.fact(_vec(0, 1), said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0), active=False, superseded_by=merged_into, reason="merged")
    corr = await world.fact(_vec(0, 1, 0.2), source="inline_correction", said=NOW - timedelta(days=1))
    await world.fact(_vec(1, 0, 0.2), active=False, superseded_by=corr, reason="superseded")
    closer_to_new = await world.chunk(old_ep, _vec(0.5, 1))
    newer_passage = await world.chunk(late_ep, _vec(1, 0))
    document = await world.chunk(old_ep, _vec(1, 0), "document", 1)
    weak = await world.chunk(old_ep, _vec(0.4, 0, 1), index=2)  # cos to either old claim < 0.6
    rows = [_row(c, "chunk", 0.9) for c in (closer_to_new, newer_passage, document, weak)]
    rows += [_row(merged_into, "fact", 0.5), _row(corr, "fact", 0.4)]
    out = await _apply_source_rules(world.heart, rows, _settings(labels=True), _Trace())
    assert out == rows
