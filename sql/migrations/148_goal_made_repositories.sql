-- 148: the repositories a goal's team may make, and those it made (brain.goals)
--
-- sandbox_make: the goal's own word on whether its team may make private repositories under the relay's account.
-- NULL, the value of every goal, follows the owner's Team-tab setting team_repositories_mode. TRUE or FALSE is what the
-- owner set on the goal's page.
-- sandbox_made: every repository the goal's team reserved (owner/name), at most 3. A name stays when the owner removes it
-- from the goal's lists, so the cap counts all it ever made, and it is no part of the lists' own check.
--
-- Writer and reader: the app only. The relay never reads the database: it keeps its own record of what it made. No
-- grant, and scripts/ops/db_roles.sql is not touched. Created by the application role through the migrator. The
-- constraint is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping both columns (the check goes with them) and deleting version 148
-- from schema_migrations.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_make BOOLEAN;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_made JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_sandbox_made;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_sandbox_made CHECK (
    jsonb_typeof(sandbox_made) = 'array' AND jsonb_array_length(sandbox_made) <= 3
);
