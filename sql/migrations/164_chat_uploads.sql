-- An upload waits for its message. Roll back by removing pending rows before restoring NOT NULL.
ALTER TABLE heart.chat_files ALTER COLUMN message_id DROP NOT NULL;
