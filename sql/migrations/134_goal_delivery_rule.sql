-- Existing goals use manual delivery and completion.
ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS delivery_rule JSONB
    CHECK (delivery_rule IS NULL OR (team AND jsonb_typeof(delivery_rule) = 'object'));
