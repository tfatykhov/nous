-- 126: what a workflow step's worker may be given (F123 worker options).
-- The persona and the only tools a subtask node asked for, as one object. Null for a
-- node with none, so every node that exists keeps running as it does. The tools column
-- is not changed. No default, no backfill and no index. Plain statement, no DO block.
ALTER TABLE nous_system.dag_nodes
    ADD COLUMN IF NOT EXISTS worker_options JSONB;
