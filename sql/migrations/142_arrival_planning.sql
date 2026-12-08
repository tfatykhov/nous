-- 142: an arrival of a team's coordinator may not count as a planning round
--
-- brain.intention_arrivals.planning: false for a decision turn in which waiting tasks started by themselves and the
-- coordinator gave out none, so the turn is not one of the session's planning rounds. True for every arrival that
-- exists and for every other.
--
-- Writer and reader: the app only. No grant, and scripts/ops/db_roles.sql is not touched.
--
-- Rollback, after the code is rolled back, is dropping the column and deleting version 142 from schema_migrations.

ALTER TABLE brain.intention_arrivals ADD COLUMN IF NOT EXISTS planning BOOLEAN NOT NULL DEFAULT TRUE;
