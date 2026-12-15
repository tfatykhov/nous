-- 150: the records of a team goal's review quality gate (built, inactive: nothing writes them yet)
--
-- The gate (codex-tasks/TEAM-REVIEW-SPEC-FINAL-2026-12-15.md, section 1) lets a team goal deliver or claim done only
-- with a valid review PASS of the exact candidate in the goal's current cycle. PR B adds the records. The code that
-- writes them is off (nous/goals/review.py REVIEW_ACTIVE) until PR D, which needs no further schema change.
--   goal_sessions.sched_date: the scheduling day of a session of a goal that runs every day, stored when the session
--     starts (the pacing zone then in force, UTC with pacing off) and never reinterpreted. Sessions from before 150
--     are filled by PR D once before activation (nous/goals/review.py backfill_session_days).
--   cycles: at most one current cycle per goal (partial unique index: the old flag is cleared before the next
--     insert), one cycle per goal day (sessions of the same date share it), version (compare and set), rev (the
--     candidate and criteria revision), hold_reason, the producing session (set to NULL when the driver deletes a
--     session that never started, so the cycle is kept), activated_at, notice_key and notice_sent (one notice per goal
--     and date), carried findings.
--   reviews: rounds 1 and 2 only, one per round, one non-terminal round per cycle. A queued row has no task, run,
--     digest, model, rev or cases yet (bound at start). late keeps rejected verdicts apart from the accepted one.
--   items: the owner-facing name (one per review, compared case-insensitively), the selected original path apart
--     from the snapshot path, the producer apart from both.
--   observations: one per box_run call of a review try. call_id is the reviewer-visible ref (obs-<call_id>).
--   dispatches: one per authorised attempt or claim. A send (send_ordinary, send_designated) has an outcome, a
--     logical_key (the delivery slot, no cycle, review or round in it), item, sha256 and recipient, and once bound
--     its exact attempt (attempt_ref: the ledger entry UUID or the Telegram attempt UUID, unique per kind). At most
--     one live send (pending, sent, unknown) per goal and slot. A claim has the journal_seq (unique per goal),
--     body_sha and rev, and no outcome, chat or attempt. A reviewed one names its review and digest. detail holds the
--     switch-off required set, the reservation fence and recovery metadata. The column is authority because
--     AUTHORIZATION is a reserved word.
--   telegram_deliveries.dispatch_id (null on a sent row means a legacy receipt), team_tasks.purpose and cycle_n.
--   The activation marker is the nous_system.config key goal_review_activated_at:<agent_id>, written by D only.
--   Ownership: every child names its parent with its agent_id (and goal and cycle where it has them) by a composite
--   foreign key: a cycle's goal and producing session, a review's cycle and team task (of the same cycle), an item's,
--   observation's and dispatch's review, a dispatch's cycle and a Telegram receipt's dispatch. Left to PR D in code: a
--   review task's purpose, a claim's journal row (agent, goal, kind and body) and a send's attempt evidence.
--
-- Writer and reader: the application only, and nothing but the day of a new session writes these until PR D. No
-- grant, and scripts/ops/db_roles.sql is not touched, so the agent's db_query reader cannot read them. Every
-- statement is IF NOT EXISTS or drops what it adds first, so the file applies twice.
--
-- Rollback: roll back the application, then drop the foreign keys, owner indexes and columns added to
-- brain.team_tasks, brain.telegram_deliveries and brain.goal_sessions, DROP TABLE brain.goal_review_dispatches,
-- brain.goal_review_observations, brain.goal_review_items, brain.goal_reviews and brain.goal_review_cycles, DROP
-- INDEX brain.uq_goals_id_agent, and delete version 150 from schema_migrations.

ALTER TABLE brain.goal_sessions ADD COLUMN IF NOT EXISTS sched_date DATE;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_sessions_owner ON brain.goal_sessions (id, goal_id, agent_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_goals_id_agent ON brain.goals (id, agent_id);

CREATE TABLE IF NOT EXISTS brain.goal_review_cycles (
    agent_id            TEXT        NOT NULL,
    goal_id             UUID        NOT NULL,
    n                   INTEGER     NOT NULL CHECK (n >= 1),
    current             BOOLEAN     NOT NULL DEFAULT true,
    version             INTEGER     NOT NULL DEFAULT 0 CHECK (version >= 0),
    rev                 INTEGER     NOT NULL DEFAULT 0 CHECK (rev >= 0),
    state               TEXT        NOT NULL DEFAULT 'open'
                                    CHECK (state IN ('open', 'cleared', 'held', 'superseded', 'closed')),
    sched_date          DATE,
    producer_session_id UUID,
    activated_at        TIMESTAMPTZ,
    hold_reason         TEXT,
    notice_key          UUID        UNIQUE,
    notice_sent         BOOLEAN     NOT NULL DEFAULT false,
    carried             JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(carried) = 'array'),
    opened_by           TEXT        NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (goal_id, n),
    CONSTRAINT uq_goal_review_cycles_owner UNIQUE (agent_id, goal_id, n),
    CONSTRAINT fk_goal_review_cycles_goal FOREIGN KEY (goal_id, agent_id) REFERENCES brain.goals (id, agent_id),
    CONSTRAINT fk_goal_review_cycles_session FOREIGN KEY (producer_session_id, goal_id, agent_id)
        REFERENCES brain.goal_sessions (id, goal_id, agent_id) ON DELETE SET NULL (producer_session_id),
    CONSTRAINT chk_goal_review_cycles_held CHECK (state <> 'held' OR hold_reason IS NOT NULL)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_cycles_current
    ON brain.goal_review_cycles (goal_id) WHERE current;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_cycles_day
    ON brain.goal_review_cycles (goal_id, sched_date) WHERE sched_date IS NOT NULL;

ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'build';
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS cycle_n INTEGER;
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_purpose_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_purpose_check CHECK (purpose IN ('build', 'review'));
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS fk_team_tasks_cycle;
ALTER TABLE brain.team_tasks ADD CONSTRAINT fk_team_tasks_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
    REFERENCES brain.goal_review_cycles (agent_id, goal_id, n);
CREATE UNIQUE INDEX IF NOT EXISTS uq_team_tasks_owner ON brain.team_tasks (id, agent_id, goal_id, cycle_n);

CREATE TABLE IF NOT EXISTS brain.goal_reviews (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      TEXT        NOT NULL,
    goal_id       UUID        NOT NULL,
    cycle_n       INTEGER     NOT NULL,
    round         INTEGER     NOT NULL CHECK (round BETWEEN 1 AND 2),
    task_id       UUID        UNIQUE,
    run_id        UUID,
    try           INTEGER     CHECK (try >= 0),
    request       JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(request) = 'object'),
    request_hash  TEXT        NOT NULL,
    criteria_rev  TEXT,
    requirements  JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(requirements) = 'array'),
    cases         JSONB       CHECK (cases IS NULL OR jsonb_typeof(cases) = 'array'),
    digest        TEXT        CHECK (digest IS NULL OR digest ~ '^[0-9a-f]{64}$'),
    model         TEXT,
    model_reason  TEXT,
    rev           INTEGER     CHECK (rev >= 0),
    state         TEXT        NOT NULL DEFAULT 'queued'
                              CHECK (state IN ('queued', 'frozen', 'running', 'pass', 'findings', 'invalid', 'stale')),
    verdict       JSONB,
    late          JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(late) = 'array'),
    frozen_at     TIMESTAMPTZ,
    decided_at    TIMESTAMPTZ,
    recovered_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_goal_reviews_round UNIQUE (goal_id, cycle_n, round),
    CONSTRAINT uq_goal_reviews_owner UNIQUE (id, agent_id),
    CONSTRAINT uq_goal_reviews_cycle UNIQUE (id, agent_id, goal_id, cycle_n),
    CONSTRAINT fk_goal_reviews_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_review_cycles (agent_id, goal_id, n),
    CONSTRAINT fk_goal_reviews_task FOREIGN KEY (task_id, agent_id, goal_id, cycle_n)
        REFERENCES brain.team_tasks (id, agent_id, goal_id, cycle_n),
    CONSTRAINT chk_goal_reviews_frozen CHECK (
        state NOT IN ('frozen', 'running', 'pass', 'findings')
        OR (digest IS NOT NULL AND model IS NOT NULL AND rev IS NOT NULL AND cases IS NOT NULL
            AND frozen_at IS NOT NULL)
    ),
    CONSTRAINT chk_goal_reviews_run CHECK (
        state NOT IN ('running', 'pass', 'findings') OR (task_id IS NOT NULL AND run_id IS NOT NULL AND try IS NOT NULL)
    ),
    CONSTRAINT chk_goal_reviews_decided CHECK (
        state NOT IN ('pass', 'findings') OR (verdict IS NOT NULL AND decided_at IS NOT NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_reviews_live
    ON brain.goal_reviews (goal_id, cycle_n) WHERE state IN ('queued', 'frozen', 'running');

CREATE TABLE IF NOT EXISTS brain.goal_review_items (
    agent_id      TEXT        NOT NULL,
    review_id     UUID        NOT NULL,
    name          TEXT        NOT NULL CHECK (length(name) BETWEEN 1 AND 255),
    role          TEXT        NOT NULL CHECK (role IN ('deliverable', 'report', 'source')),
    original_path TEXT,
    snapshot_path TEXT        NOT NULL,
    sha256        TEXT        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    size          BIGINT      NOT NULL CHECK (size >= 0),
    producer      JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (review_id, name),
    CONSTRAINT fk_goal_review_items_review FOREIGN KEY (review_id, agent_id)
        REFERENCES brain.goal_reviews (id, agent_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_items_name
    ON brain.goal_review_items (review_id, lower(name));

CREATE TABLE IF NOT EXISTS brain.goal_review_observations (
    agent_id       TEXT        NOT NULL,
    review_id      UUID        NOT NULL,
    run_id         UUID        NOT NULL,
    try            INTEGER     NOT NULL CHECK (try >= 0),
    call_id        TEXT        NOT NULL CHECK (length(call_id) BETWEEN 1 AND 64),
    tool           TEXT        NOT NULL,
    exit_code      INTEGER,
    ended          TEXT,
    terminated     BOOLEAN     NOT NULL DEFAULT false,
    runtime_marker TEXT,
    stdout_head    TEXT        NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (review_id, run_id, try, call_id),
    CONSTRAINT fk_goal_review_observations_review FOREIGN KEY (review_id, agent_id)
        REFERENCES brain.goal_reviews (id, agent_id)
);

CREATE TABLE IF NOT EXISTS brain.goal_review_dispatches (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      TEXT        NOT NULL,
    goal_id       UUID        NOT NULL,
    cycle_n       INTEGER     NOT NULL,
    kind          TEXT        NOT NULL CHECK (kind IN ('send_ordinary', 'send_designated', 'claim')),
    authority     TEXT        NOT NULL CHECK (authority IN ('review', 'switch_off')),
    review_id     UUID,
    digest        TEXT        CHECK (digest IS NULL OR digest ~ '^[0-9a-f]{64}$'),
    rev           INTEGER     NOT NULL CHECK (rev >= 0),
    logical_key   TEXT,
    item_name     TEXT,
    sha256        TEXT        CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'),
    resolved_chat TEXT,
    outcome       TEXT        CHECK (outcome IN ('pending', 'sent', 'unknown', 'refused')),
    attempt_ref   UUID,
    journal_seq   BIGINT,
    body_sha      TEXT        CHECK (body_sha IS NULL OR body_sha ~ '^[0-9a-f]{64}$'),
    detail        JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_goal_review_dispatches_owner UNIQUE (id, goal_id, agent_id),
    CONSTRAINT fk_goal_review_dispatches_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_review_cycles (agent_id, goal_id, n),
    CONSTRAINT fk_goal_review_dispatches_review FOREIGN KEY (review_id, agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_reviews (id, agent_id, goal_id, cycle_n),
    CONSTRAINT chk_goal_review_dispatches_review CHECK (
        authority <> 'review' OR (review_id IS NOT NULL AND digest IS NOT NULL)
    ),
    CONSTRAINT chk_goal_review_dispatches_kind CHECK (
        (kind <> 'claim' AND outcome IS NOT NULL AND logical_key IS NOT NULL AND item_name IS NOT NULL
            AND sha256 IS NOT NULL AND resolved_chat IS NOT NULL AND journal_seq IS NULL AND body_sha IS NULL)
        OR (kind = 'claim' AND journal_seq IS NOT NULL AND body_sha IS NOT NULL AND outcome IS NULL
            AND attempt_ref IS NULL AND resolved_chat IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_goal_review_dispatches_slot
    ON brain.goal_review_dispatches (agent_id, goal_id, logical_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_live_slot
    ON brain.goal_review_dispatches (goal_id, logical_key)
    WHERE kind <> 'claim' AND outcome IN ('pending', 'sent', 'unknown');
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_attempt
    ON brain.goal_review_dispatches (kind, attempt_ref) WHERE attempt_ref IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_claim
    ON brain.goal_review_dispatches (goal_id, journal_seq) WHERE journal_seq IS NOT NULL;

ALTER TABLE brain.telegram_deliveries ADD COLUMN IF NOT EXISTS dispatch_id UUID;
ALTER TABLE brain.telegram_deliveries DROP CONSTRAINT IF EXISTS fk_telegram_deliveries_dispatch;
ALTER TABLE brain.telegram_deliveries ADD CONSTRAINT fk_telegram_deliveries_dispatch
    FOREIGN KEY (dispatch_id, goal_id, agent_id) REFERENCES brain.goal_review_dispatches (id, goal_id, agent_id);
