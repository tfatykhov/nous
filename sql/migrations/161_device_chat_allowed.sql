-- 161: the owner's permission for a paired phone to use the owner's chat (F127)
--
-- nous_system.a2ui_devices.chat_allowed: whether the owner has allowed this device to read and write the owner's chat
-- (nous/api/owner_chat.py). Off for every device, those paired already included: pairing never sets it. The owner's
-- or the login proxy's secret sets it, with PUT /a2ui/devices/{id}/chat. A device paired again is a new row and
-- starts with the default.
--
-- A constant default, so Postgres adds the column without rewriting the table. Every statement is IF NOT EXISTS,
-- so the file applies twice. No grant: scripts/ops/db_roles.sql is not touched.
--
-- Rollback: roll back the application (an older one never names the column, so its inserts take the default), then
-- ALTER TABLE nous_system.a2ui_devices DROP COLUMN chat_allowed and delete version 161 from schema_migrations.

ALTER TABLE nous_system.a2ui_devices ADD COLUMN IF NOT EXISTS chat_allowed BOOLEAN NOT NULL DEFAULT false;
