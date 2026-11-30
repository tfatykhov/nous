-- 127: a goal worked on with a team (brain.goals.team), and the records of its tasks
--
-- brain.goals: team and the five numbers of a team, set together when the goal is created. A goal without a team has
-- the numbers NULL, which every existing row keeps. A goal with a team is never in mode 'commands'.
-- brain.goal_sessions.team: whether the session was started with a team. Written when it starts, never changed.
--
-- brain.team_tasks: one row per task of a session. n is its number in the session, assign_key names the call that made
-- it. run_id is the heart.subtasks row that does it, NULL only while not_started says why there is none. What a task
-- costs and how it ended are read from that row. The texts of a task with a run are never changed, until they are
-- cleared 90 days after its goal ended. rounds keeps the texts of the earlier rounds of a task that was not started,
-- oldest first, each with its time.
--
-- brain.team_messages: what was said, in order. Append only: a row's body may be cleared, nothing else changes.
-- source_key names what a row was written for, so writing it again adds nothing.
--
-- brain.team_checks: one row per check of a task's texts, with no text of them.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. Created by the application
-- role through the migrator. Each constraint is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping brain.team_messages, brain.team_checks and brain.team_tasks,
-- the column team of brain.goal_sessions, the columns team, team_size, tasks_per_session, planning_rounds,
-- session_budget, task_token_cap and mix_private_web of brain.goals (their two checks go with them), and deleting
-- version 127 from schema_migrations.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS team BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS team_size INTEGER;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS tasks_per_session INTEGER;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS planning_rounds INTEGER;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS session_budget BIGINT;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS task_token_cap INTEGER;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS mix_private_web BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_team;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_team CHECK (
    team = FALSE
    OR (team_size IS NOT NULL AND team_size BETWEEN 1 AND 6
        AND tasks_per_session IS NOT NULL AND tasks_per_session BETWEEN 1 AND 24
        AND planning_rounds IS NOT NULL AND planning_rounds BETWEEN 2 AND 40
        AND session_budget IS NOT NULL AND session_budget BETWEEN 100000 AND 5000000
        AND task_token_cap IS NOT NULL AND task_token_cap BETWEEN 20000 AND 500000)
);
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_team_mode;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_team_mode CHECK (NOT (team AND mode = 'commands'));
ALTER TABLE brain.goal_sessions ADD COLUMN IF NOT EXISTS team BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS brain.team_tasks (
    id              UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id        TEXT        NOT NULL,
    goal_id         UUID        NOT NULL REFERENCES brain.goals(id),
    session_id      UUID        NOT NULL REFERENCES brain.goal_sessions(id),
    root_id         UUID        NOT NULL,
    n               INTEGER     NOT NULL CHECK (n >= 1),
    assign_key      TEXT        NOT NULL CHECK (char_length(assign_key) BETWEEN 1 AND 60),
    member          TEXT        NOT NULL CHECK (char_length(member) BETWEEN 1 AND 30),
    side            TEXT        NOT NULL CHECK (side IN ('out', 'private', 'neither')),
    title           TEXT        NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
    brief           TEXT        NOT NULL CHECK (char_length(brief) BETWEEN 1 AND 20000),
    done_when       TEXT        NOT NULL CHECK (char_length(done_when) BETWEEN 1 AND 1000),
    persona_id      UUID,
    persona_name    TEXT,
    persona_version INTEGER,
    model           TEXT        NOT NULL,
    tools           JSONB       NOT NULL CHECK (jsonb_typeof(tools) = 'array'),
    inputs          JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(inputs) = 'array'),
    continues_n     INTEGER,
    token_cap       INTEGER     NOT NULL CHECK (token_cap > 0),
    text_hash       TEXT        NOT NULL,
    run_id          UUID        UNIQUE,
    not_started     TEXT        CHECK (not_started IN ('found', 'found_twice')),
    check_rounds    INTEGER     NOT NULL DEFAULT 0 CHECK (check_rounds >= 0),
    rounds          JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(rounds) = 'array'),
    lost_runs       INTEGER     NOT NULL DEFAULT 0 CHECK (lost_runs >= 0),
    round_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_team_tasks_n UNIQUE (session_id, n),
    CONSTRAINT uq_team_tasks_key UNIQUE (session_id, assign_key),
    CONSTRAINT chk_team_tasks_run CHECK ((run_id IS NULL) = (not_started IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_team_tasks_goal ON brain.team_tasks (goal_id, side);

CREATE TABLE IF NOT EXISTS brain.team_messages (
    id              BIGSERIAL   PRIMARY KEY,
    agent_id        TEXT        NOT NULL,
    goal_id         UUID        NOT NULL REFERENCES brain.goals(id),
    session_id      UUID        NOT NULL REFERENCES brain.goal_sessions(id),
    task_id         UUID        REFERENCES brain.team_tasks(id),
    at              TIMESTAMPTZ NOT NULL,
    sender          TEXT        NOT NULL,
    recipient       TEXT        NOT NULL,
    kind            TEXT        NOT NULL
                    CHECK (kind IN ('goal', 'task', 'check', 'report', 'ask_owner', 'answer', 'note', 'limit')),
    body            TEXT        NOT NULL,
    files           JSONB       NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(files) = 'array'),
    source_key      TEXT        NOT NULL,
    body_cleared_at TIMESTAMPTZ,
    CONSTRAINT uq_team_messages_source UNIQUE (agent_id, source_key)
);
CREATE INDEX IF NOT EXISTS idx_team_messages_goal ON brain.team_messages (goal_id, id);

CREATE TABLE IF NOT EXISTS brain.team_checks (
    id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id   TEXT        NOT NULL,
    goal_id    UUID        NOT NULL REFERENCES brain.goals(id),
    session_id UUID        NOT NULL REFERENCES brain.goal_sessions(id),
    text_hash  TEXT        NOT NULL,
    round      INTEGER     NOT NULL CHECK (round >= 1),
    model      TEXT        NOT NULL,
    version    TEXT        NOT NULL,
    result     TEXT        NOT NULL CHECK (result IN ('clean', 'found', 'unavailable')),
    found      INTEGER     NOT NULL DEFAULT 0 CHECK (found >= 0),
    reason     TEXT        CHECK (reason IN ('timeout', 'error', 'malformed', 'day_limit')),
    tokens_in  INTEGER,
    tokens_out INTEGER,
    calls      SMALLINT    NOT NULL DEFAULT 0 CHECK (calls >= 0),
    latency_ms INTEGER,
    at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_team_checks_agent ON brain.team_checks (agent_id, at);
