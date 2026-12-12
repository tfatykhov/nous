"""Memory review 2026-12-12, findings 1, 2 and 13.

1: a stated span that shares no day with a stored one is a distinct fact, not a duplicate.
2: a stored confidence of 0.0 reads back 0.0 and is never lifted on a contradiction.
13: ``_confirm`` increments the stored count atomically, not from the session's copy.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from nous.handlers.fact_extractor import FactExtractor
from nous.heart.schemas import FactInput

LISBON = "The user is based in Lisbon for remote work"


def _span(start: date, end: date, content: str = LISBON) -> FactInput:
    # No subject: with flag S off the legacy same-subject resolver supersedes the older span after insert.
    return FactInput(content=content, source="user_direct", valid_from=start, valid_to=end)


async def _active_rows(session, content: str) -> list:
    rows = await session.execute(
        text(
            "SELECT id, valid_from, confirmation_count FROM heart.facts"
            " WHERE content = :c AND active ORDER BY valid_from"
        ),
        {"c": content},
    )
    return rows.all()


@pytest.mark.postgres_only
class TestDisjointSpans:
    @pytest.mark.asyncio
    async def test_two_disjoint_spans_are_two_rows(self, heart, session):
        april = await heart.learn(_span(date(2026, 4, 1), date(2026, 4, 30)), session=session)
        july = await heart.learn(_span(date(2026, 7, 1), date(2026, 7, 30)), session=session)
        assert july.id != april.id
        rows = await _active_rows(session, LISBON)
        assert [r.valid_from for r in rows] == [date(2026, 4, 1), date(2026, 7, 1)]

    @pytest.mark.asyncio
    async def test_two_disjoint_spans_with_subject_under_flag_s(self, heart, session, monkeypatch):
        settings = heart.facts._settings.model_copy(
            update={"temporal_supersession_enabled": True, "temporal_render_enabled": True}
        )
        monkeypatch.setattr(heart.facts, "_settings", settings)
        for start, end in ((date(2026, 4, 1), date(2026, 4, 30)), (date(2026, 7, 1), date(2026, 7, 30))):
            await heart.learn(_span(start, end).model_copy(update={"subject": "user"}), session=session)
        rows = await _active_rows(session, LISBON)
        assert [r.valid_from for r in rows] == [date(2026, 4, 1), date(2026, 7, 1)]

    @pytest.mark.asyncio
    async def test_repeat_within_one_span_confirms(self, heart, session):
        first = await heart.learn(_span(date(2026, 4, 1), date(2026, 4, 30)), session=session)
        again = await heart.learn(_span(date(2026, 4, 10), date(2026, 4, 20)), session=session)
        assert again.id == first.id
        rows = await _active_rows(session, LISBON)
        assert len(rows) == 1 and rows[0].confirmation_count == 1

    @pytest.mark.asyncio
    async def test_point_date_outside_span_is_distinct(self, heart, session):
        content = "The user flew to Lisbon for a conference"
        span = await heart.learn(_span(date(2026, 4, 1), date(2026, 4, 30), content), session=session)
        point = await heart.learn(
            FactInput(content=content, source="user_direct", event_date=date(2026, 7, 4)),
            session=session,
        )
        assert point.id != span.id
        assert len(await _active_rows(session, content)) == 2

    @pytest.mark.asyncio
    async def test_point_vs_point_keeps_f075_path(self, heart, session, mock_embeddings):
        """Two one-day events are not filtered before selection: the nearest, a different-day point row, is
        chosen and F075 inserts a new row, never merging into a lower undated paraphrase."""
        content = "The user called the Lisbon office about the lease"
        july2 = await heart.learn(
            FactInput(content=content, source="user_direct", event_date=date(2026, 7, 2)), session=session
        )
        para = await heart.learn(
            FactInput(content="The user phoned the Lisbon office regarding the lease", source="user_direct"),
            session=session,
        )
        # The paraphrase sits just under the exact copy: cosine ~0.98, above the 0.95 dedup threshold.
        base, other = await mock_embeddings.embed(content), await mock_embeddings.embed("unrelated")
        mixed = [0.98 * b + 0.2 * o for b, o in zip(base, other, strict=True)]
        norm = sum(x * x for x in mixed) ** 0.5
        vec = "[" + ",".join(str(x / norm) for x in mixed) + "]"
        await session.execute(
            text("UPDATE heart.facts SET embedding = CAST(:e AS vector) WHERE id = :id"), {"e": vec, "id": para.id}
        )
        july4 = await heart.learn(
            FactInput(content=content, source="user_direct", event_date=date(2026, 7, 4)), session=session
        )
        assert july4.id not in (july2.id, para.id)
        row = (
            await session.execute(
                text("SELECT event_date, confirmation_count FROM heart.facts WHERE id = :id"), {"id": para.id}
            )
        ).one()
        assert row.event_date is None and not row.confirmation_count

    @pytest.mark.asyncio
    async def test_disjoint_row_does_not_zero_admission_novelty(self, heart_with_admission, session, monkeypatch):
        h = heart_with_admission
        april = await h.learn(
            _span(date(2026, 4, 1), date(2026, 4, 30)).model_copy(update={"source": "fact_extractor"}),
            session=session,
        )
        seen: list[list] = []
        real = h.facts._find_max_similarity

        async def spy(embedding, exclude_ids, *args, **kwargs):
            seen.append(list(exclude_ids))
            return await real(embedding, exclude_ids, *args, **kwargs)

        monkeypatch.setattr(h.facts, "_find_max_similarity", spy)
        await h.learn(
            _span(date(2026, 7, 1), date(2026, 7, 30)).model_copy(update={"source": "fact_extractor"}),
            session=session,
        )
        assert seen and april.id in seen[0]


@pytest.mark.asyncio
async def test_resolve_dedup_skips_disjoint_span_hit():
    """Leg 1: a hit whose span shares no day with the candidate's is never its duplicate."""
    hit = SimpleNamespace(
        id=uuid4(),
        content=LISBON,
        score=0.99,
        event_date=None,
        valid_from=date(2026, 4, 1),
        valid_to=date(2026, 4, 30),
    )
    heart = MagicMock()
    heart.find_similar_facts = AsyncMock(return_value=[hit])
    heart.facts.is_distinct_fact = AsyncMock()
    ext = FactExtractor(
        heart=heart,
        settings=SimpleNamespace(fact_dedup_tiebreaker_enabled=False, fact_dedup_threshold=0.92),
        bus=None,
        llm_client=None,
        dedup_via_search=True,
    )
    july = FactInput(content="_", valid_from=date(2026, 7, 1), valid_to=date(2026, 7, 30))
    canonical, _ = await ext._resolve_dedup(LISBON, None, None, july)
    assert canonical is None


@pytest.mark.postgres_only
class TestZeroConfidence:
    @pytest.mark.asyncio
    async def test_zero_confidence_reads_back_zero(self, heart, session):
        content = "The user once mentioned a rumour about the office move"
        stored = await heart.learn(FactInput(subject="office", content=content, source="user_direct"), session=session)
        await session.execute(text("UPDATE heart.facts SET confidence = 0.0 WHERE id = :id"), {"id": stored.id})
        await session.flush()
        session.expire_all()
        detail = await heart.facts.get(stored.id, session=session)
        assert detail.confidence == 0.0
        hits = await heart.find_similar_facts(content, session=session)
        assert next(h for h in hits if h.id == stored.id).confidence == 0.0
        legacy = await heart.facts.fetch_legacy_fields([stored.id], session=session)
        assert legacy[stored.id]["confidence"] == 0.0

    @pytest.mark.asyncio
    async def test_contradiction_does_not_lift_zero_confidence(self, heart, session):
        stored = await heart.learn(
            FactInput(subject="office", content="The office moves to the new building in March", source="user_direct"),
            session=session,
        )
        await session.execute(text("UPDATE heart.facts SET confidence = 0.0 WHERE id = :id"), {"id": stored.id})
        await session.flush()
        session.expire_all()
        await heart.facts.contradict(
            stored.id,
            FactInput(
                subject="office", content="The office move to the new building is cancelled", source="user_direct"
            ),
            session=session,
        )
        orm = await heart.facts._get_fact_orm(stored.id, session)
        assert orm.confidence == 0.0


@pytest.mark.postgres_only
class TestAtomicConfirm:
    @pytest.mark.asyncio
    async def test_confirm_increments_stored_count(self, heart, session):
        stored = await heart.learn(
            FactInput(subject="tea", content="The user drinks green tea every morning", source="user_direct"),
            session=session,
        )
        orm = await heart.facts._get_fact_orm(stored.id, session)
        assert orm.confirmation_count in (0, None)
        # Another writer confirmed it five times; this session's copy is stale.
        await session.execute(
            text("UPDATE heart.facts SET confirmation_count = 5, last_confirmed = NULL WHERE id = :id"),
            {"id": stored.id},
        )
        detail = await heart.facts.confirm(stored.id, session=session)
        assert detail.confirmation_count == 6
        assert detail.last_confirmed is not None
        assert orm.confirmation_count == 6
