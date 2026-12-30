"""Canonical shared predicates for graph and episode consumers.

Three groups live here: the graph-edge exclusion sets (below), the episode
liveness predicates, and the episode<->decision correlation window. Each was
added because the same rule had drifted across independent call sites.

--- graph-edge exclusion sets ---

The 2026-06-13 audit (Theme 6) found the relation-exclusion logic had drifted
across the graph consumers — each excluded a different subset, so every new edge
relation leaked through whichever consumer forgot it (supersedes was fixed in
PR #518; contradicts / co_occurred / happened_before still leaked). These
constants centralise the rule so a future relation is a single-site edit.

Two sets, because the correct exclusion depends on consumer PURPOSE:

- **Auto-behavior consumers** — the auto-spreading density gate, spreading
  traversal, orphan detection, cluster discovery — must not be *driven* by edges
  that are not associative connectivity: lineage (``supersedes``), negative
  (``contradicts``), temporal (``happened_before``), or builder-generated
  co-occurrence (``co_occurred`` / ``co_mention``, whose builder flags can flip
  silently and change behaviour). Counting these can flip auto-spreading on or
  strand facts from densification.

- **Retrieval neighbour expansion** (``brain._neighbors``) must not surface
  *lineage* or *negative* edges as connectivity. ``co_occurred`` / ``co_mention``
  ARE legitimate associative connectivity for retrieval, so they are NOT excluded
  there — changing that is a live ranking decision (deferred, eval-gated).

F105 Task 4 gives the spreading TRAVERSAL its own predicate,
``spreading_exclusion_sql``. By default it is the auto-behavior one; behind
``spreading_associative_edges_enabled`` it admits the associative edges and keeps
refusing lineage, negative and temporal ones. Behind
``spreading_associative_edges_only`` it admits the associative edges alone. The
density gate, orphan detection and cluster discovery keep
``autobehavior_exclusion_sql`` whatever those flags say.
"""

from __future__ import annotations

from collections.abc import Iterable

# --- auto-behavior consumers (density gate, spreading, orphan, cluster) ---
AUTOBEHAVIOR_EXCLUDED_RELATIONS: frozenset[str] = frozenset(
    {"supersedes", "contradicts", "happened_before", "co_occurred"}
)
# co_mention edges carry relation='related_to', so they're excluded by
# extraction_method, not relation name.
AUTOBEHAVIOR_EXCLUDED_METHODS: frozenset[str] = frozenset({"co_mention"})

# --- retrieval neighbour expansion (lineage + negative only) ---
RETRIEVAL_EXCLUDED_RELATIONS: frozenset[str] = frozenset({"supersedes", "contradicts"})


def _sql_list(values: Iterable[str]) -> str:
    return ", ".join(f"'{v}'" for v in sorted(values))


def autobehavior_exclusion_sql(col_prefix: str = "") -> str:
    """SQL boolean fragment excluding non-associative edges from auto-behavior
    consumers. ``col_prefix`` e.g. ``"e."`` for an aliased ``graph_edges`` table.
    Values are fixed literals (no user input), so interpolation is safe."""
    p = col_prefix
    rels = _sql_list(AUTOBEHAVIOR_EXCLUDED_RELATIONS)
    methods = _sql_list(AUTOBEHAVIOR_EXCLUDED_METHODS)
    return (
        f"{p}relation NOT IN ({rels}) "
        f"AND ({p}extraction_method IS NULL OR {p}extraction_method NOT IN ({methods}))"
    )


# --- spreading traversal (F105 Task 4) ---
# Never traversed, whatever the associative flag says (lineage,
# negative and temporal edges are not associative connectivity). The rest of
# AUTOBEHAVIOR_EXCLUDED_RELATIONS, plus AUTOBEHAVIOR_EXCLUDED_METHODS, is the
# associative set that associative_edge_sql matches.
SPREADING_ALWAYS_EXCLUDED_RELATIONS: frozenset[str] = frozenset(
    {"supersedes", "contradicts", "happened_before"}
)


def spreading_exclusion_sql(
    col_prefix: str = "", *, allow_associative: bool = False, associative_only: bool = False,
) -> str:
    """SQL boolean fragment for the edges spreading activation may traverse.

    ``allow_associative=False`` returns exactly :func:`autobehavior_exclusion_sql`.
    ``True`` excludes only :data:`SPREADING_ALWAYS_EXCLUDED_RELATIONS`, so
    ``co_occurred`` and ``co_mention`` edges become traversable.
    ``associative_only=True`` (whatever ``allow_associative`` says) admits only
    the associative edges (:func:`associative_edge_sql`), and still none of
    :data:`SPREADING_ALWAYS_EXCLUDED_RELATIONS`: a ``supersedes`` edge carrying
    method ``co_mention`` stays refused."""
    always = f"{col_prefix}relation NOT IN ({_sql_list(SPREADING_ALWAYS_EXCLUDED_RELATIONS)})"
    if associative_only:
        return f"{always} AND {associative_edge_sql(col_prefix)}"
    if not allow_associative:
        return autobehavior_exclusion_sql(col_prefix)
    return always


def live_node_sql(id_col: str, type_col: str) -> str:
    """SQL boolean fragment (graph_skip_inactive_walk_enabled): the typed node is walkable. A ``fact`` or
    ``procedure`` must be an active row of ``:agent_id`` (a retired, missing or foreign one is not); other types
    pass, closed episodes included. Same rule as ``Brain._neighbors``'s active-fact/procedure pushdown."""
    i, t = id_col, type_col
    return (
        f"({t} NOT IN ('fact', 'procedure')"
        f" OR ({t} = 'fact' AND EXISTS (SELECT 1 FROM heart.facts lf"
        f" WHERE lf.id = {i} AND lf.agent_id = :agent_id AND lf.active))"
        f" OR ({t} = 'procedure' AND EXISTS (SELECT 1 FROM heart.procedures lp"
        f" WHERE lp.id = {i} AND lp.agent_id = :agent_id AND lp.active)))"
    )


def live_endpoints_sql(col_prefix: str = "") -> str:
    """:func:`live_node_sql` for both typed ends of a ``graph_edges`` row."""
    p = col_prefix
    return (
        f"{live_node_sql(f'{p}source_id', f'{p}source_type')}"
        f" AND {live_node_sql(f'{p}target_id', f'{p}target_type')}"
    )


def no_conflict_sql(col_prefix: str = "") -> str:
    """SQL boolean fragment (graph_contradiction_veto_enabled): no ``contradicts`` edge of ``:agent_id`` joins the
    edge's two typed ends, in either direction. Read from every row, whatever its extraction method."""
    p = col_prefix
    return (
        "NOT EXISTS (SELECT 1 FROM brain.graph_edges ce"
        " WHERE ce.agent_id = :agent_id AND ce.relation = 'contradicts' AND ("
        f"(ce.source_id = {p}source_id AND ce.source_type = {p}source_type"
        f" AND ce.target_id = {p}target_id AND ce.target_type = {p}target_type)"
        f" OR (ce.source_id = {p}target_id AND ce.source_type = {p}target_type"
        f" AND ce.target_id = {p}source_id AND ce.target_type = {p}source_type)))"
    )


def associative_edge_sql(col_prefix: str = "") -> str:
    """SQL boolean fragment, true for an associative (builder co-occurrence) edge:
    relation ``co_occurred``, or extraction method ``co_mention`` (whose relation
    is ``related_to``)."""
    p = col_prefix
    return f"({p}relation = 'co_occurred' OR {p}extraction_method = 'co_mention')"


def is_associative(relation: str | None, extraction_method: str | None) -> bool:
    """Python mirror of :func:`associative_edge_sql` (F106): relation
    ``co_occurred``, or extraction method ``co_mention``. A None field matches
    nothing, as a NULL column does in the SQL."""
    return relation == "co_occurred" or extraction_method == "co_mention"


# --- episode lifecycle vs deletion (2026-07-12 F053 audit) ---
# `heart.episodes.active` is OVERLOADED: on facts/procedures `active=false`
# means soft-deleted, but on episodes it is the normal CLOSED lifecycle
# state (008.3 — `Episode._end()` sets it on every session close). Graph
# consumers that treat `active=false` as "dead node" erase the episode
# graph layer (prod 2026-07-12: 657 closed episodes held 6 edges). HT-1
# hit the same trap in episode search; these fragments mirror its fixed
# predicate (heart/episodes.py::search). Genuinely-deleted episodes are
# only: trivial discards (deactivated without ever ending) and F060.2
# abandoned marks.


def episode_dead_sql(col_prefix: str = "") -> str:
    """SQL boolean fragment selecting genuinely-deleted episodes only."""
    p = col_prefix
    return (
        f"(({p}active = false AND {p}ended_at IS NULL) "
        f"OR {p}outcome = 'abandoned')"
    )


def episode_live_sql(col_prefix: str = "") -> str:
    """Complement of :func:`episode_dead_sql` for row selection: ongoing
    or genuinely-closed episodes, excluding abandoned."""
    p = col_prefix
    return (
        f"(({p}active = true OR {p}ended_at IS NOT NULL) "
        f"AND {p}outcome IS DISTINCT FROM 'abandoned')"
    )


# --- episode <-> decision correlation (2026-07-28) ---
# Replaces the `heart.episode_decisions` join table (dropped in migration
# 068), which had a full write API but no runtime writer — every reader saw
# an empty table. Episode and decision are correlated instead through the
# session they share: `heart.episodes.session_id` and
# `brain.decisions.session_id`.
#
# Measured on all 87 matchable prod decisions (2026-07-28): 87 pairs,
# 87/87 covered, 0 ambiguous. Two terms are load-bearing and were each
# falsified by a prod measurement:
#
#   - The `agent_id` equality. `session_id` is NOT agent-namespaced
#     (`heartbeat-<hex>` / `subtask-<hex>` are generated identically for
#     every agent), so without it a same-named session on another agent
#     materialises a cross-agent pair.
#   - The 60s grace on the lower bound. `pre_turn` records a deliberation
#     decision at step 4 and creates the episode at step 5, so a decision
#     can predate its own episode by up to 2.2s (median 0.4s). A strict
#     `>= started_at` window loses 35 of the 87.
#
# A plain equality join with no time window is also wrong: it is a
# cross-product over multi-episode sessions (148 pairs, 15 ambiguous).
#
# Open episodes are additionally bounded by the next episode's start in the
# same session, so a session that is reused after a stuck-open episode does
# not vacuum up every later decision. Verified a no-op on prod today (still
# 87 pairs) — it is hardening for the 8 currently-open session-bearing
# episodes. Consecutive episodes overlap by the grace interval, so a
# decision in that seam can match both; readers want episode -> decision
# SET membership, for which that is benign.

EPISODE_DECISION_GRACE_SECONDS = 60


def episode_decision_bounds_sql(*, agent_param: str = "agent_id") -> str:
    """Bare SELECT over ``heart.episodes`` adding the decision-window
    columns. Wrap in parentheses as a derived table; never used alone."""
    return f"""
        SELECT id, agent_id, session_id, started_at, ended_at, active, outcome,
               -- Lower bound. The grace catches a deliberation decision
               -- recorded at pre_turn step 4, before this episode is created
               -- at step 5. But it must never reach back into a predecessor
               -- that was still running: a decision made while the previous
               -- episode was genuinely open belongs to THAT episode, not to
               -- this one's grace band. Clamp to just after the predecessor's
               -- real end. (Postgres GREATEST/LEAST ignore NULLs, so a first
               -- episode -- or one whose predecessor never closed -- simply
               -- keeps the plain grace.)
               CASE
                   -- Predecessor closed: it is authoritative to its ended_at
                   -- (codex r2), so take the grace but never reach past that.
                   WHEN LAG(ended_at) OVER (
                       PARTITION BY agent_id, session_id ORDER BY started_at
                   ) IS NOT NULL
                   THEN GREATEST(
                       started_at - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds',
                       LAG(ended_at) OVER (
                           PARTITION BY agent_id, session_id ORDER BY started_at
                       ) + interval '1 microsecond'
                   )
                   -- Predecessor still open. The grace may only reach back
                   -- into time the predecessor had not yet begun. If it does
                   -- not fit, this episode gets NO grace rather than a clamped
                   -- one -- otherwise the predecessor keeps none of its own
                   -- lifetime and this episode claims decisions made while the
                   -- predecessor was genuinely running (codex r3).
                   WHEN LAG(started_at) OVER (
                       PARTITION BY agent_id, session_id ORDER BY started_at
                   ) IS NOT NULL
                   THEN CASE
                       WHEN started_at
                            - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds'
                            >= LAG(started_at) OVER (
                                PARTITION BY agent_id, session_id ORDER BY started_at
                            )
                       THEN started_at
                            - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds'
                       ELSE started_at
                   END
                   -- First episode of the session: plain grace.
                   ELSE started_at
                        - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds'
               END AS decision_window_start,
               -- Upper bound. A CLOSED episode is authoritative: ended_at is
               -- when it actually stopped, so never truncate it (codex r2 --
               -- the r1 form applied the LEAD bound to closed predecessors
               -- too, so a session reused <60s after a normal close lost its
               -- final minute of decisions to the successor, and two episodes
               -- starting <60s apart produced a window ending before its own
               -- start). Only a STUCK-OPEN episode needs bounding, and it
               -- cedes the grace band to its successor (codex r1): a decision
               -- in that band is the successor's own pre-episode deliberation
               -- decision. The microsecond step makes the two windows tile
               -- exactly rather than share their boundary instant.
               -- Mirror image of the lower bound, so consecutive windows meet
               -- at exactly one boundary: no overlap (r1), no truncation of a
               -- closed episode (r2), no inversion (r3).
               COALESCE(
                   ended_at,
                   LEAST(
                       now(),
                       CASE
                           WHEN LEAD(started_at) OVER (
                               PARTITION BY agent_id, session_id ORDER BY started_at
                           ) - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds'
                               >= started_at
                           THEN LEAD(started_at) OVER (
                               PARTITION BY agent_id, session_id ORDER BY started_at
                           ) - interval '{EPISODE_DECISION_GRACE_SECONDS} seconds'
                             - interval '1 microsecond'
                           ELSE LEAD(started_at) OVER (
                               PARTITION BY agent_id, session_id ORDER BY started_at
                           ) - interval '1 microsecond'
                       END
                   )
               ) AS decision_window_end,
               -- The next live episode of the session, which bounds an open
               -- one above (NULL: nothing does, and its window runs to now()).
               LEAD(started_at) OVER (
                   PARTITION BY agent_id, session_id ORDER BY started_at
               ) AS successor_started_at
        FROM heart.episodes
        WHERE session_id IS NOT NULL AND agent_id = :{agent_param}
          -- Codex r4: the open/closed split above keys on ended_at, but
          -- EpisodeManager._deactivate soft-deletes a trivial episode by
          -- flipping active=false and LEAVING ended_at NULL. Such a row read
          -- as "still open", so a session id reused shortly after one
          -- suppressed the live successor's grace and handed its pre-episode
          -- deliberation decision to the dead predecessor. Dead episodes are
          -- not participants: excluding them here also keeps them out of the
          -- LAG/LEAD ordering, so a live successor's grace is measured
          -- against the previous LIVE episode. Reuses the canonical liveness
          -- predicate rather than restating the rule.
          AND {episode_live_sql()}
    """


# Facts a live turn wrote for its episode: the learn_fact tool, stored
# attachments, and post_turn's inline correction (F039). Every other writer
# that sets source_episode_id runs once the session is over or its summary is
# written (fact_extractor, episode_summarizer, enumerative_extractor,
# exemplar_extractor, end_session's reflection), so its created_at says
# nothing about when the episode was last active. An allowlist: a new writer
# is ignored until it is known to be live.
_LIVE_TURN_FACT_SQL = (
    "(f.source IN ('user_direct', 'web_research', 'inline_correction') OR f.source LIKE '%-attachment')"
)


def episode_close_at_sql(target_ids_sql: str, *, agent_param: str = "agent_id") -> str:
    """Derived table ``(id, close_at, end_known)`` for the open episodes that
    ``target_ids_sql`` (a SELECT of episode ids) picks: the ``ended_at`` that
    closes each one in bulk, and whether that is a known end.

    An episode with a successor in its session closes at its current
    ``decision_window_end``. The bounds above treat a closed episode's
    ``ended_at`` as authoritative, and an open one's window ends where the
    successor begins (less the grace band). So closing it at now() would
    claim the successor's decisions and push the successor's window start
    past them (codex P2 on #825). Closing at the window end leaves both
    windows where they were.

    Anything else, including every episode without a session_id, has no such
    bound, and now() would stamp a months-old episode as ending today. It
    closes at its last real activity: the latest live-turn fact linked to it,
    decision in its window, or document chunk filed under it. Nothing the
    recovery itself writes counts (extracted facts, dialogue chunks, the
    summary). With no evidence it closes at ``started_at`` and ``end_known``
    is false, so the caller leaves ``duration_seconds`` NULL.

    Every bulk close of an open row uses this. A live session ending now
    (``EpisodeManager._end``) does not need it."""
    return f"""
        SELECT t.id,
               CASE WHEN b.successor_started_at IS NOT NULL
                    THEN b.decision_window_end
                    ELSE GREATEST(t.started_at, ev.last_activity)
               END AS close_at,
               (b.successor_started_at IS NOT NULL OR ev.last_activity IS NOT NULL) AS end_known
        FROM heart.episodes t
        LEFT JOIN ({episode_decision_bounds_sql(agent_param=agent_param)}) b
          ON b.id = t.id
        LEFT JOIN LATERAL (
            SELECT GREATEST(
                (SELECT max(f.created_at) FROM heart.facts f
                 WHERE f.agent_id = t.agent_id
                   AND f.source_episode_id = t.id
                   AND {_LIVE_TURN_FACT_SQL}),
                (SELECT max(d.created_at) FROM brain.decisions d
                 WHERE {episode_decision_join_sql("b.")}),
                (SELECT max(ch.created_at) FROM heart.episode_chunks ch
                 WHERE ch.episode_id = t.id
                   AND ch.source_kind <> 'dialogue')
            ) AS last_activity
        ) ev ON true
        WHERE t.agent_id = :{agent_param}
          AND t.id IN ({target_ids_sql})
    """


def episode_decision_join_sql(ep_prefix: str = "e.", dec_prefix: str = "d.") -> str:
    """ON-clause joining ``brain.decisions`` to the derived table produced by
    :func:`episode_decision_bounds_sql`."""
    e, d = ep_prefix, dec_prefix
    return (
        f"{d}session_id = {e}session_id "
        f"AND {d}agent_id = {e}agent_id "
        f"AND {d}created_at >= {e}decision_window_start "
        f"AND {d}created_at <= {e}decision_window_end"
    )


def episode_decisions_query(
    columns: str,
    *,
    agent_param: str = "agent_id",
    episode_param: str = "episode_id",
) -> str:
    """Full SELECT of ``columns`` from the decisions of ONE episode, oldest
    first. ``columns`` may reference ``d.`` (decision) and ``e.`` (episode)."""
    return f"""
        SELECT {columns}
        FROM ({episode_decision_bounds_sql(agent_param=agent_param)}) e
        JOIN brain.decisions d ON {episode_decision_join_sql()}
        WHERE e.id = :{episode_param}
        ORDER BY d.created_at
    """
