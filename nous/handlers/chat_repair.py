"""F127: complete the memory of conversations that ended with only a part of what was said.

Before a restart was bridged (nous/heart/chat_transcript.py), a session's episode kept only what came after the last
restart. Run by the owner, in the Nous container, for the ids of such sessions::

    docker exec <nous container> python -m nous.handlers.chat_repair <session id> [...]            # counts only
    docker exec <nous container> python -m nous.handlers.chat_repair <session id> [...] --apply

The text comes from one of two places:

- ``heart.chat_messages``: the whole transcript, summary and dialogue chunks are written anew, and facts are extracted
  from the turns the transcript lacked (with the usual duplicate checks).
- ``nous_system.agent_turn_log``, for a session without rows there: it keeps 30 days, and of a long text only the start
  and the end. So the turns missing before the stored transcript are put in front of it, each cut marked, and the
  summary and the chunks are written anew. No facts: half a reply can say the opposite of the whole one.

Only a session with exactly one episode is touched, and not one that may still go on. An abandoned episode becomes a
normal closed one. The transcript is written last, so a run that broke off is simply run again, and a session already
whole is left alone. It costs one or two summary calls a session, and those of the fact checks. Prints counts and error
classes, never text.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, text, update

from nous.brain import Brain
from nous.brain.embeddings import EmbeddingProvider
from nous.config import Settings, register_shared_settings
from nous.handlers.episode_summarizer import EpisodeSummarizer
from nous.handlers.fact_extractor import FactExtractor
from nous.heart import Heart
from nous.heart.chat_transcript import ChatTurn, transcript_lines
from nous.heart.temporal import exact_day_dates_on
from nous.storage.database import Database
from nous.storage.models import AgentTurnLog, Episode, Event

_COMPARED_CHARS = 200
_LOG_CUT = "\n…[middle cut]…\n"  # detail_text (nous/cognitive/ledger_store.py)
_SHORTENED = "\n[shortened: the middle of this message was not kept]\n"


def _squeeze(value: str) -> str:
    return "".join(value.split())


def _missing(turns: list[ChatTurn], transcript: str, max_chars: int) -> list[ChatTurn]:
    """The turns that ``transcript`` lacks. Read backwards, each found before the one after it, so a short message
    said twice is not taken for another. A turn is found by the first paragraph of the message (the mention of a
    file follows it), else by the start of its reply (which the turn log and older transcripts
    have only from after the last tool)."""
    held, end = _squeeze(transcript), len(_squeeze(transcript))
    missing = []
    for turn in reversed(turns):
        asked, replied = transcript_lines([turn], max_chars)
        for line in (asked.partition("\n\n")[0], replied):
            if (at := held.rfind(_squeeze(line.partition(_SHORTENED)[0])[:_COMPARED_CHARS], 0, end)) >= 0:
                end = at
                break
        else:
            missing.append(turn)
    return missing[::-1]


async def _logged_turns(heart: Heart, session_id: str) -> list[ChatTurn]:
    """The session's own interactive turns as the turn log keeps them."""
    async with heart.db.session() as s:
        rows = await s.scalars(
            select(AgentTurnLog)
            .where(
                AgentTurnLog.agent_id == heart.agent_id,
                AgentTurnLog.session_id == session_id,
                AgentTurnLog.parent_session_id.is_(None),
                AgentTurnLog.context_kind == "interactive",
            )
            .order_by(AgentTurnLog.started_at)
        )
        return [
            ChatTurn(
                user=(row.trigger_text or "[empty message]").replace(_LOG_CUT, _SHORTENED),
                assistant=(row.reply_text or "[no reply]").replace(_LOG_CUT, _SHORTENED),
                asked_at=row.started_at,
                ended_at=row.ended_at or row.started_at,
                used_tools=bool(row.tool_call_count),
            )
            for row in rows
        ]


async def _has_evidence(heart: Heart, episode: Episode) -> bool:
    """Whether events hold places in the transcript (``record_start_evidence``). A new one makes them invalid, and
    they can only be written anew from the chat, where it is known who said what."""
    async with heart.db.session() as s:
        found = await s.scalar(
            select(Event.id)
            .where(
                Event.agent_id == heart.agent_id,
                Event.event_type.in_(("start_evidence", "move_assertion")),
                Event.data["episode_id"].astext == str(episode.id),
            )
            .limit(1)
        )
    return found is not None


async def repair(
    heart: Heart, summarizer: EpisodeSummarizer, extractor: FactExtractor, session_id: str, *, apply: bool
) -> dict[str, Any]:
    """One session. The counts, with ``result``: skipped (why), would repair, failed (where) or repaired."""
    settings = heart.settings
    max_chars = settings.transcript_message_max_chars
    turns = await heart.chat_transcript.turns(session_id, whole=True)
    from_log = not turns
    if from_log:
        turns = await _logged_turns(heart, session_id)
    async with heart.db.session() as s:
        episodes = list(
            await s.scalars(
                select(Episode).where(
                    Episode.agent_id == heart.agent_id,
                    Episode.session_id == session_id,
                    # None of these: a trivial one, deleted.
                    or_(Episode.active, Episode.ended_at.is_not(None), Episode.outcome == "abandoned"),
                )
            )
        )
    report: dict[str, Any] = {
        "source": "turn log" if from_log else "chat",
        "turns": len(turns),
        "episodes": len(episodes),
    }
    if not turns or len(episodes) != 1:
        return {**report, "result": "skipped: no turns, or not exactly one episode"}
    episode = episodes[0]
    idle = timedelta(hours=settings.abandoned_recovery_min_age_hours)
    if episode.active and (not from_log or turns[-1].ended_at > datetime.now(UTC) - idle):
        return {**report, "result": "skipped: still open, the server ends it"}

    old = episode.transcript or ""
    missing = _missing(turns, old, max_chars)
    if from_log:
        # The stored transcript is fuller than the log, so it stays and only what came before it is added.
        leading = [turn for turn, first in zip(missing, turns) if turn is first]
        report["missing_later"] = len(missing) - len(leading)  # never added: their place is not known
        missing = leading
    part = "\n\n".join(transcript_lines(missing, max_chars))
    whole = "\n\n".join(filter(None, (part, old)) if from_log else transcript_lines(turns, max_chars))
    report |= {
        "missing_turns": len(missing),
        "shortened_texts": sum((turn.user + turn.assistant).count(_SHORTENED) for turn in missing),
        "chars_before": len(old),
        "chars_after": len(whole),
    }
    if not missing or len(whole) <= len(old):
        return {**report, "result": "skipped: nothing is missing"}
    if (from_log or not exact_day_dates_on(settings)) and await _has_evidence(heart, episode):
        return {**report, "result": "skipped: evidence for dates points into its transcript"}
    if not apply:
        return {**report, "result": "would repair"}

    decisions = await summarizer._build_decision_context(str(episode.id))
    summary = await summarizer._generate_summary(whole, decisions, started_at=episode.started_at)
    of_part = summary
    if summary and not from_log and len(missing) < len(turns):
        of_part = await summarizer._generate_summary(part, started_at=episode.started_at)
    if not of_part:
        return {**report, "result": "failed: no summary, nothing was changed"}
    if not from_log:
        facts = await extractor.extract_and_store(
            of_part, str(episode.id), part, of_part.get("candidate_facts", []), session_id=session_id
        )
        report["facts"] = len(facts)  # new ones and those a candidate repeated
    if settings.episode_chunks_enabled and len(whole) >= settings.episode_chunk_min_transcript_chars:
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
    values: dict[str, Any] = {"transcript": whole}
    if episode.active or episode.outcome == "abandoned":
        end = max(turns[-1].ended_at, episode.started_at)
        values |= {
            "active": False,
            "outcome": "partial",  # as the sleep closes an episode it recovered
            "ended_at": end,
            "duration_seconds": int((end - episode.started_at).total_seconds()),
        }
    async with heart.db.session() as s:
        await s.execute(update(Episode).where(Episode.id == episode.id).values(**values))
        if not from_log:  # as end_session does; it records nothing while exact-day dates are off
            await heart.facts.record_start_evidence(episode.id, transcript_lines(turns, max_chars), session=s)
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
