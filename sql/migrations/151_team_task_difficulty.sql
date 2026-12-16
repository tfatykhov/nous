-- 151: a team task keeps the difficulty its lead rated and where its model came from
--
-- brain.team_tasks gains four nullable columns: difficulty (simple, standard or hard, as task_assign was given it),
-- model_source (explicit: the lead named the model, type: the member type's model, difficulty: picked from the
-- difficulty by worker_options.model_for), model_policy (the version of that rule) and selection, a JSON object of
-- what the call asked for (its type, its model and its difficulty, null where it gave none), which tells a replay of
-- the call from another call. Rows written before this migration keep NULL in all four, and so do the rows of a later
-- purpose that rates no difficulty.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. Each column is added only if
-- missing and each check is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping the two checks and the four columns and deleting version 151
-- from schema_migrations.

ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS difficulty TEXT;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS model_source TEXT;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS model_policy INTEGER;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS selection JSONB;
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_difficulty_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_difficulty_check
    CHECK (difficulty IN ('simple', 'standard', 'hard'));
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_model_source_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_model_source_check
    CHECK (model_source IN ('explicit', 'type', 'difficulty'));
