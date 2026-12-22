"""Regression test for F022 orphan-rate audit (2026-04-30):
fact_extractor must populate FactInput.source_episode_id so
link_episode_deterministic can create extracted_from edges.

Pre-fix: every extracted fact landed with source_episode_id=NULL,
breaking the link_episode_deterministic SQL query and contributing
to the 60.4% episode orphan rate measured in production.
"""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from nous.handlers.fact_extractor import _parse_episode_uuid


class TestParseEpisodeUuid:
    def test_valid_uuid_returns_uuid(self):
        u = uuid4()
        assert _parse_episode_uuid(str(u)) == u

    def test_missing_returns_none(self):
        assert _parse_episode_uuid(None) is None
        assert _parse_episode_uuid("") is None

    def test_question_mark_sentinel_returns_none(self):
        """The handle() path falls back to '?' when event data is missing
        an episode_id. Must convert to None, not raise."""
        assert _parse_episode_uuid("?") is None

    def test_garbage_returns_none(self):
        """Defensive — never raise on malformed input."""
        assert _parse_episode_uuid("not-a-uuid") is None
        assert _parse_episode_uuid("12345") is None


class TestFactExtractorPopulatesSourceEpisodeId:
    """Verify both fact-creation paths in fact_extractor pass episode_id
    through to FactInput.source_episode_id.

    Uses light monkey-patching to capture FactInput calls without
    requiring a real DB or LLM.
    """

    @pytest.mark.asyncio
    async def test_candidate_facts_path_sets_episode_id(self, monkeypatch):
        from nous.handlers import fact_extractor as fe_mod
        from nous.heart.schemas import FactInput

        captured: list[FactInput] = []

        class _StubResult:
            id = uuid4()

        class _StubHeart:
            async def search_facts(self, *a, **kw):
                return []

            async def learn(self, fact_input: FactInput):
                captured.append(fact_input)
                return _StubResult()

        class _StubSettings:
            fact_dedup_threshold = 0.92

        ep_id = str(uuid4())
        ext = fe_mod.FactExtractor.__new__(fe_mod.FactExtractor)
        ext._heart = _StubHeart()
        ext._settings = _StubSettings()
        ext._dedup_via_search = False
        ext._llm = None

        await ext._store_candidate_facts(
            candidates=[{"content": "Tim likes coffee", "subject": "Tim",
                         "category": "preference"}],
            episode_id=ep_id,
            transcript=None,
        )

        assert len(captured) == 1
        assert captured[0].source_episode_id == UUID(ep_id), (
            "candidate-facts path must populate source_episode_id"
        )

    @pytest.mark.asyncio
    async def test_extracted_facts_path_sets_episode_id(self, monkeypatch):
        from nous.handlers import fact_extractor as fe_mod
        from nous.heart.schemas import FactInput

        captured: list[FactInput] = []

        class _StubResult:
            id = uuid4()

        class _StubHeart:
            async def search_facts(self, *a, **kw):
                return []

            async def learn(self, fact_input: FactInput):
                captured.append(fact_input)
                return _StubResult()

        class _StubSettings:
            fact_dedup_threshold = 0.92

        ep_id = str(uuid4())
        ext = fe_mod.FactExtractor.__new__(fe_mod.FactExtractor)
        ext._heart = _StubHeart()
        ext._settings = _StubSettings()
        ext._dedup_via_search = False
        ext._llm = None

        await ext._store_extracted_facts(
            candidates=[{"content": "Use Postgres", "subject": "stack",
                         "category": "tool", "confidence": 0.9}],
            episode_id=ep_id,
            transcript=None,
        )

        assert len(captured) == 1
        assert captured[0].source_episode_id == UUID(ep_id), (
            "LLM-extracted path must populate source_episode_id"
        )

    @pytest.mark.asyncio
    async def test_question_mark_episode_id_yields_none(self, monkeypatch):
        """Defensive: when handle() can't find episode_id and falls back to
        '?', FactInput.source_episode_id is None (not a parse error)."""
        from nous.handlers import fact_extractor as fe_mod
        from nous.heart.schemas import FactInput

        captured: list[FactInput] = []

        class _StubResult:
            id = uuid4()

        class _StubHeart:
            async def search_facts(self, *a, **kw):
                return []

            async def learn(self, fact_input: FactInput):
                captured.append(fact_input)
                return _StubResult()

        class _StubSettings:
            fact_dedup_threshold = 0.92

        ext = fe_mod.FactExtractor.__new__(fe_mod.FactExtractor)
        ext._heart = _StubHeart()
        ext._settings = _StubSettings()
        ext._dedup_via_search = False
        ext._llm = None

        await ext._store_candidate_facts(
            candidates=[{"content": "x" * 30, "subject": "test",
                         "category": "concept"}],
            episode_id="?",  # sentinel from handle() fallback
            transcript=None,
        )
        assert captured[0].source_episode_id is None


class TestFactsAreLinkedToTheirEpisode:
    """The summarizer links an episode before its facts are extracted, so ``handle`` links them once they are stored."""

    @staticmethod
    def _extractor(graph_linker, extract):
        from unittest.mock import AsyncMock, MagicMock

        from nous.config import Settings
        from nous.handlers.fact_extractor import FactExtractor

        ext = FactExtractor(MagicMock(), Settings(_env_file=None), None, AsyncMock(), graph_linker=graph_linker)
        ext.extract_and_store = extract
        return ext

    @staticmethod
    def _event(episode_id):
        from nous.events import Event

        return Event(
            type="episode_summarized", agent_id="a", data={"summary": {"title": "t"}, "episode_id": str(episode_id)}
        )

    @pytest.mark.asyncio
    async def test_a_failed_link_does_not_fail_the_extraction(self):
        from unittest.mock import AsyncMock, MagicMock

        linker = MagicMock()
        linker.db.session.side_effect = RuntimeError("no database")
        await self._extractor(linker, AsyncMock(return_value=[uuid4()])).handle(self._event(uuid4()))
        linker.db.session.assert_called_once()

    @pytest.mark.postgres_only
    @pytest.mark.asyncio
    async def test_new_and_restated_facts_are_linked_after_extraction(self, db, mock_embeddings):
        from sqlalchemy import text

        from nous.brain.graph_linker import GraphLinker
        from nous.config import Settings

        agent = f"fx-link-{uuid4().hex[:8]}"
        earlier, now, new, restated, retired, other = (uuid4() for _ in range(6))

        async def fact(session, fid, episode, active=True, source="episode_summarizer"):
            await session.execute(
                text(
                    "INSERT INTO heart.facts (id, agent_id, content, source, source_episode_id, active) "
                    "VALUES (:id, :a, :c, :src, :e, :on)"
                ),
                {"id": fid, "a": agent, "c": f"fact {fid}", "src": source, "e": episode, "on": active},
            )

        try:
            async with db.session() as s:
                await s.execute(text("INSERT INTO nous_system.agents (id, name) VALUES (:a, 'x')"), {"a": agent})
                for eid in (earlier, now):
                    await s.execute(
                        text(
                            "INSERT INTO heart.episodes (id, agent_id, summary, started_at, active, tags) "
                            "VALUES (:id, :a, 'an episode', now(), true, '{}')"
                        ),
                        {"id": eid, "a": agent},
                    )
                await fact(s, restated, earlier)
                await fact(s, other, earlier)
                await s.commit()

            async def extract(**_):
                async with db.session() as s:
                    await fact(s, new, now)
                    await fact(s, retired, now, active=False)
                    await fact(s, uuid4(), now, source="exemplar_extractor")
                    await s.commit()
                return [new, restated]

            linker = GraphLinker(db, mock_embeddings, Settings(_env_file=None), agent)
            await self._extractor(linker, extract).handle(self._event(now))

            async with db.session() as s:
                rows = await s.execute(
                    text("SELECT source_id, target_id, relation FROM brain.graph_edges WHERE agent_id = :a"),
                    {"a": agent},
                )
                assert {tuple(r) for r in rows} == {(new, now, "extracted_from"), (restated, now, "extracted_from")}
        finally:
            async with db.session() as s:
                for table in ("brain.graph_edges", "heart.facts", "heart.episodes"):
                    await s.execute(text(f"DELETE FROM {table} WHERE agent_id = :a"), {"a": agent})
                await s.execute(text("DELETE FROM nous_system.agents WHERE id = :a"), {"a": agent})
                await s.commit()

    def test_the_app_gives_the_extractor_its_linker(self):
        """Without it nothing is linked, and nothing is logged."""
        import inspect

        from nous import main

        src = inspect.getsource(main.create_components)
        assert "FactExtractor(heart, settings, bus, api_client, graph_linker=graph_linker)" in src
