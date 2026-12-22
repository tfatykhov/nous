"""F111 obligation ledger: ``brain.commitments`` and ``nous_system.promise_gate_log`` (migration 107).

A commitment is a forward-looking obligation with a deadline: written by the ``commit`` tool (``detected_by='tool'``)
or by the turn-close promise gate (``detected_by='gate'``, ``nous/cognitive/promise_gate.py``) when a reply
promises work that no artifact backs. ``short_id`` is what the owner reads and types: ``C-0042``, ``/drop C-0042``.

Every write is agent-scoped. ``create_idempotent`` is safe to retry: one row per ``(agent_id, dedupe_key)``, where
the key is md5 of the turn key and the normalised ``what``. Nothing here sends, schedules or spawns anything.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text

from nous.api.idempotency import SUMMARY_SESSION_PREFIX
from nous.brain import intentions
from nous.cognitive.ledger_store import redact_output

logger = logging.getLogger(__name__)

MAX_DUE_DAYS = 90  # a due_at further out than this is refused (a junk commit, not an obligation)
MIN_WHAT_CHARS = 8  # "do it" is not an obligation anyone can check
PROMISE_TEXT_MAX = 500
WHAT_MAX = 300
# Statuses the overdue watcher (PR B) reads, and from which the owner's /drop and /done move a row.
LIVE_STATUSES: frozenset[str] = frozenset({"open", "backed", "proposed"})
# What /drop, /done and the store's callers may move a live row to.
CLOSING_STATUSES: frozenset[str] = frozenset({"done", "broken", "cancelled", "deferred", "superseded"})
# The ledger's source_kind for each turn kind (ExecutionContext.kind); any other turn is a chat turn.
SOURCE_KIND_BY_CONTEXT: dict[str, str] = {
    "subtask": "subtask",
    "dag_node": "dag_node",
    "scheduled": "scheduled",
    "heartbeat_triage": "heartbeat",
    "heartbeat_check": "heartbeat",
    "heartbeat_callback": "heartbeat",
    "continuation": "continuation",
}

_SHORT_ID_RE = re.compile(r"^(?:c-?)?0*(\d{1,12})$", re.IGNORECASE)

_COLUMNS = (
    "id, short_id, status, kind, what, promise_text, due_at, grace_seconds, consent, source_kind, detected_by, "
    "session_id, turn_id, artifact_kind, artifact_id, close_reason, created_at, evidence"
)


# substring returns NULL for a malformed session, so a bad id cannot abort the UUID cast.
_REPORT_DAG = f"CAST(substring(c.session_id FROM '^{SUMMARY_SESSION_PREFIX}([0-9a-fA-F]{{32}})-g[0-9]+$') AS uuid)"
_REPORT_PERIOD = """
    SELECT updated_at FROM nous_system.autonomy_settings
    WHERE agent_id = :agent_id AND key = 'promise_reports_mode' AND value = '"on"'
"""
# The owner can switch off (and even back on) while a judgement is in flight.
_CURRENT_PERIOD = f"""
    (evidence ->> 'turn_kind' IS DISTINCT FROM 'dag_summary' OR status = 'backed'
     OR created_at >= ({_REPORT_PERIOD}))
"""
_REPORT_COLUMNS = """
    flow.id AS report_dag, flow.name AS report_name, flow.completed_at AS report_finished,
    regexp_replace(flow.name, '-[0-9]{4}-[0-9]{2}-[0-9]{2}$', '') AS series
"""
_REPORTS = f"""
    period AS ({_REPORT_PERIOD} AND :reports_on), reports AS (
        SELECT c.id AS report_row, {_REPORT_COLUMNS}
        FROM period p JOIN brain.commitments c ON c.created_at >= p.updated_at
        JOIN nous_system.execution_dags flow ON flow.agent_id = c.agent_id AND flow.id = {_REPORT_DAG}
        JOIN brain.intentions i ON i.agent_id = c.agent_id AND i.source_kind = 'dag'
            AND i.source_id = CAST(flow.id AS text)
        JOIN brain.intentions r ON r.agent_id = c.agent_id AND r.id = i.root_id AND r.root_id = r.id
        WHERE c.agent_id = :agent_id AND c.evidence ->> 'turn_kind' = 'dag_summary'
          AND r.origin_kind <> '{intentions.ORIGIN_PROMISE_WAKE}'
    )
"""
_WORK_OVER = """
    (r.root_cancelled_at IS NOT NULL OR r.root_expired_at IS NOT NULL OR NOT EXISTS (
        SELECT 1 FROM brain.intentions i WHERE i.agent_id = r.agent_id AND i.root_id = r.id
        AND i.state IN ('pending', 'result_ready', 'deciding', 'awaiting_owner')))
"""

# Shared verbatim by the watcher's bounded selection and the dashboard's unbounded count.
_WATCHABLE = (
    "status IN ('open', 'proposed') AND artifact_id IS NULL "
    "AND kind NOT IN ('goal', 'awaiting_user') AND notify_count = 0 "
    "AND (evidence -> 'watch' -> 'suppressed_by') IS NULL "
    "AND due_at < :now AND due_at + make_interval(secs => grace_seconds) < :now "
    "AND (evidence -> 'stage2' ->> 'verdict') IS DISTINCT FROM 'not_promise' "
    "AND (evidence ->> 'turn_kind' = 'interactive' OR report_row IS NOT NULL) "
)

_INSERT = text(
    "INSERT INTO brain.commitments (agent_id, source_kind, session_id, turn_id, detected_by, detector_version, "
    "promise_text, what, kind, consent, due_at, grace_seconds, status, artifact_kind, artifact_id, artifact_linked_at, "
    "dedupe_key, evidence) VALUES (:agent_id, :source_kind, :session_id, :turn_id, :detected_by, :detector_version, "
    ":promise_text, :what, :kind, :consent, :due_at, :grace_seconds, :status, :artifact_kind, :artifact_id, "
    "CASE WHEN :linked THEN now() END, :dedupe_key, CAST(:evidence AS JSONB)) "
    f"ON CONFLICT (agent_id, dedupe_key) DO NOTHING RETURNING {_COLUMNS}"
)
_BY_KEY = text(f"SELECT {_COLUMNS} FROM brain.commitments WHERE agent_id = :agent_id AND dedupe_key = :dedupe_key")
_LOG = text(
    "INSERT INTO nous_system.promise_gate_log (agent_id, session_id, turn_id, path, context_kind, mode, detected, "
    "backed, unbacked, outcome, latency_ms) VALUES (:agent_id, :session_id, :turn_id, :path, :context_kind, :mode, "
    ":detected, :backed, :unbacked, :outcome, :latency_ms)"
)


def _log_params(
    *,
    path: str,
    mode: str,
    detected: int,
    backed: int,
    unbacked: int,
    outcome: str,
    session_id: str | None = None,
    turn_id: str | None = None,
    context_kind: str | None = None,
    latency_ms: int | None = None,
) -> dict[str, Any]:
    return {
        "path": path,
        "mode": mode,
        "detected": detected,
        "backed": backed,
        "unbacked": unbacked,
        "outcome": outcome,
        "session_id": session_id,
        "turn_id": turn_id,
        "context_kind": context_kind,
        "latency_ms": latency_ms,
    }


class CommitmentRefused(ValueError):
    """A commitment the store will not write (a past or far deadline, an empty ``what``). The text is for the model."""


@dataclass(frozen=True)
class Report:
    dag_id: UUID
    name: str
    finished: datetime | None
    series: str


@dataclass(frozen=True)
class Commitment:
    id: UUID
    short_id: int
    status: str
    kind: str
    what: str
    promise_text: str
    due_at: datetime
    grace_seconds: int
    consent: str
    source_kind: str
    detected_by: str
    session_id: str | None
    turn_id: str | None
    artifact_kind: str | None
    artifact_id: str | None
    close_reason: str | None
    created_at: datetime
    inserted: bool = True  # False when create_idempotent found the row an earlier write made
    evidence: dict[str, Any] | None = None  # e.g. {"due_parsed": true, "stage2": {...}, "ping": {...}}

    report: Report | None = None

    @property
    def label(self) -> str:
        """The owner-facing id, ``C-0042``."""
        return format_short_id(self.short_id)

    @property
    def stage2(self) -> dict[str, Any]:
        """The stage-2 classifier's stored verdict document (``evidence.stage2``), or ``{}``."""
        doc = (self.evidence or {}).get("stage2")
        return doc if isinstance(doc, dict) else {}


def format_short_id(short_id: int) -> str:
    """``C-0042``: the form the owner reads in a footer and types after /drop."""
    return f"C-{short_id:04d}"


def parse_short_id(arg: str) -> int | None:
    """``C-0042``, ``c-42``, ``C42`` or ``42`` -> 42; anything else -> None."""
    m = _SHORT_ID_RE.match(arg.strip())
    if not m:
        return None
    value = int(m.group(1))
    return value if value > 0 else None


def normalise_what(what: str) -> str:
    """One line, single spaces, clipped: the form stored and hashed."""
    return " ".join(what.split())[:WHAT_MAX]


def clean_text(text: str) -> str:
    """Text fit to store and later show: control and other category-C characters (NUL, a bidi override, the ESC of
    an escape sequence) removed, whitespace kept as a space, then the WHOLE text redacted (``redact_output``), before
    any cut: a secret straddling a cut would leave a fragment that no pattern matches."""
    kept = "".join(
        " " if c.isspace() else c for c in text if c.isspace() or not unicodedata.category(c).startswith("C")
    )
    return redact_output(kept)


def dedupe_key(turn_key: str | None, what: str) -> str:
    """md5(turn key || normalised what): the same promise written twice in one turn is one row."""
    return hashlib.md5(f"{turn_key or ''}{normalise_what(what).lower()}".encode()).hexdigest()


def validate_due_at(due_at: datetime, now: datetime | None = None) -> datetime:
    """The deadline as an aware UTC datetime, or ``CommitmentRefused``: it must be in the future and at most
    ``MAX_DUE_DAYS`` away. A naive datetime is read as UTC."""
    now = now or datetime.now(UTC)
    if due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=UTC)
    due_at = due_at.astimezone(UTC)
    if due_at <= now:
        raise CommitmentRefused(f"due_at {due_at.isoformat()} is not in the future")
    if due_at > now + timedelta(days=MAX_DUE_DAYS):
        raise CommitmentRefused(f"due_at {due_at.isoformat()} is more than {MAX_DUE_DAYS} days away")
    return due_at


def _row(row: Any, inserted: bool = True) -> Commitment:
    m = row._mapping
    return Commitment(
        id=m["id"],
        short_id=int(m["short_id"]),
        status=m["status"],
        kind=m["kind"],
        what=m["what"],
        promise_text=m["promise_text"],
        due_at=m["due_at"],
        grace_seconds=int(m["grace_seconds"]),
        consent=m["consent"],
        source_kind=m["source_kind"],
        detected_by=m["detected_by"],
        session_id=m["session_id"],
        turn_id=m["turn_id"],
        artifact_kind=m["artifact_kind"],
        artifact_id=m["artifact_id"],
        close_reason=m["close_reason"],
        created_at=m["created_at"],
        inserted=inserted,
        evidence=m["evidence"],
        report=Report(m["report_dag"], m["report_name"], m["report_finished"], m["series"])
        if m.get("report_dag")
        else None,
    )


class CommitmentStore:
    """Reads and writes ``brain.commitments`` and ``nous_system.promise_gate_log`` for one agent."""

    def __init__(self, database: Any, agent_id: str) -> None:
        self._db = database
        self._agent_id = agent_id

    def _params(
        self,
        *,
        source_kind: str,
        detected_by: str,
        promise_text: str,
        what: str,
        due_at: datetime,
        session_id: str | None = None,
        turn_id: str | None = None,
        kind: str = "action",
        consent: str = "none",
        grace_seconds: int = 900,
        detector_version: str | None = None,
        status: str = "open",
        artifact_kind: str | None = None,
        artifact_id: str | None = None,
        evidence: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """The insert's bind values, validated: raises ``CommitmentRefused`` before any SQL runs. ``what`` and
        ``promise_text`` are cleaned (``clean_text``) before they are cut, and the dedupe key is the cleaned ``what``'s:
        one place for the gate and the ``commit`` tool."""
        what = normalise_what(clean_text(what))
        if len(what) < MIN_WHAT_CHARS:
            raise CommitmentRefused(f"what must say what will be done (at least {MIN_WHAT_CHARS} characters)")
        return {
            "agent_id": self._agent_id,
            "source_kind": source_kind,
            "session_id": session_id,
            "turn_id": turn_id,
            "detected_by": detected_by,
            "detector_version": detector_version,
            "promise_text": " ".join(clean_text(promise_text).split())[:PROMISE_TEXT_MAX] or what,
            "what": what,
            "kind": kind,
            "consent": consent,
            "due_at": validate_due_at(due_at, now),
            "grace_seconds": grace_seconds,
            "status": status,
            "artifact_kind": artifact_kind,
            "artifact_id": artifact_id,
            "linked": artifact_id is not None,
            "dedupe_key": dedupe_key(turn_id, what),
            # e.g. {"due_parsed": false}: the deadline is the default, not one the promise named
            "evidence": json.dumps(evidence) if evidence is not None else None,
        }

    async def _insert(self, session: Any, params: dict[str, Any]) -> Commitment:
        result = await session.execute(_INSERT, params)
        row = result.first()
        if row is not None:
            return _row(row, inserted=True)
        result = await session.execute(_BY_KEY, {"agent_id": self._agent_id, "dedupe_key": params["dedupe_key"]})
        return _row(result.one(), inserted=False)

    async def create_idempotent(self, **kwargs: Any) -> Commitment:
        """Insert the row, or return the one an earlier write of the same promise in the same turn made
        (``inserted`` False). Raises ``CommitmentRefused`` on a bad deadline or a ``what`` too short to check.
        Keyword arguments as ``_params``."""
        params = self._params(**kwargs)
        async with self._db.session() as session:
            row = await self._insert(session, params)
            await session.commit()
        return row

    async def record_gate_turn(self, rows: list[dict[str, Any]], log: dict[str, Any]) -> list[Commitment | None]:
        """The promise gate's writes for one turn, in ONE transaction: a row per promise (``_params`` keywords) and
        the ``promise_gate_log`` row (``log_gate_turn`` keywords). A failure or a cancellation part-way writes
        nothing, so no row exists that the owner was not shown. A row the store refuses is ``None`` and the rest
        are written."""
        prepared: list[dict[str, Any] | None] = []
        for spec in rows:
            try:
                prepared.append(self._params(**spec))
            except CommitmentRefused as refused:
                logger.info("promise gate: a promise was not recorded (%s)", refused)
                prepared.append(None)
        async with self._db.session() as session:
            written = [await self._insert(session, p) if p is not None else None for p in prepared]
            await session.execute(_LOG, {"agent_id": self._agent_id, **_log_params(**log)})
            await session.commit()
        return written

    async def get(self, short_id: int) -> Commitment | None:
        """The row with this short id, or None."""
        async with self._db.session() as session:
            result = await session.execute(
                text(f"SELECT {_COLUMNS} FROM brain.commitments WHERE agent_id = :agent_id AND short_id = :short_id"),
                {"agent_id": self._agent_id, "short_id": short_id},
            )
            row = result.first()
        return _row(row) if row is not None else None

    async def live_short_ids(self, short_ids: set[int]) -> set[int]:
        """Those of ``short_ids`` that name a live row of this agent."""
        if not short_ids:
            return set()
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "SELECT short_id FROM brain.commitments WHERE agent_id = :agent_id AND short_id = ANY(:ids) "
                    "AND status IN ('open', 'backed', 'proposed')"
                ),
                {"agent_id": self._agent_id, "ids": sorted(short_ids)},
            )
            return {int(r[0]) for r in result.all()}

    async def link_artifact(self, short_id: int, artifact_kind: str, artifact_id: str) -> Commitment | None:
        """Link an artifact to a live row and mark it ``backed``. None when no live row has that id."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET status = 'backed', artifact_kind = :kind, artifact_id = :artifact, "
                    "artifact_linked_at = now(), updated_at = now() "
                    "WHERE agent_id = :agent_id AND short_id = :short_id AND status IN ('open', 'backed', 'proposed') "
                    f"RETURNING {_COLUMNS}"
                ),
                {"agent_id": self._agent_id, "short_id": short_id, "kind": artifact_kind, "artifact": artifact_id},
            )
            row = result.first()
            await session.commit()
        return _row(row) if row is not None else None

    async def list_watchable(
        self,
        now: datetime | None = None,
        since: datetime | None = None,
        limit: int = 100,
        *,
        reports_on: bool = True,
    ) -> list[Commitment]:
        """What the overdue watcher may ping: open or proposed rows with no artifact, never pinged or claimed
        (``notify_count = 0``), not suppressed by a later backing call (``evidence.watch.suppressed_by``), past
        ``due_at + grace``, and created at or after ``since`` (the watcher's cutoff; None reads every row). Never a
        ``goal`` or ``awaiting_user`` row, and never a backed, closed, deferred or superseded one. Ordered by
        ``due_at``, then ``id``. ``due_at < :now`` lets migration 108's index apply. Never a row stage 2 called
        ``not_promise``, whatever the classifier flag says now (they stay open and are never pinged, so they must not
        fill the limit). Filter before ordering so background rows cannot crowd out owner promises."""
        params = {
            "agent_id": self._agent_id,
            "now": now or datetime.now(UTC),
            "limit": limit,
            "since": since,
            "reports_on": reports_on,
        }
        async with self._db.session() as session:
            result = await session.execute(
                text(f"""
                    WITH {_REPORTS}
                    SELECT {_COLUMNS}, reports.* FROM brain.commitments c LEFT JOIN reports ON report_row = c.id
                    WHERE agent_id = :agent_id AND {_WATCHABLE}
                    AND created_at >= coalesce(:since, '-infinity'::timestamptz)
                    ORDER BY due_at, id LIMIT :limit
                """),
                params,
            )
            return [_row(r) for r in result]

    async def status_snapshot(self, now: datetime, since: datetime | None, *, reports_on: bool) -> dict[str, Any]:
        """Count both sources against the same snapshot and cutoff as selection, without its limit."""
        async with self._db.session() as session:
            result = await session.execute(
                text(f"""
                    WITH {_REPORTS}, scoped AS (
                        SELECT c.*, ({_WATCHABLE}) AS watchable,
                            CASE WHEN report_row IS NOT NULL THEN 'report'
                                 WHEN evidence ->> 'turn_kind' = 'interactive' THEN 'chat'
                                 ELSE 'background' END AS bucket
                        FROM brain.commitments c LEFT JOIN reports ON report_row = c.id
                        WHERE agent_id = :agent_id AND created_at >= :since
                    ), closed AS (
                        SELECT bucket, coalesce(close_reason, 'unspecified') AS reason, count(*) AS n
                        FROM scoped WHERE closed_at >= :month GROUP BY 1, 2
                    )
                    SELECT b.source, (SELECT updated_at FROM period) AS start,
                        count(*) FILTER (WHERE c.status = 'open' AND kind = 'awaiting_user') AS waiting_on_you,
                        count(*) FILTER (WHERE c.status IN ('open', 'proposed') AND kind = 'action'
                            AND due_at + make_interval(secs => grace_seconds) > :now) AS not_due,
                        count(*) FILTER (WHERE watchable) AS overdue_unhandled,
                        count(*) FILTER (WHERE c.status = 'open'
                            AND evidence -> 'watch' ->> 'suppressed_by' IS NOT NULL) AS covered,
                        count(*) FILTER (WHERE d.status IN ('running', 'pending')) AS woken_running,
                        count(*) FILTER (WHERE d.status = 'completed') AS woken_done,
                        count(*) FILTER (WHERE d.status IN ('failed', 'cancelled', 'partial')) AS woken_failed,
                        count(*) FILTER (WHERE notify_count > 0) AS reminded,
                        (SELECT coalesce(jsonb_object_agg(reason, n), '{{}}'::jsonb)
                         FROM closed WHERE bucket = b.source) AS closed_30d,
                        count(*) FILTER (WHERE c.status IN ('open', 'proposed', 'backed')) AS live
                    FROM (VALUES ('chat'), ('report'), ('background')) AS b(source)
                    LEFT JOIN scoped c ON c.bucket = b.source
                    LEFT JOIN nous_system.execution_dags d ON c.status = 'backed' AND c.artifact_kind = 'dag'
                        AND d.agent_id = c.agent_id AND CAST(d.id AS text) = c.artifact_id
                    GROUP BY b.source
                """),
                {
                    "agent_id": self._agent_id,
                    "since": since,
                    "now": now,
                    "month": now - timedelta(days=30),
                    "reports_on": reports_on,
                },
            )
            groups = {row["source"]: dict(row) for row in result.mappings()}
        start = groups["report"]["start"]
        background = groups.pop("background")
        for group in groups.values():
            for key in ("source", "live", "start"):
                del group[key]
        groups["chat"]["background"] = background["live"]
        groups["chat"]["work_ended"] = background["closed_30d"].get("work_ended", 0)
        return {
            "counts": groups["chat"],
            "reports": {"on": reports_on, "since": start.isoformat() if start else None, "counts": groups["report"]},
        }

    async def earlier_reports(self, row: Commitment) -> list[Commitment]:
        """Only the five most recent promises from the same series and current opt-in period."""
        assert row.report is not None
        async with self._db.session() as session:
            result = await session.execute(
                text(f"""
                    WITH {_REPORTS}
                    SELECT {_COLUMNS} FROM brain.commitments c JOIN reports ON report_row = c.id
                    WHERE c.agent_id = :agent_id AND series = :series
                      AND (created_at, short_id) < (:created, :short_id) AND created_at >= :oldest
                      AND kind = 'action' AND evidence -> 'stage2' ->> 'verdict' IS DISTINCT FROM 'not_promise'
                      AND (status IN ('open','proposed','backed') OR (
                        status = 'done' AND close_reason = 'agent_done' AND closed_at >= :created
                        AND artifact_kind = 'dag' AND evidence -> 'wake' IS NOT NULL
                        AND EXISTS (SELECT 1 FROM nous_system.execution_dags w
                            WHERE w.agent_id = c.agent_id AND CAST(w.id AS text) = c.artifact_id
                              AND w.completed_at > :created)))
                    ORDER BY created_at DESC, short_id DESC LIMIT 5
                """),
                {
                    "agent_id": self._agent_id,
                    "reports_on": True,
                    "series": row.report.series,
                    "created": row.created_at,
                    "short_id": row.short_id,
                    "oldest": row.created_at - timedelta(days=14),
                },
            )
            return [_row(r) for r in result]

    async def record_repeat_checks(self, row_id: UUID, checked: list[str]) -> None:
        """Remember only definitive differences, so inconclusive pairs can be retried."""
        await self._merge_evidence(row_id, "repeat_checked", checked)

    async def tidy(self, now: datetime) -> int:
        """Close up to 100 old gate records whose exact root or unique subtask has ended."""
        async with self._db.session() as session:
            result = await session.execute(
                text(f"""
                    WITH ended AS (
                        SELECT c.id FROM brain.commitments c
                        WHERE c.agent_id = :agent_id AND c.status = 'open' AND c.artifact_id IS NULL
                          AND c.artifact_kind IS NULL AND c.detected_by = 'gate' AND c.created_at <= :cutoff
                          AND ((c.evidence ->> 'turn_kind' = 'continuation' AND EXISTS (
                            SELECT 1 FROM brain.intentions r WHERE r.agent_id = c.agent_id AND r.root_id = r.id
                            AND c.session_id = 'intent-' || CAST(r.id AS text) AND {_WORK_OVER}
                          )) OR (c.evidence ->> 'turn_kind' = 'subtask' AND (
                            SELECT count(*) = 1 AND bool_and(t.status = ANY(:terminal)) FROM heart.subtasks t
                            WHERE t.agent_id = c.agent_id AND c.session_id = 'subtask-' || left(CAST(t.id AS text), 8)
                          )))
                        ORDER BY c.created_at, c.id LIMIT 100 FOR UPDATE SKIP LOCKED
                    )
                    UPDATE brain.commitments SET status = 'superseded', close_reason = 'work_ended',
                        closed_at = :now, updated_at = now() WHERE agent_id = :agent_id AND id IN (SELECT id FROM ended)
                """),
                {
                    "agent_id": self._agent_id,
                    "cutoff": now - timedelta(hours=1),
                    "now": now,
                    "terminal": list(intentions.TERMINAL_SUBTASK_STATUSES),
                },
            )
            await session.commit()
            return result.rowcount

    async def _merge_evidence(self, row_id: UUID, key: str, doc: dict[str, Any] | list[str]) -> bool:
        """``evidence[key] = doc`` on one row of this agent (a jsonb merge, as ``mark`` does). True when a row
        changed."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET updated_at = now(), "
                    "evidence = coalesce(evidence, '{}'::jsonb) || jsonb_build_object(CAST(:key AS TEXT), "
                    "CAST(:doc AS JSONB)) WHERE agent_id = :agent_id AND id = :id"
                ),
                {"agent_id": self._agent_id, "id": row_id, "key": key, "doc": json.dumps(doc)},
            )
            await session.commit()
        return bool(result.rowcount)

    async def set_stage2(self, row_id: UUID, verdict_doc: dict[str, Any]) -> bool:
        """Store the stage-2 classifier's verdict in ``evidence.stage2`` (replacing an earlier one)."""
        return await self._merge_evidence(row_id, "stage2", verdict_doc)

    async def record_watch(self, row_id: UUID, watch: dict[str, Any]) -> None:
        """Remember rejected calls and the first verified match without replacing other evidence."""
        await self._merge_evidence(row_id, "watch", watch)

    async def wakes_since(self, since: datetime) -> int:
        """How many rows of this agent were claimed for a wake-up at or after ``since`` (the daily cap's count)."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "SELECT count(*) FROM brain.commitments WHERE agent_id = :agent_id "
                    "AND CAST(evidence -> 'wake' ->> 'at' AS TIMESTAMPTZ) >= :since"
                ),
                {"agent_id": self._agent_id, "since": since},
            )
            return int(result.scalar_one())

    async def of_lineage(self, short_id: int, root_intention: str) -> bool:
        """Whether row ``short_id`` belongs to the lineage rooted at ``root_intention``: written in it (the commit
        tool's ``evidence.root_intention``) or linked to a DAG of it (a promise wake-up's row)."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "SELECT 1 FROM brain.commitments c WHERE c.agent_id = :agent_id AND c.short_id = :short_id "
                    "AND (c.evidence ->> 'root_intention' = :root OR (c.artifact_kind = 'dag' AND EXISTS ("
                    "SELECT 1 FROM brain.intentions i WHERE i.agent_id = c.agent_id AND i.source_kind = 'dag' "
                    "AND i.source_id = c.artifact_id AND CAST(i.root_id AS TEXT) = :root)))"
                ),
                {"agent_id": self._agent_id, "short_id": short_id, "root": root_intention},
            )
            return result.first() is not None

    async def claim_wake(self, row_id: UUID, now: datetime) -> bool:
        """``evidence.wake = {state: claimed, at}`` on an open row with no artifact that was never woken or pinged.
        True when this call claimed it: a row is woken at most once."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET updated_at = now(), evidence = coalesce(evidence, '{}'::jsonb) || "
                    "jsonb_build_object('wake', jsonb_build_object('state', 'claimed', 'at', CAST(:now AS TEXT))) "
                    "WHERE agent_id = :agent_id AND id = :id AND status = 'open' AND artifact_id IS NULL "
                    f"AND notify_count = 0 AND (evidence -> 'wake') IS NULL AND {_CURRENT_PERIOD}"
                ),
                {"agent_id": self._agent_id, "id": row_id, "now": now.isoformat()},
            )
            await session.commit()
        return bool(result.rowcount)

    async def set_wake(self, row_id: UUID, doc: dict[str, Any]) -> bool:
        """Replace ``evidence.wake`` (the wake-up's outcome: its DAG, or why there is none)."""
        return await self._merge_evidence(row_id, "wake", doc)

    async def list_wake_ended(self, limit: int = 100) -> list[Commitment]:
        """Rows a wake-up DAG backs whose work is over and that are still not closed, never pinged: the DAG's
        lineage has no intention still running or waiting (pending, result_ready, deciding, awaiting_owner), or its
        root was cancelled or expired. The continuation that follows the DAG counts as its work."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    f"SELECT c.*, {_REPORT_COLUMNS} "
                    "FROM brain.commitments c JOIN brain.intentions d ON d.agent_id = c.agent_id "
                    "AND d.source_kind = 'dag' AND d.source_id = c.artifact_id "
                    "JOIN brain.intentions r ON r.agent_id = c.agent_id AND r.id = d.root_id "
                    "LEFT JOIN nous_system.execution_dags flow ON flow.agent_id = c.agent_id "
                    f"AND c.evidence ->> 'turn_kind' = 'dag_summary' AND flow.id = {_REPORT_DAG} "
                    "WHERE c.agent_id = :agent_id AND c.status = 'backed' AND c.artifact_kind = 'dag' "
                    "AND c.notify_count = 0 AND (c.evidence -> 'wake') IS NOT NULL "
                    f"AND {_WORK_OVER} ORDER BY c.due_at, c.id LIMIT :limit"
                ),
                {"agent_id": self._agent_id, "limit": limit},
            )
            rows = result.all()
        return [_row(r) for r in rows]

    async def find_suppressors(self, rows: list[Commitment]) -> dict[UUID, list[tuple[str, str, str]]]:
        """The first five unchecked later calls per promise. A candidate alone never suppresses a reminder."""
        found: dict[UUID, list[tuple[str, str, str]]] = {}
        ids = [row.id for row in rows if row.session_id]
        if not ids:
            return found
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "SELECT c.id, t.id, t.tool_name, t.input_text FROM brain.commitments c "
                    "CROSS JOIN LATERAL ("
                    "SELECT id, tool_name, input_text, started_at FROM nous_system.tool_call_log "
                    "WHERE agent_id = c.agent_id AND session_id = c.session_id AND tool_name IN "
                    "('schedule_task', 'spawn_task', 'dag_create', 'heartbeat_check_create') "
                    "AND outcome = 'ran' AND NOT is_error AND started_at > c.created_at "
                    "AND (turn_id IS NULL OR CAST(turn_id AS TEXT) <> coalesce(c.turn_id, '')) "
                    "AND NOT coalesce(jsonb_exists(c.evidence -> 'watch' -> 'checked', CAST(id AS TEXT)), false) "
                    "ORDER BY started_at, id LIMIT 5) t "
                    "WHERE c.agent_id = :agent AND c.id = ANY(:ids) ORDER BY c.id, t.started_at, t.id"
                ),
                {"agent": self._agent_id, "ids": ids},
            )
            for row_id, call_id, name, inputs in result:
                found.setdefault(row_id, []).append((str(call_id), name, inputs))
        return found

    async def claim_for_ping(self, row_ids: list[UUID], run_id: str, now: datetime) -> list[Commitment]:
        """Claim rows for one ping: ``notify_count = 1`` and ``evidence.ping = {state: claimed, run_id, claimed_at,
        unknown_sends}``, only where ``notify_count = 0`` and the row is still open, proposed or backed (a wake-up's
        row whose work ended unclosed: ``list_wake_ended``). Returns the rows this
        call claimed: a concurrent run, or a second process, claims none of them again. ``unknown_sends`` is carried
        over from the row as it is at the claim (a set, never an increment)."""
        if not row_ids:
            return []
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET notify_count = 1, notified_at = :now, updated_at = now(), "
                    "evidence = coalesce(evidence, '{}'::jsonb) || jsonb_build_object('ping', jsonb_build_object("
                    "'state', 'claimed', 'run_id', CAST(:run_id AS TEXT), 'claimed_at', CAST(:now AS TIMESTAMPTZ), "
                    "'unknown_sends', coalesce(CAST(evidence -> 'ping' ->> 'unknown_sends' AS INT), 0))) "
                    "WHERE agent_id = :agent_id AND id = ANY(:ids) AND notify_count = 0 "
                    f"AND status IN ('open', 'proposed', 'backed') AND {_CURRENT_PERIOD} RETURNING {_COLUMNS}"
                ),
                {"agent_id": self._agent_id, "ids": list(row_ids), "run_id": run_id, "now": now},
            )
            rows = result.all()
            await session.commit()
        by_id = {r._mapping["id"]: _row(r) for r in rows}
        return [by_id[i] for i in row_ids if i in by_id]

    async def finalize_ping(self, row_ids: list[UUID], run_id: str, now: datetime) -> int:
        """The send went out: ``ping.state = 'sent'`` and ``ping.sent_at`` on this run's claimed rows. The rows keep
        ``notify_count = 1``. Returns the rows changed."""
        if not row_ids:
            return 0
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET updated_at = now(), evidence = evidence || jsonb_build_object("
                    "'ping', (evidence -> 'ping') || jsonb_build_object('state', 'sent', 'sent_at', "
                    "CAST(:now AS TIMESTAMPTZ))) "
                    "WHERE agent_id = :agent_id AND id = ANY(:ids) AND evidence -> 'ping' ->> 'run_id' = :run_id"
                ),
                {"agent_id": self._agent_id, "ids": list(row_ids), "run_id": run_id, "now": now},
            )
            await session.commit()
        return int(result.rowcount)

    async def release_ping(self, unknown_sends: dict[UUID, int], run_id: str, last_result: str) -> int:
        """The send did not go out for certain (``not_sent``) or its outcome is unknown (``unknown``): this run's
        claimed rows go back to ``notify_count = 0`` with ``ping = {state: released, unknown_sends, run_id,
        last_result}``, each with the ``unknown_sends`` value given for it (computed by the caller: a set, never an
        increment). Returns the rows changed."""
        return await self._end_claim(unknown_sends, run_id, last_result, state="released")

    async def fail_ping(self, unknown_sends: dict[UUID, int], run_id: str) -> int:
        """The row's unknown sends reached the cap: ``ping.state = 'failed'``; it keeps ``notify_count = 1`` and is
        never selected again. Returns the rows changed."""
        return await self._end_claim(unknown_sends, run_id, "unknown", state="failed")

    async def _end_claim(self, unknown_sends: dict[UUID, int], run_id: str, last_result: str, *, state: str) -> int:
        if not unknown_sends:
            return 0
        release = state == "released"
        reset = "notify_count = 0, notified_at = NULL, " if release else ""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    f"UPDATE brain.commitments AS c SET {reset}updated_at = now(), "
                    "evidence = c.evidence || jsonb_build_object('ping', jsonb_build_object('state', "
                    "CAST(:state AS TEXT), 'unknown_sends', p.u, 'run_id', CAST(:run_id AS TEXT), 'last_result', "
                    "CAST(:last_result AS TEXT))) "
                    "FROM unnest(CAST(:ids AS UUID[]), CAST(:us AS INT[])) AS p(id, u) "
                    "WHERE c.agent_id = :agent_id AND c.id = p.id AND c.notify_count = 1 "
                    "AND c.evidence -> 'ping' ->> 'run_id' = :run_id"
                ),
                {
                    "agent_id": self._agent_id,
                    "ids": list(unknown_sends),
                    "us": list(unknown_sends.values()),
                    "run_id": run_id,
                    "state": state,
                    "last_result": last_result,
                },
            )
            await session.commit()
        return int(result.rowcount)

    async def expire_stale_claims(self, older_than: datetime) -> list[int]:
        """A claim a crash left behind (claimed before ``older_than`` and never sent, released or failed):
        ``ping.state = 'orphaned'``. The row keeps ``notify_count = 1`` and is never re-sent automatically. Returns
        the short ids changed."""
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET updated_at = now(), evidence = evidence || jsonb_build_object("
                    "'ping', (evidence -> 'ping') || jsonb_build_object('state', 'orphaned')) "
                    "WHERE agent_id = :agent_id AND notify_count = 1 AND evidence -> 'ping' ->> 'state' = 'claimed' "
                    "AND CAST(evidence -> 'ping' ->> 'claimed_at' AS TIMESTAMPTZ) < :older_than "
                    "RETURNING short_id"
                ),
                {"agent_id": self._agent_id, "older_than": older_than},
            )
            short_ids = sorted(int(r[0]) for r in result.all())
            await session.commit()
        return short_ids

    async def mark(
        self,
        short_id: int,
        status: str,
        *,
        close_reason: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> tuple[Commitment | None, bool]:
        """Move a live row to a closing status: ``(row, changed)``. ``(row, False)`` when the row exists but is no
        longer live (a repeat /drop changes nothing), ``(None, False)`` when no row has that id. ``evidence`` (e.g.
        who closed it) is merged into the row's ``evidence``."""
        if status not in CLOSING_STATUSES:
            raise ValueError(f"status {status!r} is not a closing status")
        # A slow comparison must not supersede a claimed row or one from a previous period.
        guard = ""
        if close_reason == "repeat":
            guard = (
                "AND status <> 'backed' AND artifact_id IS NULL AND notify_count = 0 "
                f"AND evidence -> 'wake' IS NULL AND {_CURRENT_PERIOD} "
            )
        async with self._db.session() as session:
            result = await session.execute(
                text(
                    "UPDATE brain.commitments SET status = :status, close_reason = :reason, closed_at = now(), "
                    "updated_at = now(), "
                    "evidence = coalesce(evidence, '{}'::jsonb) || coalesce(CAST(:evidence AS JSONB), '{}'::jsonb) "
                    "WHERE agent_id = :agent_id AND short_id = :short_id AND status IN ('open', 'backed', 'proposed') "
                    f"{guard}RETURNING {_COLUMNS}"
                ),
                {
                    "agent_id": self._agent_id,
                    "short_id": short_id,
                    "status": status,
                    "reason": close_reason,
                    "evidence": json.dumps(evidence) if evidence is not None else None,
                },
            )
            row = result.first()
            await session.commit()
        if row is not None:
            return _row(row), True
        return await self.get(short_id), False

    async def log_gate_turn(self, **log: Any) -> None:
        """One ``promise_gate_log`` row on its own (the gate's error row); keywords as ``_log_params``."""
        async with self._db.session() as session:
            await session.execute(_LOG, {"agent_id": self._agent_id, **_log_params(**log)})
            await session.commit()

    async def stats_week(self, now: datetime | None = None) -> dict[str, Any]:
        """The last 7 days: the gate's counts (turns, promises detected, backed and unbacked, footers, errors) and
        the commitments created, by status. For the weekly review; no ratio is computed here."""
        since = (now or datetime.now(UTC)) - timedelta(days=7)
        params = {"agent_id": self._agent_id, "since": since}
        async with self._db.session() as session:
            gate = (
                await session.execute(
                    text(
                        "SELECT count(*) AS turns, coalesce(sum(detected), 0) AS detected, "
                        "coalesce(sum(backed), 0) AS backed, coalesce(sum(unbacked), 0) AS unbacked, "
                        "count(*) FILTER (WHERE outcome = 'footer') AS footers, "
                        "count(*) FILTER (WHERE outcome = 'error') AS errors "
                        "FROM nous_system.promise_gate_log WHERE agent_id = :agent_id AND created_at >= :since"
                    ),
                    params,
                )
            ).one()
            by_status = (
                await session.execute(
                    text(
                        "SELECT status, count(*) AS n FROM brain.commitments "
                        "WHERE agent_id = :agent_id AND created_at >= :since GROUP BY status"
                    ),
                    params,
                )
            ).all()
        g = gate._mapping
        return {
            "since": since,
            "gate": {k: int(g[k]) for k in ("turns", "detected", "backed", "unbacked", "footers", "errors")},
            "commitments": {r._mapping["status"]: int(r._mapping["n"]) for r in by_status},
        }
