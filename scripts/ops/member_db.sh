#!/usr/bin/env bash
# Run on the Docker host with the database container explicitly named.
set -euo pipefail
cd "$(dirname "$0")/../.."
action=${1:?expected init, finish or check}
db=${2:?name the PostgreSQL container}
admin() {
    docker exec -i "$db" psql -Xq -v ON_ERROR_STOP=1 -U nous_admin -d "$1"
}

case "$action" in
init)
    # Never repurpose an existing role/database. The login stays disabled until the seed commits.
    [[ ${MEMBER_DB_PASSWORD:-} =~ ^[a-f0-9]{48}$ ]] || {
        echo 'Set MEMBER_DB_PASSWORD from openssl rand -hex 24' >&2
        exit 1
    }
    docker exec -i -e MEMBER_DB_PASSWORD "$db" psql -Xq -v ON_ERROR_STOP=1 -U nous_admin -d nous <<'SQL'
DO $$
BEGIN
    IF EXISTS (SELECT FROM pg_database WHERE datname = 'nous_member')
       OR EXISTS (SELECT FROM pg_roles WHERE rolname = 'nous_member_app')
       OR (SELECT count(*) FROM pg_roles WHERE rolname IN ('nous_app','nous_reader','nous_scorer')
           AND rolcanlogin AND NOT rolsuper AND NOT rolcreaterole) <> 3
       OR (SELECT rolcanlogin FROM pg_roles WHERE oid = 10)
    THEN RAISE EXCEPTION 'Expected hardened owner roles and an unused member database and login';
    END IF;
END $$;
CREATE ROLE nous_member_app NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE DATABASE nous_member WITH TEMPLATE template0 OWNER nous_admin ALLOW_CONNECTIONS false;
BEGIN;
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC, nous_member_app', datname)
FROM pg_database WHERE NOT datistemplate AND datname <> 'nous_member' \gexec
GRANT CONNECT ON DATABASE nous TO nous_app, nous_reader, nous_scorer;
REVOKE ALL ON DATABASE nous_member FROM PUBLIC, nous_app, nous_reader, nous_scorer;
GRANT CONNECT, TEMP, CREATE ON DATABASE nous_member TO nous_member_app;
ALTER DATABASE nous_member ALLOW_CONNECTIONS true;
SET LOCAL password_encryption = 'scram-sha-256';
\getenv pw MEMBER_DB_PASSWORD
ALTER ROLE nous_member_app PASSWORD :'pw';
COMMIT;
SQL
    {
        echo 'BEGIN; SET LOCAL search_path = public; CREATE EXTENSION vector; CREATE EXTENSION pg_trgm;'
        echo 'REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT CREATE ON SCHEMA public TO nous_member_app;'
        echo 'SET LOCAL ROLE nous_member_app;'
        cat sql/init.sql
        echo
        cat sql/seed.sql
        echo
        echo 'RESET ROLE; ALTER ROLE nous_member_app LOGIN; COMMIT;'
    } | admin nous_member
    echo 'Start only the member API. After it is healthy, run finish.'
    exit 0
    ;;
finish)
    # Migration 023 replaces a public function. End the one-time schema grant only after first boot.
    admin nous_member <<'SQL'
BEGIN;
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM nous_system.schema_migrations WHERE version = '023')
       OR NOT EXISTS (SELECT FROM nous_system.agents WHERE id = 'nous-default' AND is_initiated)
    THEN RAISE EXCEPTION 'Wait for member API startup'; END IF;
END $$;
REVOKE CREATE ON SCHEMA public FROM PUBLIC, nous_member_app;
ALTER FUNCTION public.update_timestamp() OWNER TO nous_admin;
ALTER FUNCTION public.immutable_array_to_string(text[],text) OWNER TO nous_admin;
COMMIT;
SQL
    ;;
check) ;;
*) echo 'Expected init, finish or check' >&2; exit 1 ;;
esac

admin nous_member <<'SQL'
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'nous_member_app' AND rolcanlogin
                   AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls))
       OR EXISTS (SELECT FROM pg_auth_members WHERE member = 'nous_member_app'::regrole
                  OR roleid = 'nous_member_app'::regrole)
       OR has_schema_privilege('nous_member_app', 'public', 'CREATE')
       OR EXISTS (SELECT FROM pg_database WHERE NOT datistemplate
                  AND (has_database_privilege(0::oid, oid, 'CONNECT')
                       OR has_database_privilege('nous_member_app', oid, 'CONNECT') <> (datname = 'nous_member')))
    THEN RAISE EXCEPTION 'Check member privileges and non-template database grants'; END IF;
END $$;
SQL
# Require successful local controls and the specific cross-database refusal, never just a failed connection.
for role in nous_app nous_reader nous_scorer nous_member_app; do
    own=nous
    other=nous_member
    if [[ $role == nous_member_app ]]; then own=nous_member; other=nous; fi
    docker exec "$db" psql -Xqw -U "$role" -d "$own" -c 'SELECT 1' >/dev/null
    if refusal=$(docker exec "$db" psql -Xqw -U "$role" -d "$other" -c 'SELECT 1' 2>&1) ||
       [[ $refusal != *'permission denied for database'* ]]; then
        echo "Could not confirm CONNECT denial for $role on $other" >&2
        exit 1
    fi
done
echo 'Member permissions verified. Four positive and four negative login checks passed.'
