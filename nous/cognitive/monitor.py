"""Monitor engine — post-turn self-assessment and learning.

After each turn:
1. Assess: Was the outcome surprising?
2. Learn: Track tool recovery and successful decisions.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.brain import Brain
from nous.cognitive.schemas import Assessment, FrameSelection, TurnResult
from nous.config import Settings
from nous.heart.heart import Heart
from nous.heart.schemas import FactInput, FactRejected

logger = logging.getLogger(__name__)

# F039: Patterns indicating user corrections
_CORRECTION_PATTERNS = [
    "no, actually", "that's wrong", "that's not right", "not what i",
    "you misunderstood", "i meant", "correction:", "no no",
    "wrong,", "that's incorrect", "don't do that", "never do that",
    "stop doing", "i said", "i already told you",
]

# Patterns that indicate transient errors
_TRANSIENT_PATTERNS = [
    "timeout",
    "timed out",
    "rate limit",
    "rate_limit",
    "429",
    "503",
    "connection refused",
    "network error",
    "econnreset",
    "etimedout",
]


def _recovery_pair_id(pair: dict) -> str:
    """Citable ID of one error→recovery pair for the procedure lesson gate.

    The pairs live only in memory and have no database ID, so the ID is a short hash of
    what was observed (tool, error and recovery tools, not the reply text, which differs every
    time): the same observation gets the same ID in every session, and the evidence notes
    stored with a procedure stay meaningful after the session ends.
    """
    observed = "|".join([pair["error"]["tool"], pair["error"]["error"], ",".join(pair["recovery"])])
    return "r-" + hashlib.sha256(observed.encode()).hexdigest()[:10]


class MonitorEngine:
    """Post-turn self-assessment and learning.

    After each turn:
    1. Assess: Was the outcome surprising?
    2. Learn: Track tool recovery and successful decisions.
    """

    def __init__(self, brain: Brain, heart: Heart, settings: Settings) -> None:
        self._brain = brain
        self._heart = heart
        self._settings = settings
        # F012: Track error→recovery pairs for procedure learning
        self._error_recovery_pairs: dict[str, list[dict]] = {}
        self._last_errors: dict[str, list[dict]] = {}
        self._session_procedure_counts: dict[str, int] = {}
        self._procedure_learner = None  # Set externally if F012 enabled
        self._llm_client = None  # Set externally if F039 correction extraction enabled

    async def assess(
        self,
        agent_id: str,
        session_id: str,
        turn_result: TurnResult,
        decision_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> Assessment:
        """Evaluate what happened during the turn.

        Steps:
        1. If decision_id exists, fetch the decision from Brain
        2. Calculate surprise_level (P2-3: structural checks only):
           - 0.9 if turn_result.error is not None (turn-level error)
           - 0.3 if any tool_result.error exists
           - 0.0 otherwise
        3. Return Assessment
        """
        intended = None
        if decision_id:
            try:
                detail = await self._brain.get(UUID(decision_id), session=session)
                if detail:
                    intended = detail.description
            except Exception:
                logger.warning("Failed to fetch decision %s for assessment", decision_id)

        # P2-3: Structural surprise only -- no text matching
        surprise_level = 0.0
        if turn_result.error is not None:
            surprise_level = 0.9
        elif any(tr.error for tr in turn_result.tool_results):
            surprise_level = 0.3

        return Assessment(
            decision_id=decision_id,
            intended=intended,
            actual=turn_result.response_text[:200],
            surprise_level=surprise_level,
        )

    async def learn(
        self,
        agent_id: str,
        session_id: str,
        assessment: Assessment,
        turn_result: TurnResult,
        frame: FrameSelection,
        episode_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> Assessment:
        """Learn from tool recovery and record successful deliberations."""
        # F012: Track error→recovery pairs for procedure learning
        has_tool_errors = any(tr.error for tr in turn_result.tool_results)
        if has_tool_errors:
            # Record pending errors for this session
            for tr in turn_result.tool_results:
                if tr.error and not self._is_transient_error(tr.error):
                    if session_id not in self._last_errors:
                        self._last_errors[session_id] = []
                    self._last_errors[session_id].append({
                        "tool": tr.tool_name,
                        "error": tr.error[:200],
                    })
        elif self._last_errors.get(session_id):
            # Successful turn after errors = recovery
            recovery_tools = [
                tr.tool_name for tr in turn_result.tool_results if not tr.error
            ]
            if recovery_tools:
                pending = self._last_errors.pop(session_id, [])
                if session_id not in self._error_recovery_pairs:
                    self._error_recovery_pairs[session_id] = []
                for err_info in pending:
                    self._error_recovery_pairs[session_id].append({
                        "error": err_info,
                        "recovery": recovery_tools,
                        "context": turn_result.response_text[:200],
                    })

                # Check if trigger count reached
                pairs = self._error_recovery_pairs[session_id]
                trigger = getattr(self._settings, "procedure_monitor_trigger_count", 3)
                session_proc_count = self._session_procedure_counts.get(session_id, 0)
                max_per_session = getattr(self._settings, "procedure_max_per_session", 1)

                if (
                    len(pairs) >= trigger
                    and session_proc_count < max_per_session
                    and self._procedure_learner is not None
                ):
                    try:
                        await self._try_create_recovery_procedure(session_id, pairs)
                    except Exception:
                        logger.warning("Recovery procedure creation failed")

        # Record success thought if deliberation active and no errors
        if assessment.decision_id and turn_result.error is None:
            has_tool_errors = any(tr.error for tr in turn_result.tool_results)
            if not has_tool_errors:
                try:
                    await self._brain.think(
                        UUID(assessment.decision_id),
                        "Turn completed successfully",
                        session=session,
                    )
                except Exception:
                    logger.warning("Failed to record success thought")

        assessment.facts_extracted = 0
        return assessment

    def _is_transient_error(self, error: str) -> bool:
        """Check if error is transient.

        Transient patterns: timeout, rate limit, 429, 503, connection refused,
        network error, ECONNRESET, ETIMEDOUT.
        """
        error_lower = error.lower()
        return any(pattern in error_lower for pattern in _TRANSIENT_PATTERNS)

    async def _try_create_recovery_procedure(
        self, session_id: str, pairs: list[dict]
    ) -> None:
        """F012: Create a recovery procedure from error→recovery pairs.

        The extraction goes through the same lesson gate as the sleep-time pathways: the
        evidence must cite a pair by its ID (see _recovery_pair_id), and NO_ENTRY stores nothing.
        """
        from nous.handlers.procedure_learner import _MONITOR_RECOVERY_PROMPT, _one_line

        # Up to 5 distinct observations; a repeat of the same one is shown once, with its first reply.
        shown: dict[str, dict] = {}
        for pair in pairs:
            if len(shown) == 5:
                break
            shown.setdefault(_recovery_pair_id(pair), pair)
        pairs_text = "\n".join(
            f"- [{pair_id}] {pair['error']['tool']}: {_one_line(pair['error']['error'][:50])}"
            f" → {','.join(pair['recovery'])} | {_one_line(pair.get('context', ''))}"
            for pair_id, pair in shown.items()
        )

        result = await self._procedure_learner._call_llm(
            _MONITOR_RECOVERY_PROMPT.format(pairs=pairs_text), purpose="procedure_learner"
        )
        if not result:
            return  # the call failed: keep the pairs for the next recovery turn
        proc_input = self._procedure_learner._gated_procedure_input(
            result, dict.fromkeys(shown, "recovered"), "auto:monitor_recovery"
        )
        if proc_input is None or not await self._procedure_learner._store_unless_covered(proc_input):
            # Nothing stored (declined, rejected or covered by an existing procedure): start
            # over, so the next attempt waits for new pairs instead of asking again about the
            # same ones on every recovery turn.
            self._error_recovery_pairs[session_id] = []
            return
        count = self._session_procedure_counts.get(session_id, 0)
        self._session_procedure_counts[session_id] = count + 1
        logger.info("Created recovery procedure from %d error→recovery pairs", len(pairs))

    async def detect_and_extract_correction(
        self,
        user_message: str,
        ai_response: str,
        session_id: str,
        session: AsyncSession | None = None,
        episode_id: str | None = None,
    ) -> dict | None:
        """F039: Detect if user_message is a correction and extract the principle.

        Return the principle, subject and confidence only for a kept correction.
        """
        if not self._settings.correction_extraction_enabled:
            return None

        lower = user_message.lower()
        if not any(p in lower for p in _CORRECTION_PATTERNS):
            return None

        if not self._llm_client:
            logger.debug("F039: Correction pattern matched but no LLM client available")
            return None

        from nous.handlers import call_background_llm, parse_llm_json

        cap = self._settings.correction_input_max_chars
        prompt = (
            "The user corrected the AI in this exchange:\n\n"
            f"User: {user_message[:cap]}\n"
            f"AI response: {ai_response[:cap]}\n\n"
            "Extract:\n"
            '1. principle: A generalizable rule the AI should follow (1-2 sentences)\n'
            '2. subject: What topic/domain this rule applies to\n'
            '3. confidence: 0.0-1.0 how generalizable this rule is\n\n'
            "Return ONLY valid JSON."
        )

        correction_max_tokens = self._settings.correction_max_tokens
        correction_min_principle_chars = self._settings.correction_min_principle_chars
        try:
            raw = await call_background_llm(
                self._llm_client,
                self._settings.background_model,
                "You are a correction analysis system. Respond only with JSON.",
                prompt,
                max_tokens=correction_max_tokens,
                purpose="correction_extractor",
                session_id=session_id,
            )
            if not raw:
                return None

            extraction = parse_llm_json(raw)

            principle = (extraction.get("principle") or "").strip()
            if not principle or len(principle) < correction_min_principle_chars:
                return None

            # Store as fact
            # F022 follow-up (2026-05-01): tag with source_episode_id so the
            # deterministic linker creates the extracted_from edge.
            ep_uuid = None
            if episode_id:
                try:
                    from uuid import UUID as _UUID
                    ep_uuid = _UUID(episode_id)
                except (ValueError, TypeError):
                    ep_uuid = None
            fact_input = FactInput(
                content=principle,
                category="rule",
                subject=extraction.get("subject"),
                confidence=max(0.0, min(1.0, float(extraction.get("confidence", 0.7)))),
                source="inline_correction",
                tags=["correction", "auto:f039"],
                source_episode_id=ep_uuid,
                mentioned_at=datetime.now(UTC),
            )
            learned = await self._heart.learn(fact_input, session=session)
            if isinstance(learned, FactRejected):
                logger.info("F039: Inline correction was not kept (fact rejected)")
                return None

            return extraction

        except Exception:
            logger.warning("F039: Inline correction extraction failed")
            return None
