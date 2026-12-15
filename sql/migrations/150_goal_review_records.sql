-- 150: the records of a team goal's review quality gate (built, inactive: nothing writes them yet)
--
-- The gate (codex-tasks spec v4, PR B) lets a team goal deliver or claim done only with a valid review PASS of the
-- exact candidate in the goal's current cycle. B adds the records only. The code that writes them is off
-- (nous/goals/review.py REVIEW_ACTIVE) until PR D, which needs no further schema change. Where each item of the
-- schema checklist lives:
--   cycles: one current cycle per goal (partial unique index, so the old flag is cleared before the next insert),
--     version (compare and set), state and hold_reason, producing session and root, sched_date, day_key and
--     notice_key (durable dedupe of a day and its notice, two sessions of a date apart), activated_at (activation
--     boundary), revision and criteria_rev (the current candidate and criteria revision), carried findings.
--   reviews: rounds 1 and 2 only, one per round, one non-terminal round per cycle. A queued row has no task, run,
--     digest, model or cases yet (they are bound at start). request and request_hash keep the queued request. late
--     holds verdicts that arrived late, apart from the accepted verdict. frozen_at, started_at and decided_at serve
--     recovery.
--   items: owner-facing name (one per review, compared case-insensitively), the selected original path apart from
--     the snapshot path, the producer apart from both.
--   observations: one per box_run call of a review try, with its ref number unique per review, run and try.
--   dispatches: one per authorised attempt. Ordinary attempts bind the ledger entry and idempotency key, designated
--     ones the Telegram receipt attempt, claims the journal sequence. delivery_key is the stable logical delivery,
--     indexed apart from the attempt. A switch-off dispatch also names a cycle (created under the goal lock).
--   telegram_deliveries.dispatch_id (null on a sent row means a legacy receipt), team_tasks.purpose and cycle_n.
--   Ownership: every child names its parent with its agent_id (and goal and cycle where it has them) by a composite
--   foreign key, and a cycle's goal and agent match brain.goals.
--
-- Writer and reader: the application only, and nothing writes these tables until PR D. No grant, and
-- scripts/ops/db_roles.sql is not touched, so the agent's db_query reader cannot read them. Every statement is IF NOT
-- EXISTS or drops what it adds first, so the file applies twice.
--
-- Rollback: roll back the application, then drop the two foreign keys and the columns added to brain.team_tasks and
-- brain.telegram_deliveries, DROP TABLE brain.goal_review_dispatches, brain.goal_review_observations,
-- brain.goal_review_items, brain.goal_reviews and brain.goal_review_cycles, DROP INDEX brain.uq_goals_id_agent, and
-- delete version 150 from schema_migrations.

CREATE UNIQUE INDEX IF NOT EXISTS uq_goals_id_agent ON brain.goals (id, agent_id);

CREATE TABLE IF NOT EXISTS brain.goal_review_cycles (
    agent_id     TEXT        NOT NULL,
    goal_id      UUID        NOT NULL,
    n            INTEGER     NOT NULL CHECK (n >= 1),
    current      BOOLEAN     NOT NULL DEFAULT true,
    version      INTEGER     NOT NULL DEFAULT 0 CHECK (version >= 0),
    state        TEXT        NOT NULL DEFAULT 'open'
                             CHECK (state IN ('open', 'cleared', 'held', 'superseded', 'closed')),
    hold_reason  TEXT,
    session_id   UUID        REFERENCES brain.goal_sessions(id),
    root_id      UUID,
    sched_date   DATE,
    day_key      TEXT,
    notice_key   UUID        UNIQUE,
    activated_at TIMESTAMPTZ,
    revision     INTEGER     NOT NULL DEFAULT 0 CHECK (revision >= 0),
    criteria_rev TEXT,
    carried      JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(carried) = 'array'),
    opened_by    TEXT        NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (goal_id, n),
    CONSTRAINT uq_goal_review_cycles_owner UNIQUE (agent_id, goal_id, n),
    CONSTRAINT fk_goal_review_cycles_goal FOREIGN KEY (goal_id, agent_id) REFERENCES brain.goals (id, agent_id),
    CONSTRAINT chk_goal_review_cycles_held CHECK (state <> 'held' OR hold_reason IS NOT NULL),
    CONSTRAINT chk_goal_review_cycles_current CHECK (current OR state IN ('superseded', 'closed'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_cycles_current
    ON brain.goal_review_cycles (goal_id) WHERE current;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_cycles_day
    ON brain.goal_review_cycles (goal_id, day_key) WHERE day_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS brain.goal_reviews (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      TEXT        NOT NULL,
    goal_id       UUID        NOT NULL,
    cycle_n       INTEGER     NOT NULL,
    round         INTEGER     NOT NULL CHECK (round BETWEEN 1 AND 2),
    session_id    UUID        NOT NULL REFERENCES brain.goal_sessions(id),
    task_id       UUID        UNIQUE REFERENCES brain.team_tasks(id),
    run_id        UUID,
    try           INTEGER     CHECK (try >= 0),
    request       JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(request) = 'object'),
    request_hash  TEXT        NOT NULL,
    criteria_rev  TEXT,
    revision      INTEGER,
    requirements  JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(requirements) = 'array'),
    cases         JSONB       CHECK (cases IS NULL OR jsonb_typeof(cases) = 'array'),
    digest        TEXT        CHECK (digest IS NULL OR digest ~ '^[0-9a-f]{64}$'),
    model         TEXT,
    model_reason  TEXT,
    state         TEXT        NOT NULL DEFAULT 'queued'
                              CHECK (state IN ('queued', 'frozen', 'running', 'pass', 'findings', 'invalid', 'stale')),
    verdict       JSONB,
    late          JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(late) = 'array'),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    frozen_at     TIMESTAMPTZ,
    started_at    TIMESTAMPTZ,
    decided_at    TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_goal_reviews_round UNIQUE (goal_id, cycle_n, round),
    CONSTRAINT uq_goal_reviews_owner UNIQUE (id, agent_id),
    CONSTRAINT uq_goal_reviews_cycle UNIQUE (id, agent_id, goal_id, cycle_n),
    CONSTRAINT fk_goal_reviews_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_review_cycles (agent_id, goal_id, n),
    CONSTRAINT chk_goal_reviews_frozen CHECK (
        state NOT IN ('frozen', 'running', 'pass', 'findings')
        OR (digest IS NOT NULL AND model IS NOT NULL AND cases IS NOT NULL AND frozen_at IS NOT NULL)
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
    source_path   TEXT,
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
    agent_id    TEXT        NOT NULL,
    review_id   UUID        NOT NULL,
    run_id      UUID        NOT NULL,
    try         INTEGER     NOT NULL CHECK (try >= 0),
    call_id     TEXT        NOT NULL,
    n           INTEGER     NOT NULL CHECK (n >= 1),
    tool        TEXT        NOT NULL,
    exit_code   INTEGER,
    ended       TEXT,
    stdout_head TEXT        NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (review_id, run_id, try, call_id),
    CONSTRAINT uq_goal_review_observations_ref UNIQUE (review_id, run_id, try, n),
    CONSTRAINT fk_goal_review_observations_review FOREIGN KEY (review_id, agent_id)
        REFERENCES brain.goal_reviews (id, agent_id)
);

CREATE TABLE IF NOT EXISTS brain.goal_review_dispatches (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id        TEXT        NOT NULL,
    goal_id         UUID        NOT NULL,
    cycle_n         INTEGER     NOT NULL,
    review_id       UUID,
    digest          TEXT        CHECK (digest IS NULL OR digest ~ '^[0-9a-f]{64}$'),
    item_name       TEXT        NOT NULL,
    sha256          TEXT        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    delivery_key    TEXT        NOT NULL,
    kind            TEXT        NOT NULL CHECK (kind IN ('ordinary', 'designated', 'claim')),
    idempotency_key TEXT,
    ledger_id       UUID,
    attempt_id      UUID,
    journal_seq     BIGINT,
    authority       TEXT        NOT NULL CHECK (authority IN ('review', 'switch_off')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_goal_review_dispatches_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_review_cycles (agent_id, goal_id, n),
    CONSTRAINT fk_goal_review_dispatches_review FOREIGN KEY (review_id, agent_id, goal_id, cycle_n)
        REFERENCES brain.goal_reviews (id, agent_id, goal_id, cycle_n),
    CONSTRAINT chk_goal_review_dispatches_review CHECK (
        authority <> 'review' OR (review_id IS NOT NULL AND digest IS NOT NULL)
    ),
    CONSTRAINT chk_goal_review_dispatches_kind CHECK (
        (kind = 'ordinary' AND idempotency_key IS NOT NULL)
        OR (kind = 'designated' AND attempt_id IS NOT NULL)
        OR (kind = 'claim' AND journal_seq IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS ix_goal_review_dispatches_delivery
    ON brain.goal_review_dispatches (agent_id, goal_id, delivery_key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_ledger
    ON brain.goal_review_dispatches (ledger_id) WHERE ledger_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_attempt
    ON brain.goal_review_dispatches (attempt_id) WHERE attempt_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_review_dispatches_claim
    ON brain.goal_review_dispatches (journal_seq) WHERE journal_seq IS NOT NULL;

ALTER TABLE brain.telegram_deliveries
    ADD COLUMN IF NOT EXISTS dispatch_id UUID REFERENCES brain.goal_review_dispatches(id);

ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS purpose TEXT NOT NULL DEFAULT 'build';
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS cycle_n INTEGER;
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_purpose_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_purpose_check CHECK (purpose IN ('build', 'review'));
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS fk_team_tasks_cycle;
ALTER TABLE brain.team_tasks ADD CONSTRAINT fk_team_tasks_cycle FOREIGN KEY (agent_id, goal_id, cycle_n)
    REFERENCES brain.goal_review_cycles (agent_id, goal_id, n);
