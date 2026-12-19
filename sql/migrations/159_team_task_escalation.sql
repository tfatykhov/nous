-- 159: record a difficulty choice raised after a failed or token-capped team run.
-- Existing choices and their policy versions stay unchanged. No new privileges are needed.
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_model_source_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_model_source_check
    CHECK (model_source IN ('explicit', 'type', 'difficulty', 'escalated'));
