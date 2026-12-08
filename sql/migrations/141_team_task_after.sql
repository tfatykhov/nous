-- 141: a task of a team's session can wait on earlier tasks of the same session
--
-- brain.team_tasks.after: the numbers of the tasks it waits on, at most four, each an earlier task of its session. Empty
-- for every existing row. not_started gains two reasons a task has no run: waiting (the tasks it waits on are not all
-- done yet, and it starts by itself when they are) and blocked (one of them ended without being done, so it is never
-- started). A waiting task holds its token cap back, a blocked one holds nothing.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. The check is dropped before
-- it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is setting not_started to found on the rows that are waiting or blocked
-- (neither has a run), putting back the check of 127 (not_started in found and found_twice), dropping the column after,
-- and deleting version 141 from schema_migrations.

ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS after INTEGER[] NOT NULL DEFAULT '{}';
ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_not_started_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_not_started_check
    CHECK (not_started IN ('found', 'found_twice', 'waiting', 'blocked'));
