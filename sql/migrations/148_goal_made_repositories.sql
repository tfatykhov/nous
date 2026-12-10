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
-- Rollback, in this order. An older application writes no "made" list, and the relay then forwards a listed name to
-- whatever repository has it, also one it refused as existing (made_taken). So, first, turn the Team tab's switch off
-- and each goal's own to no (no new reservation):
--
-- UPDATE brain.goals SET sandbox_make = FALSE WHERE sandbox_make IS DISTINCT FROM FALSE
--
-- Then take every made name off the goals' lists:
--
-- UPDATE brain.goals AS g SET
--     sandbox_repositories = COALESCE((
--         SELECT jsonb_agg(r.item ORDER BY r.n)
--         FROM jsonb_array_elements_text(g.sandbox_repositories) WITH ORDINALITY AS r(item, n)
--         WHERE lower(r.item) NOT IN (SELECT lower(m) FROM jsonb_array_elements_text(g.sandbox_made) AS m)
--     ), '[]'::jsonb),
--     sandbox_merge = COALESCE((
--         SELECT jsonb_agg(r.item ORDER BY r.n)
--         FROM jsonb_array_elements_text(g.sandbox_merge) WITH ORDINALITY AS r(item, n)
--         WHERE lower(r.item) NOT IN (SELECT lower(m) FROM jsonb_array_elements_text(g.sandbox_made) AS m)
--     ), '[]'::jsonb)
-- WHERE g.sandbox_made <> '[]'::jsonb
--
-- Then roll back the application, then the relay, then drop both columns (the check goes with them) and delete version
-- 148 from schema_migrations.

ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_make BOOLEAN;
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS sandbox_made JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE brain.goals DROP CONSTRAINT IF EXISTS chk_goals_sandbox_made;
ALTER TABLE brain.goals ADD CONSTRAINT chk_goals_sandbox_made CHECK (
    CASE WHEN jsonb_typeof(sandbox_made) = 'array' THEN jsonb_array_length(sandbox_made) <= 3 ELSE FALSE END
);
