"""Tests for 003.2 Frame-Tagged Encoding.

Verifies:
- Facts/procedures store encoded_frame and encoded_censors
- Backward compatibility (NULL frame columns)
- Episode compression_tier defaults to 'raw'
"""

from __future__ import annotations

import pytest

# ---------------------------------------------------------------------------
# ORM model tests (require DB fixtures)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_learn_fact_with_frame(db, session, mock_embeddings):
    """Fact stored with encoded_frame and encoded_censors."""
    from nous.heart.facts import FactManager
    from nous.heart.schemas import FactInput

    mgr = FactManager(db, mock_embeddings, "test-agent")
    inp = FactInput(content="Postgres handles 80MB/year fine", category="architecture")
    detail = await mgr.learn(
        inp,
        session=session,
        encoded_frame="decision",
        encoded_censors=["no-premature-opt"],
    )
    assert detail is not None

    # Verify stored in DB
    from sqlalchemy import select

    from nous.storage.models import Fact

    result = await session.execute(select(Fact).where(Fact.id == detail.id))
    fact = result.scalar_one()
    assert fact.encoded_frame == "decision"
    assert fact.encoded_censors == ["no-premature-opt"]


@pytest.mark.asyncio
async def test_learn_fact_no_frame_backward_compat(db, session, mock_embeddings):
    """Existing API still works — NULL frame columns."""
    from nous.heart.facts import FactManager
    from nous.heart.schemas import FactInput

    mgr = FactManager(db, mock_embeddings, "test-agent")
    inp = FactInput(content="Python is a dynamically typed programming language", category="tech")
    detail = await mgr.learn(inp, session=session)
    assert detail is not None

    from sqlalchemy import select

    from nous.storage.models import Fact

    result = await session.execute(select(Fact).where(Fact.id == detail.id))
    fact = result.scalar_one()
    assert fact.encoded_frame is None
    assert fact.encoded_censors is None


@pytest.mark.asyncio
async def test_episode_compression_tier_default(db, session):
    """New episodes get compression_tier='raw'."""
    from datetime import UTC, datetime

    from nous.storage.models import Episode

    ep = Episode(
        agent_id="test-agent",
        summary="Test episode",
        started_at=datetime.now(UTC),
    )
    session.add(ep)
    await session.flush()

    from sqlalchemy import select

    result = await session.execute(select(Episode).where(Episode.id == ep.id))
    episode = result.scalar_one()
    assert episode.compression_tier == "raw"


@pytest.mark.asyncio
async def test_procedure_frame_encoding(db, session):
    """Procedures also get frame metadata."""
    from nous.storage.models import Procedure

    proc = Procedure(
        agent_id="test-agent",
        name="Deploy to production",
        domain="devops",
        encoded_frame="task",
        encoded_censors=["require-review"],
    )
    session.add(proc)
    await session.flush()

    from sqlalchemy import select

    result = await session.execute(select(Procedure).where(Procedure.id == proc.id))
    procedure = result.scalar_one()
    assert procedure.encoded_frame == "task"
    assert procedure.encoded_censors == ["require-review"]
