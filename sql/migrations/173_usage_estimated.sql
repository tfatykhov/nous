-- Compatible servers can omit token counts, particularly when streaming.
ALTER TABLE nous_system.model_call_log ADD COLUMN IF NOT EXISTS usage_estimated BOOLEAN NOT NULL DEFAULT false;
