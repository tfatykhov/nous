-- Media checks are committed with the acknowledged Telegram message.
ALTER TABLE brain.telegram_deliveries ADD COLUMN IF NOT EXISTS media_evidence jsonb
    CHECK (media_evidence IS NULL OR (state = 'sent' AND jsonb_typeof(media_evidence) = 'object'));
