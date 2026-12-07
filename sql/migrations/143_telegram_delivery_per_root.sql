-- A goal that runs every day keeps one receipt per session root (one per day), so a later day can deliver too.
-- Rows already stored keep their keys: each goal had one row, so each (goal, root) pair is unique.
ALTER TABLE brain.telegram_deliveries DROP CONSTRAINT IF EXISTS telegram_deliveries_pkey;
ALTER TABLE brain.telegram_deliveries ADD PRIMARY KEY (goal_id, producer_root_id);
-- A closed day's receipts are used: none finishes the goal later, even when it no longer runs every day.
ALTER TABLE brain.telegram_deliveries ADD COLUMN IF NOT EXISTS day_closed boolean NOT NULL DEFAULT false;
