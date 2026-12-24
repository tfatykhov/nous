"""Tests for F039 correction extractor handler."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nous.events import Event


class _AsyncCtx:
    def __init__(self, s):
        self._s = s

    async def __aenter__(self):
        return self._s

    async def __aexit__(self, *a):
        pass


class TestCorrectionExtractor:
    @pytest.mark.asyncio
    async def test_skip_when_disabled(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = False
        bus = MagicMock()
        bus.on = MagicMock()
        db = MagicMock()
        heart = MagicMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=None,
            heart=heart,
            agent_id="test",
        )
        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            data={
                "interactive_only": True,
                "episode_id": str(uuid.uuid4()),
                "signals": [{"type": "corrected", "confidence": 0.9, "evidence": "User corrected"}],
            },
        )
        await extractor.handle(event)
        # heart.learn should not be called when disabled
        heart.learn.assert_not_called()

    @pytest.mark.asyncio
    async def test_skip_when_no_corrected_signals(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        bus = MagicMock()
        bus.on = MagicMock()
        db = MagicMock()
        heart = MagicMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=None,
            heart=heart,
            agent_id="test",
        )
        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            data={
                "interactive_only": True,
                "episode_id": str(uuid.uuid4()),
                "signals": [{"type": "completed", "confidence": 0.8, "evidence": "Task done"}],
            },
        )
        await extractor.handle(event)
        heart.learn.assert_not_called()

    @pytest.mark.asyncio
    async def test_skip_when_no_episode_id(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        bus = MagicMock()
        bus.on = MagicMock()
        db = MagicMock()
        heart = MagicMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=None,
            heart=heart,
            agent_id="test",
        )
        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            data={
                "interactive_only": True,
                "signals": [{"type": "corrected", "confidence": 0.9, "evidence": "correction"}],
            },
        )
        await extractor.handle(event)
        heart.learn.assert_not_called()

    @pytest.mark.asyncio
    async def test_extract_fact_from_correction(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()

        # Mock DB session to return an episode
        mock_episode = MagicMock()
        mock_episode.transcript = "User: Do X\nAssistant: Did Y\nUser: No, I meant X"
        mock_episode.structured_summary = {"outcome": "corrected"}
        mock_episode.summary = "User corrected the AI"

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_episode

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)

        db = MagicMock()
        db.session = MagicMock(return_value=_AsyncCtx(mock_session))

        heart = MagicMock()
        heart.learn = AsyncMock()
        heart.add_censor = AsyncMock()

        llm_client = AsyncMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=llm_client,
            heart=heart,
            agent_id="test",
        )

        with patch("nous.handlers.correction_extractor.call_background_llm", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = '{"principle": "Always ask for clarification when the request is ambiguous before proceeding", "subject": "communication", "is_censor": false, "censor_pattern": null, "confidence": 0.85}'

            event = Event(
                type="outcome_signals_detected",
                agent_id="test",
                data={
                    "interactive_only": True,
                    "episode_id": str(uuid.uuid4()),
                    "signals": [{"type": "corrected", "confidence": 0.9, "evidence": "User said no"}],
                },
            )
            await extractor.handle(event)

            heart.learn.assert_called_once()
            fact_input = heart.learn.call_args[0][0]
            assert "clarification" in fact_input.content.lower()
            assert fact_input.source == "correction_extraction"
            assert fact_input.category == "rule"
            assert "correction" in fact_input.tags

    @pytest.mark.asyncio
    async def test_never_do_pattern_is_only_a_fact(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()

        mock_episode = MagicMock()
        mock_episode.transcript = "User: Don't ever do that again"
        mock_episode.structured_summary = {}
        mock_episode.summary = "User told AI never to do something"

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_episode

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)

        db = MagicMock()
        db.session = MagicMock(return_value=_AsyncCtx(mock_session))

        heart = MagicMock()
        heart.learn = AsyncMock()
        heart.add_censor = AsyncMock()

        llm_client = AsyncMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=llm_client,
            heart=heart,
            agent_id="test",
        )

        with patch("nous.handlers.correction_extractor.call_background_llm", new_callable=AsyncMock) as mock_llm:
            mock_llm.return_value = '{"principle": "Never make assumptions about user preferences without asking first and confirming", "subject": "user interaction", "is_censor": true, "censor_pattern": "assume user preference", "confidence": 0.9}'

            event = Event(
                type="outcome_signals_detected",
                agent_id="test",
                data={
                    "interactive_only": True,
                    "episode_id": str(uuid.uuid4()),
                    "signals": [{"type": "corrected", "confidence": 0.95, "evidence": "Don't ever"}],
                },
            )
            await extractor.handle(event)

            heart.learn.assert_called_once()
            heart.add_censor.assert_not_called()
            fact = heart.learn.call_args.args[0]
            assert fact.category == "rule" and fact.tags == ["correction", "auto:f039"]
            assert fact.mentioned_at is not None
            assert "is_censor" not in mock_llm.call_args.args[3]
            assert "censor_pattern" not in mock_llm.call_args.args[3]

    @pytest.mark.asyncio
    async def test_skip_short_principle(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        settings.background_model = "test-model"
        bus = MagicMock()
        bus.on = MagicMock()

        mock_episode = MagicMock()
        mock_episode.transcript = "short"
        mock_episode.structured_summary = {}
        mock_episode.summary = ""

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_episode

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)

        db = MagicMock()
        db.session = MagicMock(return_value=_AsyncCtx(mock_session))

        heart = MagicMock()
        heart.learn = AsyncMock()

        llm_client = AsyncMock()

        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=llm_client,
            heart=heart,
            agent_id="test",
        )

        with patch("nous.handlers.correction_extractor.call_background_llm", new_callable=AsyncMock) as mock_llm:
            # Return a principle that's too short
            mock_llm.return_value = '{"principle": "Be careful", "subject": "general", "is_censor": false, "censor_pattern": null, "confidence": 0.5}'

            event = Event(
                type="outcome_signals_detected",
                agent_id="test",
                data={
                    "interactive_only": True,
                    "episode_id": str(uuid.uuid4()),
                    "signals": [{"type": "corrected", "confidence": 0.7, "evidence": "wrong"}],
                },
            )
            await extractor.handle(event)

            # Short principle should be skipped
            heart.learn.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_llm_returns_none(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        bus = MagicMock()
        bus.on = MagicMock()

        mock_episode = MagicMock()
        mock_episode.transcript = "some transcript"
        mock_episode.structured_summary = {}
        mock_episode.summary = ""

        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_episode

        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)

        db = MagicMock()
        db.session = MagicMock(return_value=_AsyncCtx(mock_session))

        heart = MagicMock()
        heart.learn = AsyncMock()

        # No LLM client
        extractor = CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=None,
            heart=heart,
            agent_id="test",
        )

        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            data={
                "interactive_only": True,
                "episode_id": str(uuid.uuid4()),
                "signals": [{"type": "corrected", "confidence": 0.9, "evidence": "wrong"}],
            },
        )
        await extractor.handle(event)
        heart.learn.assert_not_called()

    @pytest.mark.asyncio
    async def test_thinking_only_reply_is_logged_and_budget_covers_thinking(self, caplog):
        """Sonnet 5.5 thinks unasked in the same budget: a reply cut off while thinking has no text. The
        correction is skipped with one WARNING naming the purpose and episode, no text; the budget is 4000."""
        import logging

        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        settings.background_model = "claude-sonnet-5-5"
        bus = MagicMock()
        mock_episode = MagicMock()
        mock_episode.transcript = "Secret transcript text"
        mock_episode.structured_summary = {"outcome": "corrected"}
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = mock_episode
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(return_value=mock_result)
        db = MagicMock()
        db.session = MagicMock(return_value=_AsyncCtx(mock_session))
        heart = MagicMock()
        heart.learn = AsyncMock()
        response = MagicMock()
        response.stop_reason = "max_tokens"
        response.content = [{"type": "thinking", "thinking": "", "signature": "s"}]
        llm_client = AsyncMock()
        llm_client.call = AsyncMock(return_value=response)
        extractor = CorrectionExtractor(
            db=db, settings=settings, bus=bus, llm_client=llm_client, heart=heart, agent_id="test"
        )
        episode_id = str(uuid.uuid4())
        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            data={
                "interactive_only": True,
                "episode_id": episode_id,
                "signals": [{"type": "corrected", "evidence": "Secret evidence"}],
            },
        )

        with caplog.at_level(logging.WARNING, logger="nous.handlers.correction_extractor"):
            await extractor.handle(event)

        assert llm_client.call.await_count == 1
        assert llm_client.call.call_args.args[0]["max_tokens"] == 4000
        heart.learn.assert_not_called()
        lines = [r.getMessage() for r in caplog.records if r.name == "nous.handlers.correction_extractor"]
        assert len(lines) == 1
        assert "correction_extractor" in lines[0] and episode_id in lines[0]
        assert "Secret" not in lines[0]

    @pytest.mark.asyncio
    async def test_registers_on_bus(self):
        from nous.handlers.correction_extractor import CorrectionExtractor

        settings = MagicMock()
        settings.correction_extraction_enabled = True
        settings.correction_min_principle_chars = 20
        bus = MagicMock()
        bus.on = MagicMock()
        db = MagicMock()
        heart = MagicMock()

        CorrectionExtractor(
            db=db,
            settings=settings,
            bus=bus,
            llm_client=None,
            heart=heart,
            agent_id="test",
        )

        bus.on.assert_called_once()
        assert bus.on.call_args[0][0] == "outcome_signals_detected"


@pytest.mark.parametrize(
    "sid, marker",
    [
        ("dag-summary-1", True),
        ("schedule-1", True),
        ("subtask-1", True),
        ("claude-job", True),
        ("chat", False),
        ("chat", None),
    ],
)
async def test_session_corrections_require_conversation(sid, marker):
    from nous.config import Settings
    from nous.handlers.correction_extractor import CorrectionExtractor

    db, heart = MagicMock(), AsyncMock()
    handler = CorrectionExtractor(db, Settings(_env_file=None), MagicMock(), AsyncMock(), heart, "test")
    event = Event(
        type="outcome_signals_detected",
        agent_id="test",
        session_id=sid,
        data={
            "interactive_only": marker,
            "episode_id": str(uuid.uuid4()),
            "signals": [{"type": "corrected"}],
        },
    )
    with patch("nous.handlers.correction_extractor.call_background_llm") as llm:
        await handler.handle(event)
        llm.assert_not_called()
    db.session.assert_not_called()
    heart.learn.assert_not_awaited()


@pytest.mark.parametrize("source", ["correction_extraction", "inline_correction"])
@pytest.mark.parametrize("strict", [False, True])
async def test_correction_admission(source, strict, heart, heart_with_strict_admission, session, caplog, monkeypatch):
    from functools import partial

    from sqlalchemy import select

    from nous.cognitive.monitor import MonitorEngine
    from nous.config import Settings
    from nous.handlers.correction_extractor import CorrectionExtractor
    from nous.storage.models import Fact

    settings = Settings(_env_file=None)
    target = heart_with_strict_admission if strict else heart
    monkeypatch.setattr(target, "learn", partial(target.learn, session=session))
    monkeypatch.setattr(target, "add_censor", AsyncMock())
    principle = "Always show dates in UTC"
    assert len(principle) == 24
    llm = AsyncMock(return_value='{"principle":"Always show dates in UTC","subject":"dates","confidence":0.6}')
    caplog.set_level("INFO")
    if source == "correction_extraction":
        db = MagicMock()
        db.session.return_value = _AsyncCtx(session)
        handler = CorrectionExtractor(db, settings, MagicMock(), AsyncMock(), target, "test")
        event = Event(
            type="outcome_signals_detected",
            agent_id="test",
            session_id="chat",
            data={
                "interactive_only": True,
                "episode_id": str(uuid.uuid4()),
                "signals": [{"type": "corrected"}],
            },
        )
        with patch("nous.handlers.correction_extractor.call_background_llm", llm):
            await handler.handle(event)
    else:
        monitor = MonitorEngine(MagicMock(), target, settings)
        monitor._llm_client = AsyncMock()
        with patch("nous.handlers.call_background_llm", llm):
            result = await monitor.detect_and_extract_correction("Wrong, use UTC", "ok", "chat", session=session)
        assert (result is None) == strict

    llm.assert_awaited_once()
    target.add_censor.assert_not_awaited()
    row = await session.scalar(select(Fact).where(Fact.content == principle, Fact.source == source))
    if strict:
        assert row is None
        assert "correction was not kept" in caplog.text and "Stored correction" not in caplog.text
    else:
        assert row is not None and row.category == "rule" and row.mentioned_at is not None
        assert "correction was not kept" not in caplog.text
