-- A task always reserves its original cap.
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS extended_to integer;
ALTER TABLE brain.team_tasks ADD COLUMN IF NOT EXISTS extensions integer NOT NULL DEFAULT 0 CHECK (extensions >= 0);

ALTER TABLE brain.goal_journal DROP CONSTRAINT IF EXISTS goal_journal_kind_check;
ALTER TABLE brain.goal_journal ADD CONSTRAINT goal_journal_kind_check CHECK
    (kind IN ('plan', 'progress', 'report', 'question', 'answer', 'owner_note', 'state', 'done_claim', 'extension'));
