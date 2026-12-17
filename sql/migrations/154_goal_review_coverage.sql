-- 154: what each role run of a team review was shown of the frozen work (the review's reading check)
--
-- A reviewer's approval, and a critic's AGREE with it, count only once that role's runs of the review were shown every
-- frozen text file whole. goal_review_turns.coverage is that record for one role run, written by the harness only:
-- the review, role, run, candidate digest and the frozen files' names and hashes it is bound to, the character ranges
-- read_goal_file served and the model has not yet been sent ("staged"), and those it has been sent intact in a later
-- request ("read"). NULL: nothing recorded, which counts as nothing read.
--
-- Writer and reader: the application only. No grant, and scripts/ops/db_roles.sql is not touched, so the agent's
-- db_query reader cannot read it. The file applies twice (IF NOT EXISTS, and the check is dropped first).
--
-- Rollback: roll back the application and keep the column. Code from before 154 never reads or writes it.

ALTER TABLE brain.goal_review_turns ADD COLUMN IF NOT EXISTS coverage JSONB;
ALTER TABLE brain.goal_review_turns DROP CONSTRAINT IF EXISTS goal_review_turns_coverage_check;
ALTER TABLE brain.goal_review_turns ADD CONSTRAINT goal_review_turns_coverage_check
    CHECK (coverage IS NULL OR jsonb_typeof(coverage) = 'object');
