"""scripts/ops/db_roles.sql and verify_db_roles.sql: static checks that need no database.

The behaviour of the scripts is checked by the "DB roles" CI job, which runs them against Postgres.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from nous.observability.task_score_job import HEARTBEAT_TABLE, SCORE_TABLE, SOURCE_TABLES

OPS = Path(__file__).resolve().parents[1] / "scripts" / "ops"
ROLES = (OPS / "db_roles.sql").read_text(encoding="utf-8")
VERIFY = (OPS / "verify_db_roles.sql").read_text(encoding="utf-8")
ROLLBACK = (OPS / "db_roles_rollback.sql").read_text(encoding="utf-8")


def _statements(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_the_scorer_is_granted_exactly_the_tables_the_job_reads():
    block = ROLES.split("-- source tables begin", 1)[1].split("-- source tables end", 1)[0]
    granted = re.findall(r"^GRANT SELECT ON (\S+) TO nous_scorer;$", block, re.M)
    assert sorted(granted) == sorted(SOURCE_TABLES)
    assert len(granted) == len(set(granted))
    assert f"GRANT SELECT, INSERT, UPDATE ON {SCORE_TABLE} TO nous_scorer;" in ROLES
    assert f"GRANT SELECT, INSERT, UPDATE ON {HEARTBEAT_TABLE} TO nous_scorer;" in ROLES


def test_verify_expects_the_scorer_to_read_as_many_tables_as_the_job_reads():
    counts = re.findall(r"has_table_privilege\(''nous_scorer'', c\.oid, ''SELECT''\)\) = (\d+)", VERIFY)
    assert counts == [str(len(SOURCE_TABLES))]


def test_nothing_else_is_granted_to_the_scorer():
    grants = re.findall(r"^GRANT .* TO [^;]*nous_scorer[^;]*;$", _statements(ROLES), re.M)
    allowed = {f"GRANT SELECT ON {t} TO nous_scorer;" for t in SOURCE_TABLES} | {
        f"GRANT SELECT, INSERT, UPDATE ON {SCORE_TABLE} TO nous_scorer;",
        f"GRANT SELECT, INSERT, UPDATE ON {HEARTBEAT_TABLE} TO nous_scorer;",
        "GRANT USAGE ON SCHEMA scoring TO nous_app, nous_scorer;",
        "GRANT USAGE ON SCHEMA brain, heart, nous_system TO nous_scorer;",
        'GRANT CONNECT ON DATABASE :"dbname" TO nous_scorer;',
    }
    assert set(grants) <= allowed, set(grants) - allowed


def test_no_password_is_written_in_a_script():
    assert not re.search(r"PASSWORD\s+'", _statements(ROLES), re.I)
    assert "PASSWORD :'app_password'" in ROLES and "PASSWORD :'scorer_password'" in ROLES


def test_the_run_is_one_transaction_and_the_lock_out_comes_after_every_grant():
    body = _statements(ROLES)
    assert body.index("BEGIN;") < body.index("GRANT") and body.rstrip().splitlines()[-1].startswith("\\echo")
    assert "COMMIT;" in body
    lockout = body.index('ALTER ROLE :"bootstrap" NOLOGIN PASSWORD NULL;')
    assert lockout > body.rindex("GRANT ")
    assert lockout > body.index("ALTER DATABASE")


def test_verify_never_commits():
    body = _statements(VERIFY)
    assert body.count("ROLLBACK;") == 1 and "COMMIT" not in body


def test_the_logins_that_can_create_or_read_widely_do_not_resolve_names_through_a_schema_named_after_them():
    assert "ALTER ROLE nous_admin SET search_path = pg_catalog, public;" in ROLES
    assert "ALTER ROLE nous_scorer SET search_path = pg_catalog, scoring;" in ROLES
    assert "pg_hba_file_rules" in VERIFY and "the database holds only the schemas" in VERIFY


def test_verify_fails_when_pg_hba_conf_has_a_line_the_server_cannot_parse():
    # the reload then fails and the server keeps rules that pg_hba_file_rules does not show
    assert "'SELECT NOT EXISTS (SELECT 1 FROM pg_hba_file_rules WHERE error IS NOT NULL)', 'true'" in VERIFY


def test_every_pg_hba_network_line_is_judged_whatever_users_it_names():
    # a user selector such as /^nous_admin$ or +group would slip past a filter on user_name
    label = "('pg_hba: every network line beyond loopback uses scram-sha-256 or reject', 'nous_admin',"
    assert label in VERIFY
    check = VERIFY.split(label, 1)[1].split("\n        ('", 1)[0]
    assert "user_name" not in check, check


def test_the_script_refuses_to_run_while_pg_hba_lets_a_network_login_in_without_scram():
    # nous_admin has no password and the run commits before verify runs: the network refusal comes before nous_admin
    # is set up, then the script logs in as nous_admin, and only then locks the bootstrap role
    order = [
        ROLES.index("RAISE EXCEPTION 'db_roles.sql: pg_hba.conf has a line that does not parse"),
        ROLES.index("CREATE ROLE nous_admin"),
        ROLES.index("ALTER ROLE nous_admin WITH SUPERUSER LOGIN PASSWORD NULL;"),
        ROLES.index("\\connect - nous_admin"),
        ROLES.index("\nBEGIN;\n"),
        ROLES.index('ALTER ROLE :"bootstrap" NOLOGIN PASSWORD NULL;'),
    ]
    assert order == sorted(order), order
    begin = order[4]
    # the view drops the quoting of selectors, so local access is proven by the login, not predicted
    assert "admin_local_ok" not in ROLES
    assert _statements(ROLES).count("\\connect") == 1
    # pg_hba_file_rules reads the file on disk: the server is made to enforce it before it is checked
    assert ROLES.index("pg_reload_conf()") < ROLES.index("FROM pg_hba_file_rules")
    # loopback only with a host-length netmask: "127.0.0.1 0.0.0.0" has address 127.0.0.1 and matches every client;
    # and only the numeric addresses: a host name such as localhost is matched by reverse and forward DNS
    loopback = (
        "((r.address = '127.0.0.1' AND r.netmask = '255.255.255.255')"
        " OR (r.address = '::1' AND r.netmask = 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'))"
    )
    assert "'localhost'" not in ROLES and "''localhost''" not in VERIFY
    verify_sql = VERIFY.replace("''", "'")
    assert "r.address IN (" not in ROLES and "r.address IN (" not in verify_sql
    # the trust/md5/password check, the network check and the password-path check
    assert verify_sql.count(f"NOT {loopback}") == 3
    # the services log in over the network: a run needs at least one password path there
    path_refusal = ROLES.index("RAISE EXCEPTION 'db_roles.sql: pg_hba.conf has no network line that accepts a password")
    assert path_refusal < ROLES.index("CREATE ROLE nous_admin")
    # the same conditions as verify's pg_hba checks (whose SQL sits in a string, with its quotes doubled)
    for condition in (
        "FROM pg_hba_file_rules WHERE error IS NOT NULL",
        f"r.error IS NULL AND r.type <> 'local' AND NOT {loopback}"
        " AND r.auth_method NOT IN ('scram-sha-256', 'reject')",
        f"r.error IS NULL AND r.type <> 'local' AND NOT {loopback} AND r.auth_method = 'scram-sha-256'",
    ):
        assert condition in ROLES[:begin], condition
        assert condition in verify_sql, condition
    # verify runs as nous_admin through docker exec, which is itself the proof of local access
    assert "r.type = 'local'" not in verify_sql
    assert "through the local socket" not in VERIFY.split("$verify$", 1)[1]


def test_public_cannot_execute_application_functions_now_or_later():
    # PUBLIC's default EXECUTE would let the scorer, which has USAGE on these schemas, run them
    assert "REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA brain, heart, nous_system FROM PUBLIC;" in ROLES
    # ALL FUNCTIONS leaves procedures out; ALL ROUTINES covers both
    assert "ON ALL FUNCTIONS IN SCHEMA" not in ROLES
    # global: a per-schema REVOKE of the built-in default changes nothing
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE nous_app REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;" in ROLES
    # a function nous_admin creates in scoring later gets PUBLIC EXECUTE until db_roles.sql runs again: verify sees it
    label = (
        "no function in brain, heart, nous_system or scoring is executable by the scorer,"
        " and none in scoring by the application role"
    )
    assert f"('{label}', 'nous_admin'," in VERIFY
    check = VERIFY.split(label, 1)[1].split("\n        ('", 1)[0].replace("''", "'")
    assert "n.nspname IN ('brain', 'heart', 'nous_system', 'scoring')" in check, check
    assert "has_function_privilege('nous_app', p.oid, 'EXECUTE')" in check, check
    assert "('functions the application role creates are not executable by PUBLIC by default', 'nous_admin'," in VERIFY


def test_column_privileges_are_revoked_before_the_grants_and_verified():
    # pg_attribute.attacl is separate from the table's ACL: a column grant to PUBLIC in the application schemas,
    # where the table-level revokes name only the scorer, would survive them
    first_grant = ROLES.index("GRANT USAGE ON SCHEMA scoring")
    for revoke in (
        "REVOKE ALL (%I) ON %s FROM PUBLIC, nous_app, nous_scorer, nous_reader CASCADE",
        "REVOKE ALL (%I) ON %s FROM PUBLIC, nous_scorer, nous_reader CASCADE",
    ):
        assert -1 < ROLES.find(revoke) < first_grant, revoke
    assert "('no column-level privilege reaches past the table-level grants', 'nous_admin'," in VERIFY


def test_a_refused_reload_stops_the_run():
    reload = ROLES.index("IF NOT pg_reload_conf() THEN")
    refusal = ROLES.index("RAISE EXCEPTION 'db_roles.sql: the server did not accept the configuration reload")
    assert reload < refusal < ROLES.index("FROM pg_hba_file_rules")


@pytest.mark.parametrize(
    ("script", "name"), [(ROLES, "db_roles.sql"), (VERIFY, "verify_db_roles")], ids=["db_roles", "verify"]
)
def test_the_run_waits_until_this_session_has_reloaded_the_configuration(script, name):
    # pg_reload_conf() only signals; this session takes the new configuration at the start of a later top-level
    # command, and pg_conf_load_time() then advances. Both scripts reload before they read pg_hba_file_rules, so
    # the rules they audit are the ones the server enforces.
    t0 = script.index("SELECT pg_conf_load_time() AS conf_t0 \\gset")
    reload = script.index("IF NOT pg_reload_conf() THEN")
    block = script[reload : script.index("END $$;", reload)]
    assert "pg_sleep" not in block, block
    assert f"RAISE EXCEPTION '{name}: the server did not accept the configuration reload" in block, block
    check = "SELECT pg_conf_load_time() > :'conf_t0'::timestamptz AS conf_reloaded \\gset"
    first = script.index(check)
    second = script.index(check, first + 1)
    refusal = script.index(f"RAISE EXCEPTION '{name}: the server has not finished reloading its configuration")
    assert t0 < reload < first < second < refusal < script.index("FROM pg_hba_file_rules")


def test_the_rollback_stores_a_scram_verifier():
    assert "SET password_encryption = 'scram-sha-256';\nALTER ROLE :\"bootstrap\" LOGIN PASSWORD" in ROLLBACK


def test_the_policy_check_looks_only_at_relations_the_scorer_reads():
    sql = VERIFY.replace("''", "'")
    assert "NOT EXISTS (SELECT 1 FROM pg_policy)" not in sql
    scoped = "NOT EXISTS (SELECT 1 FROM pg_policy p WHERE has_table_privilege('nous_scorer', p.polrelid, 'SELECT'))"
    assert scoped in sql


def test_the_service_roles_store_scram_verifiers_and_a_run_requires_them():
    # with password_encryption = md5 a new password would be an MD5 verifier, which the scram-only pg_hba rejects
    begin = ROLES.index("\nBEGIN;\n")
    scram = ROLES.index("SET LOCAL password_encryption = 'scram-sha-256';")
    assert begin < scram < ROLES.index("PASSWORD :'app_password'") < ROLES.index("PASSWORD :'scorer_password'")
    for refusal in (
        "RAISE EXCEPTION 'db_roles.sql: nous_app''s stored password is not a SCRAM verifier",
        "RAISE EXCEPTION 'db_roles.sql: nous_scorer''s stored password is not a SCRAM verifier",
    ):
        assert -1 < ROLES.find(refusal) < begin, refusal
    assert "RAISE EXCEPTION 'password is not a SCRAM verifier: %'" in ROLES[ROLES.index("DO $post$") :]
    assert "('both service roles store a SCRAM verifier', 'nous_admin'," in VERIFY


def test_inherited_login_restrictions_and_settings_are_reset_before_the_scorer_pins():
    # a connection limit, an expiry or a setting such as default_transaction_read_only left on a service role
    # would stop it after the lock-out
    for role in ("nous_app", "nous_scorer"):
        assert f"ALTER ROLE {role} CONNECTION LIMIT -1 VALID UNTIL 'infinity';" in ROLES, role
    reset = ROLES.index("ALTER ROLE nous_scorer RESET ALL;")
    assert "ALTER ROLE nous_app RESET ALL;" in ROLES
    assert "IN DATABASE %I RESET ALL" in ROLES  # per-database settings of the two roles
    assert reset < ROLES.index("ALTER ROLE nous_scorer SET search_path") < ROLES.index("ALTER ROLE nous_scorer SET row")
    assert "RAISE EXCEPTION 'login restriction or setting left on: %'" in ROLES[ROLES.index("DO $post$") :]
    label = "the service roles have no connection limit, expiry or setting but the scorer pins"
    assert f"('{label}', 'nous_admin'," in VERIFY


def test_nobody_but_the_administrator_creates_in_public():
    # clusters initialised with the pre-15 defaults let PUBLIC create in schema public
    begin = ROLES.index("\nBEGIN;\n")
    assert begin < ROLES.find("REVOKE CREATE ON SCHEMA public FROM PUBLIC, nous_app, nous_scorer CASCADE;")
    # verify: the application's probe and the scorer's privilege check, both of which count PUBLIC's grants
    assert "('app cannot write to public', 'nous_app', 'CREATE TABLE public.zz (i int)', 'error', NULL)" in VERIFY
    assert "NOT has_schema_privilege(''nous_scorer'', ''public'', ''CREATE'')" in VERIFY


def test_the_application_relations_grant_nothing_to_public_now_or_by_default():
    # the scorer reaches whatever PUBLIC may: a re-run takes back PUBLIC's grants and the defaults that would hand
    # new tables or sequences to PUBLIC or the scorer, before the scorer's own grants
    first_scorer_grant = ROLES.index("GRANT USAGE ON SCHEMA brain, heart, nous_system TO nous_scorer;")
    for revoke in (
        "REVOKE ALL ON ALL TABLES IN SCHEMA brain, heart, nous_system FROM PUBLIC CASCADE;",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA brain, heart, nous_system FROM PUBLIC CASCADE;",
        "ALTER DEFAULT PRIVILEGES FOR ROLE nous_app %s REVOKE ALL ON %s FROM %s",
    ):
        assert -1 < ROLES.find(revoke) < first_scorer_grant, revoke
    label = "the application''s tables and sequences grant nothing to PUBLIC, now or by default"
    assert f"('{label}', 'nous_admin'," in VERIFY


def test_only_the_owner_creates_in_the_application_schemas():
    # CREATE once granted to PUBLIC or the scorer survives the ownership change and the scorer's USAGE grant
    revoke = ROLES.find("REVOKE CREATE ON SCHEMA brain, heart, nous_system FROM PUBLIC, nous_scorer CASCADE;")
    assert -1 < revoke < ROLES.index("GRANT USAGE ON SCHEMA brain, heart, nous_system TO nous_scorer;")
    for schema in ("brain", "heart", "nous_system"):
        assert f"NOT has_schema_privilege(''nous_scorer'', ''{schema}'', ''CREATE'')" in VERIFY, schema
    public_create = "('PUBLIC holds no CREATE on brain, heart, nous_system, scoring or public', 'nous_admin',"
    assert public_create in VERIFY


def test_verify_checks_that_the_outcome_constraint_admits_every_outcome_the_scorer_writes():
    from nous.observability.task_scoring import OUTCOMES

    assert "done_checked" in OUTCOMES
    check = next(line for line in VERIFY.splitlines() if "ck_task_scores_outcome" in line)
    assert "pg_get_constraintdef" in check and "done_checked" in check
    # the script that repairs it checks the same constraint by the same name
    assert "ck_task_scores_outcome" in ROLES and "'done_checked'" in ROLES


# -- nous_reader: the read-only login of the db_query tool ---------------------------------------------------------

# The tables the reader may read (the db_query spec's list). A drift guard on the script's block only: what the
# role can actually read is proven by tests/test_db_query_live.py against the live role.
READER_TABLES = {
    "brain.intentions",
    "brain.intention_arrivals",
    "brain.intention_proposals",
    "brain.decisions",
    "heart.subtasks",
    "heart.schedules",
    "heart.facts",
    "heart.episodes",
    "nous_system.execution_dags",
    "nous_system.dag_nodes",
    "nous_system.dag_edges",
    "nous_system.dynamic_checks",
    "nous_system.execution_ledger",
    "nous_system.events",
    "nous_system.memory_write_health_daily",
    "nous_system.tool_call_log",
    "nous_system.agent_turn_log",
    "nous_system.model_call_log",
    "nous_system.model_call_attempt",
    "brain.commitments",
    "heart.censors",
    "heart.outcome_signals",
    "heart.procedures",
}
# The column names db_roles.sql refuses to grant unless excluded; tests/test_db_query_live.py uses the same rule.
CREDENTIAL_NAME = (
    r"(^|_)(token|secret|password|passwd|credential|credentials)(_|$)|(api|private|secret|access|auth)_?key|fcm"
)


def _reader_rows() -> dict[str, set[str]]:
    block = ROLES.split("-- reader tables begin", 1)[1].split("-- reader tables end", 1)[0]
    rows = re.findall(r"^\s*\('([a-z_]+\.[a-z_]+)', ARRAY\[([^\]]*)\](?:::text\[\])?\),?$", block, re.M)
    assert len(rows) == len([line for line in block.splitlines() if line.strip()]), block  # one row per line
    names = [name for name, _ in rows]
    assert len(names) == len(set(names)), names
    return {name: set(re.findall(r"'([a-z_]+)'", excluded)) for name, excluded in rows}


def test_the_reader_block_names_the_specs_tables():
    rows = _reader_rows()
    assert set(rows) == READER_TABLES
    assert not any(name.startswith("scoring.") or "a2ui" in name for name in rows)


def test_the_reader_gets_every_column_of_a_workflow_node():
    """worker_options (migration 126) is read like the rest: the grant names columns, so it is readable once this script
    has run again after the migration."""
    assert _reader_rows()["nous_system.dag_nodes"] == set()


def test_the_reader_does_not_get_episode_transcripts_or_lease_tokens():
    rows = _reader_rows()
    assert {
        "detail",
        "transcript",
        "structured_summary",
        "encoded_censors",
        "participants",
        "user_display_name",
        "user_id",
    } <= rows["heart.episodes"]
    for table in ("brain.intentions", "brain.intention_arrivals", "brain.intention_proposals"):
        assert "claim_token" in rows[table], table


def test_the_reader_gets_no_promise_text_rule_pattern_or_evidence():
    rows = _reader_rows()
    assert rows["brain.commitments"] == {
        "promise_text",
        "what",
        "trigger_spec",
        "action_spec",
        "evidence",
        "close_reason",
    }
    assert rows["heart.censors"] == {"trigger_pattern", "trigger_action", "action_instruction", "unblock_pattern"}
    assert rows["heart.outcome_signals"] == {"evidence", "self_improvement_scores"}
    assert rows["heart.procedures"] == {"encoded_censors"}


def test_the_reader_grant_generator_excludes_vectors_and_refuses_credential_names_and_non_tables():
    block = ROLES.split("DO $reader$", 1)[1].split("$reader$;", 1)[0]
    # by the type's name, not regtype text, which depends on the session's search_path
    assert "typname NOT IN ('vector', 'halfvec', 'sparsevec', 'tsvector')" in block
    assert "::regtype" not in block
    # a view runs with its owner's privileges, so only plain tables are granted
    assert "kind NOT IN ('r', 'p')" in block and "is not a plain table" in block
    # the same credential-name rule the live test checks: the script fails closed on a new such column
    assert CREDENTIAL_NAME in block
    assert "looks like a credential; add it to the exclusion list or rename it" in block
    assert "does not exist" in block and "GRANT SELECT (%s) ON %I.%I TO nous_reader" in block


def test_nothing_but_select_is_granted_to_the_reader():
    grants = {g.strip() for g in re.findall(r"GRANT\b[^;']*", _statements(ROLES)) if "nous_reader" in g}
    assert grants == {
        "GRANT SELECT (%s) ON %I.%I TO nous_reader",
        "GRANT USAGE ON SCHEMA brain, heart, nous_system TO nous_reader",
        'GRANT CONNECT ON DATABASE :"dbname" TO nous_reader',
    }, grants
    # every privilege the reader may hold from an earlier run is taken back before the grants
    first = ROLES.index("GRANT USAGE ON SCHEMA brain, heart, nous_system TO nous_reader;")
    for revoke in (
        "REVOKE ALL ON ALL TABLES IN SCHEMA brain, heart, nous_system, public FROM nous_reader CASCADE;",
        "REVOKE ALL ON ALL SEQUENCES IN SCHEMA brain, heart, nous_system, public FROM nous_reader CASCADE;",
        "REVOKE ALL ON ALL ROUTINES IN SCHEMA brain, heart, nous_system FROM nous_reader CASCADE;",
        "REVOKE ALL ON SCHEMA brain, heart, nous_system, public FROM nous_reader CASCADE;",
        "REVOKE ALL ON SCHEMA scoring FROM PUBLIC, nous_app, nous_scorer, nous_reader CASCADE;",
        "REVOKE ALL ON ALL TABLES IN SCHEMA scoring FROM PUBLIC, nous_app, nous_scorer, nous_reader CASCADE;",
    ):
        assert -1 < ROLES.find(revoke) < first, revoke
    assert ROLES.index("DO $reader$") > first


def test_the_reader_password_is_read_like_the_others():
    assert "\\set reader_password `printenv NOUS_READER_DB_PASSWORD`" in ROLES
    assert "PASSWORD :'reader_password'" in ROLES
    assert not re.search(r"PASSWORD\s+'", _statements(ROLES), re.I)
    begin = ROLES.index("\nBEGIN;\n")
    for refusal in (
        "RAISE EXCEPTION 'db_roles.sql: NOUS_READER_DB_PASSWORD must be letters and digits only",
        "RAISE EXCEPTION 'db_roles.sql: set NOUS_READER_DB_PASSWORD for the first run'",
        "RAISE EXCEPTION 'db_roles.sql: nous_reader''s stored password is not a SCRAM verifier",
    ):
        assert -1 < ROLES.find(refusal) < begin, refusal
    assert ROLES.index("SET LOCAL password_encryption = 'scram-sha-256';") < ROLES.index("PASSWORD :'reader_password'")


def test_the_reader_is_pinned_read_only_and_bounded():
    for line in (
        "ALTER ROLE nous_reader WITH NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS LOGIN;",
        "ALTER ROLE nous_reader CONNECTION LIMIT 6 VALID UNTIL 'infinity';",
        "ALTER ROLE nous_reader RESET ALL;",
        "ALTER ROLE nous_reader SET search_path = pg_catalog, brain, heart, nous_system;",
        "ALTER ROLE nous_reader SET row_security = off;",
        "ALTER ROLE nous_reader SET default_transaction_read_only = on;",
        "ALTER ROLE nous_reader SET statement_timeout = '5s';",
        "ALTER ROLE nous_reader SET lock_timeout = '2s';",
        "ALTER ROLE nous_reader SET idle_in_transaction_session_timeout = '15s';",
        "ALTER ROLE nous_reader SET temp_file_limit = '256MB';",
    ):
        assert line in ROLES, line
    assert ROLES.index("ALTER ROLE nous_reader RESET ALL;") < ROLES.index("ALTER ROLE nous_reader SET search_path")
    # the database: connect only, no TEMP or CREATE
    assert 'REVOKE ALL ON DATABASE :"dbname" FROM PUBLIC, nous_app, nous_scorer, nous_reader CASCADE;' in ROLES
    # the postconditions name the reader
    post = ROLES[ROLES.index("DO $post$") :]
    assert "'nous_reader'" in post and "reader holds a privilege on scoring" in post


READER_VERIFY_LABELS = (
    "reader cannot read scoring.task_scores",
    "reader reads an allowed table",
    "reader reads the memory write-health rollup",
    "reader reads the tool-call records",
    "reader reads the turn numbers",
    "reader reads the frame scalars",
    "reader cannot read a turn's reply",
    "reader cannot read a turn's trigger",
    "reader cannot read the critic record",
    "reader reads the model-call records",
    "reader reads the model-call attempts",
    "reader cannot read model providers",
    "reader cannot read model route events",
    "reader cannot read an embedding",
    "reader cannot read staged vectors",
    "reader cannot read search settings",
    "reader cannot read browser setup",
    "reader cannot read a push token",
    "reader cannot read a device digest",
    "reader cannot read the autonomy settings",
    "reader cannot read the autonomy record",
    "reader cannot read the tool guard",
    "reader cannot read the goal tool grants",
    "reader cannot read the pending resolutions",
    "reader cannot read the judge verdicts",
    "reader cannot read the second judge settings",
    "reader cannot read the tool-loading records",
    "reader cannot read the team tasks",
    "reader cannot read the team messages",
    "reader cannot read the team checks",
    "reader cannot read the team task keeps",
    "reader cannot read the review cycles",
    "reader cannot read the reviews",
    "reader cannot read the review items",
    "reader cannot read the review observations",
    "reader cannot read the review dispatches",
    "reader cannot read the review turns",
    "reader cannot read the chat messages",
    "reader cannot read the chat files",
    "reader cannot read owner updates",
    "reader reads the commitment states",
    "reader cannot read what was promised",
    "reader cannot read a stop rule's pattern",
    "reader cannot INSERT",
    "reader cannot read a server file",
    "reader cannot run a program",
    "reader holds SELECT on columns of exactly 23 tables and nothing else",
    "reader reads no vector, tsvector or credential-named column",
    "reader reads nothing in public",
    "the reader's relations are plain tables without row policies",
    "reader is not a member of any role and no role is a member of it",
    "reader has no elevated attribute, a SCRAM verifier and a connection limit of 6",
    "reader settings are pinned",
    "reader has no CREATE or TEMP on the database or any schema",
    "reader has nothing on scoring",
    "no extension or foreign server can open a connection",
)


def test_verify_has_reader_checks():
    for label in READER_VERIFY_LABELS:
        assert "('" + label.replace("'", "''") + "', " in VERIFY, label
    # verify runs as a superuser with SET LOCAL ROLE: SET ROLE back, the login defaults and READ ONLY cannot be
    # observed there, so those proofs belong to the login tests and verify must not claim them
    reader_rows = _statements(VERIFY.split("-- nous_reader", 1)[1].split("-- catalog state", 1)[0])
    assert reader_rows.count("'nous_reader', ") >= 7, reader_rows
    assert "SET ROLE" not in reader_rows and "SESSION AUTHORIZATION" not in reader_rows
    assert "tests/test_db_query_live.py" in VERIFY


def test_verify_counts_23_tables():
    # verify's count is the reader block's: a table added to one and not the other fails here, not in the CI job
    assert len(_reader_rows()) == len(READER_TABLES) == 23
    assert "('reader holds SELECT on columns of exactly 23 tables and nothing else', " in VERIFY
    # counted with column privileges (a column grant gives no table-level SELECT)
    assert "has_any_column_privilege(''nous_reader'', c.oid, ''SELECT'')) = 23" in VERIFY
    assert "exactly 19 tables" not in VERIFY and "''SELECT'')) = 19" not in VERIFY


def test_reader_list_has_agent_turn_log_with_text_exclusions():
    # F110: the reader reads a turn's numbers, ids and labels (frame, frame reason, critic frame, error flag, turn
    # number, work kind), never its text: the trigger, the reply, the error and the critic and claim-check records.
    # Only migration-100 columns are named, so the script also runs on a database without migration 106.
    excluded = {"trigger_text", "reply_text", "error", "critic", "claim_check"}
    assert _reader_rows()["nous_system.agent_turn_log"] == excluded


def test_reader_granted_turn_log_columns_are_pinned():
    # F110: the role script grants every agent_turn_log column it does not exclude, so a new text column added by a
    # later migration would be readable at the next re-run. Pin the granted set: a new column fails here until someone
    # decides whether the reader may read it.
    from nous.storage.models import AgentTurnLog

    granted = set(AgentTurnLog.__table__.columns.keys()) - _reader_rows()["nous_system.agent_turn_log"]
    assert granted == {
        "agent_id",
        "context_kind",
        "critic_frame",
        "ended_at",
        "frame_id",
        "frame_reason",
        "had_error",
        "id",
        "memory_context",
        "parent_session_id",
        "session_id",
        "started_at",
        "tool_call_count",
        "turn_number",
        "work_kind",
    }


def test_verify_check_count_matches_the_docs():
    body = VERIFY.split("FOR c IN", 1)[1].split("AS t(label, run_as", 1)[0]
    count = len(re.findall(r"^\s*\('", body, re.M))
    docs = (OPS.parents[1] / "docs" / "reference" / "database-roles.md").read_text(encoding="utf-8")
    assert f"{count} at present" in docs, count


def test_a_check_waits_only_for_a_migration_after_106_that_exists():
    """A check skipped until its migration is recorded must name a check of the script and a migration file after
    106 (the first run in the DB roles job applies only up to 106): any other wait would skip a check for good."""
    import json

    waits = json.loads(re.search(r"waits jsonb := '(\{.*\})';", VERIFY).group(1))
    assert waits == {
        "reader reads the commitment states": "107",
        "reader cannot read what was promised": "107",
        "reader holds SELECT on columns of exactly 23 tables and nothing else": "107",
        "reader cannot read a device digest": "115",
        "reader cannot read the autonomy settings": "116",
        "reader cannot read the autonomy record": "116",
        "reader cannot read the tool guard": "116",
        "reader cannot read the goal tool grants": "117",
        "reader cannot read the pending resolutions": "119",
        "reader cannot read the judge verdicts": "121",
        "reader cannot read the second judge settings": "122",
        "reader cannot read the entity profiles": "123",
        "reader cannot read the tool-loading records": "124",
        "reader cannot read the team tasks": "127",
        "reader cannot read the team messages": "127",
        "reader cannot read the team checks": "127",
        "reader cannot read the team task keeps": "149",
        "reader cannot read the review cycles": "150",
        "reader cannot read the reviews": "150",
        "reader cannot read the review items": "150",
        "reader cannot read the review observations": "150",
        "reader cannot read the review dispatches": "150",
        "reader cannot read the review turns": "152",
        "reader cannot read the chat messages": "160",
        "reader cannot read the chat files": "163",
        "reader cannot read owner updates": "165",
        "reader cannot read action checks": "166",
        "reader reads the decision model": "169",
        "reader cannot read model providers": "170",
        "reader cannot read model route events": "170",
        "reader cannot read staged vectors": "171",
        "reader cannot read search settings": "171",
        "reader cannot read browser setup": "172",
    }
    body = VERIFY.split("FOR c IN", 1)[1].split("AS t(label, run_as", 1)[0]
    migrations = {path.name.split("_", 1)[0] for path in (OPS.parents[1] / "sql" / "migrations").glob("*.sql")}
    for label, version in waits.items():
        assert "('" + label.replace("'", "''") + "', " in body, label
        assert version in migrations and int(version) > 106, version
    # the wait comes before the role switch and the statement, and the notice reports how many wait
    loop = VERIFY.split("LOOP", 1)[1]
    assert loop.index("waiting := waiting + 1") < loop.index("SET LOCAL ROLE")
    assert "checks wait for a migration that is not applied yet" in VERIFY


def test_verify_checks_turn_numbers_and_text_denial():
    for row in (
        "('reader reads the turn numbers', 'nous_reader', 'SELECT count(*) FROM nous_system.agent_turn_log', 'ok', "
        "NULL),",
        "('reader reads the frame scalars', 'nous_reader', 'SELECT frame_id, frame_reason, critic_frame, had_error, "
        "turn_number, work_kind FROM nous_system.agent_turn_log LIMIT 1', 'ok', NULL),",
        "('reader cannot read a turn''s reply', 'nous_reader', 'SELECT reply_text FROM nous_system.agent_turn_log', "
        "'error', NULL),",
        "('reader cannot read a turn''s trigger', 'nous_reader', "
        "'SELECT trigger_text FROM nous_system.agent_turn_log', 'error', NULL),",
        "('reader cannot read the critic record', 'nous_reader', 'SELECT critic FROM nous_system.agent_turn_log', "
        "'error', NULL),",
    ):
        assert row in VERIFY, row
    assert "reader cannot read the turn records" not in VERIFY


def test_the_reader_credential_rule_is_the_same_in_the_script_and_the_live_test():
    live = (Path(__file__).parent / "test_db_query_live.py").read_text(encoding="utf-8")
    found = re.search(r'^CREDENTIAL_NAME = \(?\s*r"([^"]+)"', live, re.M)
    assert found and found.group(1) == CREDENTIAL_NAME
    # and verify's catalog check uses it too
    assert CREDENTIAL_NAME in VERIFY


def test_the_reader_does_not_get_the_full_result_of_a_tool_call():
    # migration 104: the uncut result (up to 20,000 characters, redacted when written) is for the dashboard only;
    # the db_query reader keeps the 500-character preview. The grant is column by column, so the exclusion is the
    # whole boundary, and an exclusion naming a missing column stops the run (deploy after the migrator).
    rows = _reader_rows()
    assert rows["nous_system.tool_call_log"] == {"result_text"}
