-- A decision belongs to one goal, even if a later session asks about the same step.
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS targets JSONB;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS help_id UUID;
CREATE TABLE IF NOT EXISTS brain.goal_needs (
    id UUID PRIMARY KEY,
    agent_id TEXT NOT NULL,
    goal_id UUID NOT NULL REFERENCES brain.goals(id) ON DELETE CASCADE,
    session_id UUID NOT NULL REFERENCES brain.goal_sessions(id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    category INTEGER NOT NULL CHECK (category BETWEEN 1 AND 4),
    spec JSONB NOT NULL,
    state TEXT NOT NULL,
    answer TEXT NOT NULL DEFAULT '',
    solver TEXT,
    consulted BOOLEAN NOT NULL DEFAULT FALSE,
    tokens INTEGER NOT NULL DEFAULT 0,
    asked BOOLEAN NOT NULL DEFAULT FALSE,
    proposal_id UUID,
    standing BOOLEAN NOT NULL DEFAULT FALSE,
    used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(agent_id, goal_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_goal_needs_session ON brain.goal_needs(session_id);
