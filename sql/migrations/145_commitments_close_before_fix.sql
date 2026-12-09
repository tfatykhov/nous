-- 145: close the obligation ledger's rows from before the promise gate's precision fix (F111)
--
-- Every brain.commitments row still open without a turn kind (evidence.turn_kind) was written before the fix: by the gate
-- (stage-1 v2, a 60-minute default deadline, no owner-gated offers, no C-id backing), most of them not promises, or by
-- the commit tool, with no turn kind stored. All of them, the commit tool's included (the owner's decision of
-- 2026-12-08), are closed as superseded with close_reason 'from before the fix', so the watcher's wake-ups start from
-- new rows only. Backed, proposed and closed rows are not touched. No row is deleted.
--
-- Data only: no table, column, index or grant. Writer: the app. scripts/ops/db_roles.sql is not touched. Applied once
-- by the migrator. The turn kind, not a date, marks the old rows: the fixed gate and the commit tool store it, and a
-- row without one is never woken (list_watchable selects interactive turns only), so closing it loses nothing.
--
-- Rollback: none needed for the code (a superseded row is read by nothing but the owner's views). To reopen them, set
-- status back to 'open' where close_reason = 'from before the fix'.

UPDATE brain.commitments
SET status = 'superseded', close_reason = 'from before the fix', closed_at = now(), updated_at = now()
WHERE status = 'open' AND evidence ->> 'turn_kind' IS NULL;
