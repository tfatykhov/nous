-- 162: the progress of a reply in the owner's chat (F127)
--
-- Optional elapsed time and steps, with fixed labels and redacted reasons only.
-- Older replies and messages without steps keep NULL. No grant to the db_query reader.
-- Rollback: roll back the application, drop column steps from heart.chat_messages
-- and delete version 162 from schema_migrations.

ALTER TABLE heart.chat_messages ADD COLUMN IF NOT EXISTS steps JSONB;
