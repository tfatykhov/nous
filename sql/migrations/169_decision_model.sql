-- Only a turn that selected a model can supply it. Historical and direct API decisions stay NULL.
ALTER TABLE brain.decisions ADD COLUMN IF NOT EXISTS model TEXT;
