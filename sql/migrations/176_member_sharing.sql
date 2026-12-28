-- The member reads a file and has no sharing records of its own.
DO '
BEGIN
    IF current_database() <> ''nous_member'' THEN
        CREATE TABLE IF NOT EXISTS nous_system.member_sharing (
            agent_id TEXT PRIMARY KEY,
            member_name TEXT NOT NULL DEFAULT '''',
            items JSONB NOT NULL DEFAULT ''[]'',
            pending JSONB NOT NULL DEFAULT ''{}''
        );
    END IF;
END ';
