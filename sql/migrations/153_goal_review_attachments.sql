-- 153: the goal's attached files are part of what the team review judges against (fix B of
-- docs/plans/2026-12-17-team-review-depth-spec.md, decision 62f7b19f)
--
-- ready_for_review now also freezes each file the owner attached to the goal (brain.goals.attachments, migration 146)
-- into the review's own folder, as ATTACHMENTS/<id>.<ext>, and the review's request binds each one's id, name, type,
-- size, path, sha256 and whether a role reads it as text. The frozen copy is one more goal_review_items row, of the
-- new role attachment. The role check of migration 150 is dropped and added again with attachment, keeping
-- deliverable, report and source, so every row already there stays valid. The migrator applies the file in one
-- transaction, so no moment has the table without its check. Adding the check scans the table under a brief
-- exclusive lock: it holds one row per frozen file of a review, so the scan is short.
--
-- Writer and reader: the application only. No grant, and scripts/ops/db_roles.sql is not touched. The file applies
-- twice (it drops what it adds first).
--
-- Rollback: roll back the application and keep the schema. Code from before 153 writes no attachment row and never
-- reads one. Putting 150's check back would mean deleting those rows first.

ALTER TABLE brain.goal_review_items DROP CONSTRAINT IF EXISTS goal_review_items_role_check;
ALTER TABLE brain.goal_review_items ADD CONSTRAINT goal_review_items_role_check
    CHECK (role IN ('deliverable', 'report', 'source', 'attachment'));
