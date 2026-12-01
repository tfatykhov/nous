-- 128: a goal's own settings of the sandbox (brain.goals)
--
-- sandbox: whether the goal's team may use the sandbox. Only a goal with a team whose members do not mix private things
-- and the web can have it on. sandbox_home: whether its commands reach the home network, while the owner's home switch
-- is open too. sandbox_repositories: the repositories its commands may read and push to, at most 200 names; their form
-- is checked by the application. Set by the owner's routes only. Every existing goal has it off.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. Created by the application
-- role through the migrator. Each constraint is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping the three columns (their checks go with them) and deleting
-- version 128 from schema_migrations.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_home BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_repositories JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_sandbox;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_sandbox CHECK (NOT sandbox OR (team AND NOT mix_private_web));
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_sandbox_repositories;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_sandbox_repositories CHECK (
    jsonb_typeof(sandbox_repositories) = 'array' AND jsonb_array_length(sandbox_repositories) <= 200
);
