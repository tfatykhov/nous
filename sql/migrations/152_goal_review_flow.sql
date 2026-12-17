-- 152: the team review as a step before done (codex-tasks/TEAM-REVIEW-FLOW-BUILD-2026-12-16.md, decision 65de7f90)
--
-- The lead of a team goal declares the finished work ready (ready_for_review), a reviewer and a critic run the
-- adversarial-review skill over the frozen candidate, findings go back to the team, and the lead declares the fixed
-- work ready again. Migration 150 allowed two reviews per cycle with one run each. This migration lets a cycle hold
-- any number of candidates and keeps each review's role runs as child rows.
--   goal_reviews.generation: the candidate the lead declared ready, counted from 1 within the cycle, one review each.
--     It replaces the one-review-per-round key. round stays the quality round (1 or 2, the failed reviews before it
--     plus one), so a candidate that went stale under review does not count as a failure. A review written under 150
--     gets its round as its generation (150 kept one review per round, so they cannot collide), and only a row with
--     no generation yet is filled, so a second run keeps later generations.
--   goal_reviews.state: unresolved (the reviewer and the critic did not agree by the last exchange) and failed (the
--     review could not run: the skill is missing, the reviewer kept failing, or there was no budget) are added.
--   goal_reviews.skill_id, skill_version, skill_hash: the adversarial-review skill as pinned when the review started.
--   The check that a running or decided review names one task, run and try is dropped: its runs are the turn rows.
--   goal_review_cycles.hold_reason: why a cycle is held, now one of four codes (two_failed_reviews, unresolved,
--     reviewer_unavailable, no_capacity). Migration 150's check keeps it set on a held cycle. 150 took any text: a
--     value that is not a code is kept in hold_reason_legacy. One that is a code but for case and spaces becomes that
--     code. Any other text on a held cycle becomes reviewer_unavailable, so the cycle stays held and no failed
--     review is made up, and on a cycle that is not held it becomes NULL.
--   team_tasks.purpose: delivery is added, a task given out after a review passed that hands the reviewed work on.
--     It does not change the work under review.
--   team_tasks.dropped_at, dropped_why: the lead dropped a build task that ended without its work (failed, cancelled,
--     could not finish, never started), with its reason. A dropped task no longer keeps the review cycle's work from
--     being ready. Both set or neither.
--   goal_review_turns: one row per role run of a review, keyed by loop, exchange (at most 3), role and attempt. The
--     row names the team task the harness gave the reviewer or the critic (a member of purpose review, shown with
--     the team), its run, the machine envelope the harness read from the run and the role's final block. Like 150's
--     children it names its review and its task by agent, goal and cycle, so both belong to the same cycle.
--   goal_reviews.skill_*: all three set or none, and a set hash is 64 hex characters.
--   intentions.source_kind and result_inbox.source_kind: review is added, the pending intention a review holds under
--     the lead's session root from its freeze to its first role run (keyed by the review id), and the one result
--     it writes when the review goes stale or is held before that run. The checks are dropped and added again.
--
-- Writer and reader: the application only. No grant, and scripts/ops/db_roles.sql is not touched, so the agent's
-- db_query reader cannot read the new table. Every statement is IF NOT EXISTS, drops what it adds first or updates
-- only rows not yet converted, so the file applies twice.
--
-- Rollback: roll back the application and keep the schema. Code from before 152 writes none of these rows, and the
-- forward SQL drops constraints, not rows. Putting 150's checks back would mean deleting review history, so there is
-- no down script.
-- A review intention still pending at a rollback holds its root open until the root's deadline expires it.

ALTER TABLE brain.goal_reviews ADD COLUMN IF NOT EXISTS generation INTEGER;
UPDATE brain.goal_reviews SET generation = round WHERE generation IS NULL;
ALTER TABLE brain.goal_reviews ALTER COLUMN generation SET DEFAULT 1;
ALTER TABLE brain.goal_reviews ALTER COLUMN generation SET NOT NULL;
ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS goal_reviews_generation_check;
ALTER TABLE brain.goal_reviews ADD CONSTRAINT goal_reviews_generation_check CHECK (generation >= 1);
ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS uq_goal_reviews_round;
ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS uq_goal_reviews_generation;
ALTER TABLE brain.goal_reviews ADD CONSTRAINT uq_goal_reviews_generation UNIQUE (goal_id, cycle_n, generation);

ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS goal_reviews_state_check;
ALTER TABLE brain.goal_reviews ADD CONSTRAINT goal_reviews_state_check CHECK (
    state IN ('queued', 'frozen', 'running', 'pass', 'findings', 'invalid', 'stale', 'unresolved', 'failed')
);
ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS chk_goal_reviews_run;

ALTER TABLE brain.goal_reviews ADD COLUMN IF NOT EXISTS skill_id UUID;
ALTER TABLE brain.goal_reviews ADD COLUMN IF NOT EXISTS skill_version INTEGER;
ALTER TABLE brain.goal_reviews ADD COLUMN IF NOT EXISTS skill_hash TEXT;
ALTER TABLE brain.goal_reviews DROP CONSTRAINT IF EXISTS chk_goal_reviews_skill;
ALTER TABLE brain.goal_reviews ADD CONSTRAINT chk_goal_reviews_skill CHECK (
    (skill_id IS NULL AND skill_version IS NULL AND skill_hash IS NULL)
    OR (skill_id IS NOT NULL AND skill_version IS NOT NULL AND skill_hash IS NOT NULL AND skill_hash ~ '^[0-9a-f]{64}$')
);

ALTER TABLE brain.goal_review_cycles DROP CONSTRAINT IF EXISTS goal_review_cycles_hold_reason_check;
ALTER TABLE brain.goal_review_cycles ADD COLUMN IF NOT EXISTS hold_reason_legacy TEXT;
UPDATE brain.goal_review_cycles SET
    hold_reason_legacy = hold_reason,
    hold_reason = CASE
        WHEN lower(btrim(hold_reason)) IN ('two_failed_reviews', 'unresolved', 'reviewer_unavailable', 'no_capacity')
            THEN lower(btrim(hold_reason))
        WHEN state = 'held' THEN 'reviewer_unavailable'
    END
WHERE hold_reason NOT IN ('two_failed_reviews', 'unresolved', 'reviewer_unavailable', 'no_capacity');
ALTER TABLE brain.goal_review_cycles ADD CONSTRAINT goal_review_cycles_hold_reason_check CHECK (
    hold_reason IN ('two_failed_reviews', 'unresolved', 'reviewer_unavailable', 'no_capacity')
);

ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_purpose_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_purpose_check CHECK (purpose IN ('build', 'review', 'delivery'));
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS dropped_at TIMESTAMPTZ;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS dropped_why TEXT;
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS chk_team_tasks_dropped;
ALTER TABLE brain.team_tasks ADD CONSTRAINT chk_team_tasks_dropped CHECK ((dropped_at IS NULL) = (dropped_why IS NULL));

CREATE TABLE IF NOT EXISTS brain.goal_review_turns (
    agent_id   TEXT        NOT NULL,
    review_id  UUID        NOT NULL,
    loop       INTEGER     NOT NULL DEFAULT 1 CHECK (loop >= 1),
    exchange   INTEGER     NOT NULL CHECK (exchange BETWEEN 1 AND 3),
    role       TEXT        NOT NULL CHECK (role IN ('reviewer', 'critic')),
    attempt    INTEGER     NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    goal_id    UUID        NOT NULL,
    cycle_n    INTEGER     NOT NULL,
    task_id    UUID        UNIQUE,
    run_id     UUID        UNIQUE,
    state      TEXT        NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'done', 'failed', 'late')),
    envelope   JSONB       CHECK (envelope IS NULL OR jsonb_typeof(envelope) = 'object'),
    block      TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (review_id, loop, exchange, role, attempt),
    CONSTRAINT fk_goal_review_turns_review FOREIGN KEY (review_id, agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_reviews (id, agent_id, goal_id, cycle_n),
    CONSTRAINT fk_goal_review_turns_task FOREIGN KEY (task_id, agent_id, goal_id, cycle_n)
        REFERENCES brain.team_tasks (id, agent_id, goal_id, cycle_n)
);

ALTER TABLE brain.intentions DROP CONSTRAINT IF EXISTS chk_intentions_source_kind;
ALTER TABLE brain.intentions ADD CONSTRAINT chk_intentions_source_kind
    CHECK (source_kind IN ('subtask', 'dag', 'schedule', 'review'));

ALTER TABLE heart.result_inbox DROP CONSTRAINT IF EXISTS chk_result_inbox_source_kind;
ALTER TABLE heart.result_inbox ADD CONSTRAINT chk_result_inbox_source_kind
    CHECK (source_kind IN ('subtask', 'dag', 'intention_report', 'review'));
