-- A member installation must never have peer credentials.
DO '
BEGIN
    IF current_database() <> ''nous_member'' THEN
        ALTER TABLE nous_system.member_sharing ADD COLUMN IF NOT EXISTS paused BOOLEAN NOT NULL DEFAULT FALSE;
        CREATE TABLE IF NOT EXISTS nous_system.peers (
            agent_id TEXT NOT NULL,
            id UUID NOT NULL,
            name TEXT NOT NULL,
            origin TEXT NOT NULL,
            mode TEXT NOT NULL,
            invited BOOLEAN NOT NULL,
            version INTEGER NOT NULL,
            state TEXT NOT NULL,
            incoming BYTEA,
            key_id TEXT,
            nonce BYTEA,
            sealed BYTEA,
            created TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            sent INTEGER NOT NULL,
            received INTEGER NOT NULL,
            retry_at TIMESTAMP WITH TIME ZONE,
            failures INTEGER NOT NULL,
            notice TEXT NOT NULL,
            PRIMARY KEY (agent_id, id)
        );
        CREATE TABLE IF NOT EXISTS nous_system.peer_events (
            agent_id TEXT NOT NULL,
            peer_id UUID NOT NULL,
            id UUID NOT NULL,
            outgoing BOOLEAN NOT NULL,
            seq INTEGER,
            digest BYTEA,
            topic UUID NOT NULL,
            kind TEXT NOT NULL,
            target UUID,
            body TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            created TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            approved BOOLEAN NOT NULL,
            remembered BOOLEAN NOT NULL,
            tokens INTEGER NOT NULL,
            context JSONB NOT NULL,
            PRIMARY KEY (agent_id, peer_id, id),
            FOREIGN KEY(agent_id, peer_id) REFERENCES nous_system.peers (agent_id, id),
            UNIQUE (agent_id, peer_id, outgoing, seq)
        );
        CREATE INDEX IF NOT EXISTS ix_peer_history ON nous_system.peer_events (agent_id, peer_id, created);
    END IF;
END ';
