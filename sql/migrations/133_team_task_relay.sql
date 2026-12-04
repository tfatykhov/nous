-- The owner-approved relay identity checked with a member's task. Existing tasks have no relay.
ALTER TABLE brain.team_tasks
    ADD COLUMN IF NOT EXISTS relay JSONB;
