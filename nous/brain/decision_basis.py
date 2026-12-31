"""Explicit fact citations are structural evidence, separate from similarity links."""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from nous.brain.schemas import BasisChange, DecisionDetail, DecisionSummary

# The same predicate applies when reading, merging and pruning.
BASIS_EDGE = """e.source_type = 'fact' AND e.target_type = 'decision'
    AND e.relation = 'evidence_for' AND e.extraction_method = 'deterministic'
    AND e.auto_linked IS FALSE"""

# ID, visible content (without decorations), whether it is the complete fact.
ShownFact = tuple[str, str, bool]


def match_basis(quotes: list[str], shown: list[ShownFact]) -> list[UUID]:
    facts = [(key, " ".join(body.split()), whole) for key, body, whole in shown]
    selected = []
    for raw in quotes:
        quote = " ".join(raw.split()) if isinstance(raw, str) else ""
        if not quote:
            continue
        matches = {key for key, body, _ in facts if quote in body}
        if len(quote) < 12 and not any(whole and body == quote for _, body, whole in facts):
            continue
        if len(matches) != 1:
            continue
        try:
            fact_id = UUID(matches.pop())
        except ValueError:
            continue
        if fact_id not in selected:
            selected.append(fact_id)
            if len(selected) == 5:
                break
    return selected


async def link_basis(session: AsyncSession, agent: str, decision: UUID, ids: list[UUID]) -> int:
    # Lock against a concurrent merge. If it already committed, cite its survivor.
    pending = set(ids)
    visited: set[UUID] = set()
    sources: set[UUID] = set()
    while pending:
        visited.update(pending)
        rows = await session.execute(
            text("""
            SELECT id, deactivation_reason, superseded_by FROM heart.facts
            WHERE agent_id = :agent AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id FOR SHARE
        """),
            {"agent": agent, "ids": list(pending)},
        )
        pending.clear()
        for key, reason, successor in rows:
            if reason == "merged" and successor:
                if successor not in visited:
                    pending.add(successor)
            else:
                sources.add(key)
    if sources:
        await session.execute(
            text("""
            INSERT INTO brain.graph_edges
                (agent_id, source_id, target_id, source_type, target_type, relation, extraction_method, auto_linked)
            SELECT :agent, id, :decision, 'fact', 'decision', 'evidence_for', 'deterministic', false
            FROM unnest(CAST(:ids AS uuid[])) AS f(id)
        """),
            {"agent": agent, "decision": decision, "ids": list(sources)},
        )
    return len(sources)


async def move_basis(session: AsyncSession, agent: str, old: UUID, survivor: UUID) -> None:
    # Flush the retirement before moving links in the same transaction. Several
    # cited facts and a similarity edge can all converge on the same pair.
    await session.flush()
    await session.execute(
        text(f"""
        WITH moved AS (
            DELETE FROM brain.graph_edges e WHERE e.agent_id = :agent AND e.source_id = :old AND {BASIS_EDGE}
            RETURNING agent_id, target_id, created_at
        )
        INSERT INTO brain.graph_edges
            (agent_id, source_id, target_id, source_type, target_type, relation, extraction_method,
             auto_linked, created_at)
        SELECT agent_id, :survivor, target_id, 'fact', 'decision', 'evidence_for', 'deterministic', false, created_at
        FROM moved
        ON CONFLICT (source_id, target_id, relation) DO UPDATE
        SET extraction_method = 'deterministic', auto_linked = false
    """),
        {"agent": agent, "old": old, "survivor": survivor},
    )


async def load_basis_changes(
    session: AsyncSession, agent: str, decisions: Sequence[DecisionSummary | DecisionDetail]
) -> None:
    changes = await changes_for(session, agent, [d.id for d in decisions])
    for decision in decisions:
        decision.basis_changes = changes.get(decision.id, [])


async def changes_for(session: AsyncSession, agent: str, ids: list[UUID]) -> dict[UUID, list[BasisChange]]:
    if not ids:
        return {}
    rows = await session.execute(
        # 'superseded': a newer fact took its place. 'user': the owner edited or removed it. A replacement can be
        # replaced again, so follow the chain to its end and never show an outdated fact as the new one.
        text(f"""
        WITH RECURSIVE chain AS (
            SELECT e.target_id, e.source_id, f.content AS old, CAST(NULL AS text) AS new, f.superseded_by AS next,
                   0 AS step
            FROM brain.graph_edges e
            JOIN brain.decisions d ON d.id = e.target_id AND d.agent_id = e.agent_id
            JOIN heart.facts f ON f.id = e.source_id AND f.agent_id = e.agent_id
            WHERE e.agent_id = :agent AND e.target_id = ANY(CAST(:ids AS uuid[])) AND {BASIS_EDGE}
              AND d.superseded_by IS NULL AND COALESCE(d.outcome, 'pending') IN ('pending', 'success', 'partial')
              AND f.active IS FALSE AND f.deactivation_reason IN ('user', 'superseded')
            UNION ALL
            SELECT c.target_id, c.source_id, c.old,
                   CASE WHEN r.deactivation_reason = 'user' AND r.superseded_by IS NULL THEN NULL ELSE r.content END,
                   r.superseded_by, c.step + 1
            FROM chain c JOIN heart.facts r ON r.id = c.next AND r.agent_id = :agent
            WHERE c.step < 20
        )
        SELECT DISTINCT ON (target_id, source_id) target_id, old, new
        FROM chain ORDER BY target_id, source_id, step DESC
    """),
        {"agent": agent, "ids": ids},
    )
    changes: dict[UUID, list[BasisChange]] = {}
    for key, old, new in rows:
        changes.setdefault(key, []).append(BasisChange(old_fact=old, new_fact=new))
    return changes


def basis_warning(decision: DecisionSummary | DecisionDetail) -> str:
    return format_changes(getattr(decision, "basis_changes", ()))


def format_changes(changes: Sequence[BasisChange]) -> str:
    return "".join(f"\n  Basis changed: {change.old_fact} → {change.new_fact or '(removed)'}" for change in changes)
