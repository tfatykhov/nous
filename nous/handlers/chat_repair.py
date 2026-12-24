"""F127: complete the memory of an owner-chat session that ended with only a part of its conversation.

Before a restart was bridged (nous/heart/chat_history.py), a session's episode kept only what came after the last
restart. Run by the owner, in the Nous container, for the ids of such sessions::

    docker exec <nous container> python -m nous.handlers.chat_repair <session id> [...]            # counts only
    docker exec <nous container> python -m nous.handlers.chat_repair <session id> [...] --apply

For each session with exactly one episode, closed, whose transcript is shorter than the stored chat, ``--apply``
extracts facts from the turns the transcript lacks (with the usual duplicate checks), writes the dialogue chunks and the
summary anew from the whole conversation, and the whole transcript last. So a run that broke off is simply run again,
and a session already whole is left alone. It costs two or more model calls a session. Prints counts and error classes,
never text.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select, text, update

from nous.brain import Brain
from nous.brain.embeddings import EmbeddingProvider
from nous.config import Settings, register_shared_settings
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.heart import Heart
from nous.heart.chat_history import ChatTurn, transcript_lines
from nous.storage.database import Database
from nous.storage.models import Episode

_COMPARED_CHARS = 200


def _squeeze(value: str) -> str:
    return "".join(value.split())


def _missing(turns: list[ChatTurn], transcript: str, max_chars: int) -> list[ChatTurn]:
    """The turns that ``transcript`` lacks. Read backwards, each found before the one after it, so a short message
    said twice is not taken for another. A turn is found by the first paragraph of the message (the mention of a
    file follows it), else by the start of its reply (a live transcript keeps only the text after the last tool)."""
    held, end = _squeeze(transcript), len(_squeeze(transcript))
    missing = []
    for turn in reversed(turns):
        asked, replied = transcript_lines([turn], max_chars)
        for line in (asked.partition("\n\n")[0], replied):
            if (at := held.rfind(_squeeze(line)[:_COMPARED_CHARS], 0, end)) >= 0:
                end = at
                break
        else:
            missing.append(turn)
    return missing[::-1]


async def repair(
    heart: Heart, summarizer: EpisodeSummarizer, extractor: FactExtractor, session_id: str, *, apply: bool
) -> dict[str, Any]:
    """One session. The counts, with ``result``: skipped (why), would repair, failed (where) or repaired."""
    settings = heart.settings
    turns = await heart.chat_history.turns(session_id, whole=True)
    async with heart.db.session() as s:
        episodes = list(
            await s.scalars(
                select(Episode).where(
                    Episode.agent_id == heart.agent_id,
                    Episode.session_id == session_id,
                    Episode.active | Episode.ended_at.is_not(None),  # neither: a trivial one, deleted
                )
            )
        )
    report: dict[str, Any] = {"turns": len(turns), "episodes": len(episodes)}
    if len(episodes) != 1 or episodes[0].ended_at is None:
        return {**report, "result": "skipped: not exactly one closed episode"}
    episode = episodes[0]
    old = episode.transcript or ""
    whole = "\n\n".join(transcript_lines(turns, settings.transcript_message_max_chars))
    missing = _missing(turns, old, settings.transcript_message_max_chars)
    report |= {"missing_turns": len(missing), "chars_before": len(old), "chars_after": len(whole)}
    if not missing or len(whole) <= len(old):
        return {**report, "result": "skipped: nothing is missing"}
    if not apply:
        return {**report, "result": "would repair"}

    part = "\n\n".join(transcript_lines(missing, settings.transcript_message_max_chars))
    decisions = await summarizer._build_decision_context(str(episode.id))
    summary = await summarizer._generate_summary(whole, decisions, started_at=episode.started_at)
    of_part = summary and (
        summary
        if len(missing) == len(turns)
        else await summarizer._generate_summary(part, started_at=episode.started_at)
    )
    if not of_part:
        return {**report, "result": "failed: no summary, nothing was changed"}
    facts = await extractor.extract_and_store(
        of_part, str(episode.id), part, of_part.get("candidate_facts", []), session_id=session_id
    )
    report["facts"] = len(facts)  # new ones and those a candidate repeated
    if settings.episode_chunks_enabled:
        async with heart.db.session() as s:
            await s.execute(
                text(
                    "DELETE FROM heart.episode_chunks "
                    "WHERE agent_id = :a AND episode_id = :e AND source_kind = 'dialogue'"
                ),
                {"a": heart.agent_id, "e": episode.id},
            )
            await s.commit()
        report["chunks"] = await summarizer._chunk_and_store_transcript(episode.id, heart.agent_id, whole)
        if not report["chunks"]:
            return {**report, "result": "failed: no chunks were stored, run it again"}
    await heart.update_episode_summary(episode.id, summary)
    async with heart.db.session() as s:
        await s.execute(update(Episode).where(Episode.id == episode.id).values(transcript=whole))
        await s.commit()
    return {**report, "result": "repaired"}


async def _run(session_ids: Sequence[str], apply: bool) -> int:
    from nous.api.anthropic_client import create_client
    from nous.heart.admission import AdmissionLLMClient
    from nous.main import _load_autonomy
    from nous.runtime_config import RuntimeConfig

    settings = Settings()
    register_shared_settings(settings)
    db = Database(settings)
    await db.connect()
    client = create_client(settings)
    failed = 0
    try:
        async with db.session() as s:
            await RuntimeConfig.get().load_from_db(s, settings.agent_id)
        await _load_autonomy(settings, db)  # the models and limits set in the dashboard
        embeddings = None
        if settings.openai_api_key:
            embeddings = EmbeddingProvider(
                api_key=settings.openai_api_key,
                model=settings.embedding_model,
                dimensions=settings.embedding_dimensions,
                cache_size=settings.embedding_cache_size,
            )
        elif apply:
            print("refused: without the embedding key nothing can be stored")
            return 2
        await client.start()
        heart = Heart(db, settings, embeddings)
        heart.facts.set_llm_client(client, model=settings.contradiction_model)
        if heart.facts._admission_controller is not None:
            heart.facts._admission_controller.llm_client = AdmissionLLMClient(api_client=client)
        summarizer = EpisodeSummarizer(heart, Brain(db, settings, embeddings), settings, None, client)
        extractor = FactExtractor(heart, settings, None, client)
        for number, session_id in enumerate(session_ids, 1):
            try:
                report = await repair(heart, summarizer, extractor, session_id, apply=apply)
            except Exception as exc:
                report = {"result": f"failed: {type(exc).__name__}, run it again"}
            failed += report["result"].startswith("failed")
            print(f"session {number}:", ", ".join(f"{key}={value}" for key, value in report.items()))
    finally:
        await client.close()
        await db.disconnect()
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of ``python -m nous.handlers.chat_repair``."""
    parser = argparse.ArgumentParser(prog="python -m nous.handlers.chat_repair", description=__doc__.splitlines()[0])
    parser.add_argument("session_ids", nargs="+", metavar="session_id")
    parser.add_argument("--apply", action="store_true", help="write; without it only the counts are printed")
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)  # the memory paths may log a snippet of what they store
    return asyncio.run(_run(args.session_ids, args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
