-- 144: the repositories where a goal's team may open a pull request and merge it (brain.goals)
--
-- sandbox_merge: a part of sandbox_repositories, spelled the same, at most 200 names. The relay (box/relay.py) reads
-- the whole list file as broken when a merge entry is not among the goal's repositories, so the check here keeps a
-- writer's mistake from stopping git for every goal. Set by the owner's routes only. Every existing goal has none.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. Created by the application
-- role through the migrator. The constraint is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping the column (its check goes with it) and deleting version 144
-- from schema_migrations.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_merge JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_sandbox_merge;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_sandbox_merge CHECK (
    jsonb_typeof(sandbox_merge) = 'array' AND jsonb_array_length(sandbox_merge) <= 200
    AND sandbox_merge <@ sandbox_repositories
);
