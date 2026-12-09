-- 147: a held task is dropped when its member is given new work
--
-- brain.team_tasks.not_started gains one more reason a task has no run: dropped (the brief check stopped it twice, and
-- its member was given another task in the same session before the owner said yes; the owner's request for it is
-- withdrawn and it is never started). Existing rows are unchanged.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched. The check is dropped before
-- it is added, so the file applies twice.
--
-- Rollback, after the code is rolled back, is setting not_started to found_twice on the rows that are dropped (none
-- has a run), putting back the check of 141 (found, found_twice, waiting, blocked), and deleting version 147 from
-- schema_migrations.

ALTER TABLE brain.team_tasks DROP CONSTRAINT IF EXISTS team_tasks_not_started_check;
ALTER TABLE brain.team_tasks ADD CONSTRAINT team_tasks_not_started_check
    CHECK (not_started IN ('found', 'found_twice', 'waiting', 'blocked', 'dropped'));
