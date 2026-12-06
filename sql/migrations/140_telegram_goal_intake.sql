ALTER TABLE brain.goals ADD COLUMN IF NOT EXISTS telegram_message_id bigint;
CREATE UNIQUE INDEX IF NOT EXISTS goals_telegram_receipt
    ON brain.goals (agent_id, origin_channel, telegram_message_id) WHERE telegram_message_id IS NOT NULL;
