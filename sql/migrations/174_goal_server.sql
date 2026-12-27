-- Existing timed command approvals retain their original scope and expiry.
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS server_access JSONB;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS memory_companies JSONB;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS chat_offer JSONB;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS server_run JSONB;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_team_mode;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_team_mode CHECK (
    (server_access IS NULL AND NOT (team AND mode = 'commands')) OR
    (server_access IS NOT NULL AND mode = 'commands' AND server_access ? 'generation')
);
