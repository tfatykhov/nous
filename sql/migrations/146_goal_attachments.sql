-- 146: the files the owner attached to a goal (brain.goals)
--
-- attachments: at most 10 items, each {id, name, media_type, bytes, path, added_at}. The file itself is under the
-- workspace at path (goals/<goal id>/attachments/<id>.<ext>, both chosen by the server); name is the owner's file
-- name, sanitized, for display only. Written by the owner's routes only (nous/goals/attachments.py). Every existing
-- goal has none.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. Created by the application
-- role through the migrator. The constraint is dropped before it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is dropping the column (its check goes with it) and deleting version 146
-- from schema_migrations. The files under <workspace>/goals/ may then be removed by hand.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS attachments JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_attachments;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_attachments CHECK (
    jsonb_typeof(attachments) = 'array' AND jsonb_array_length(attachments) <= 10
);
