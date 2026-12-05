CREATE TABLE IF NOT EXISTS brain.provider_jobs (
    id uuid PRIMARY KEY,
    agent_id text NOT NULL,
    goal_id uuid NOT NULL REFERENCES brain.goals(id) ON DELETE CASCADE,
    run_id uuid NOT NULL,
    slot text NOT NULL,
    service text NOT NULL,
    revision text NOT NULL,
    request_hash text NOT NULL,
    state text NOT NULL CHECK (state IN ('unknown','pending','done','failed','expired','budget_exhausted')),
    provider_id text,
    result jsonb,
    polls integer NOT NULL DEFAULT 0 CHECK (polls >= 0),
    deadline timestamptz NOT NULL,
    next_poll timestamptz,
    UNIQUE (goal_id, slot)
);
