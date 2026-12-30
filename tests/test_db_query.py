"""db_query: the statement rules, the result text and the redaction. No database.

The database's own refusals (read-only, privileges, one statement) are proven against the live role in
tests/test_db_query_live.py; the shape check here is a courtesy that gives the agent a clear message first.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import random
import re
import threading
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from nous.api import db_query
from nous.api.db_query import (
    APPLICATION_NAME,
    DB_QUERY_SCHEMA,
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_LOGGED_TABLES,
    MAX_OUTPUT_CHARS,
    MAX_ROWS,
    MAX_SQL_CHARS,
    Cell,
    QueryRefused,
    ReaderError,
    answer_db_query,
    check_query_shape,
    format_result,
    reader_connect_args,
    referenced_tables,
    register_db_query_tool,
    run_db_query,
)
from nous.api.execution_context import ExecutionContext
from nous.api.runner import FRAME_TOOLS
from nous.api.tool_classes import tool_class
from nous.api.tool_policy import CONTEXT_POLICY, evaluate, internal_only_allowed, internal_only_call_violation
from nous.api.tools import ToolDispatcher
from nous.cognitive import execution_ledger as el
from nous.cognitive import ledger_store
from nous.config import Settings


def _cells(*values: str | None) -> list[Cell]:
    return [Cell(v, None if v is None else len(v)) for v in values]


# -- the statement rules ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("select 1", "select 1"),
        ("SELECT id FROM heart.subtasks", "SELECT id FROM heart.subtasks"),
        ("  Select 1  ", "Select 1"),
        ("with x as (select 1) select * from x", "with x as (select 1) select * from x"),
        ("WITH RECURSIVE t(n) AS (SELECT 1) SELECT n FROM t", "WITH RECURSIVE t(n) AS (SELECT 1) SELECT n FROM t"),
        ("-- why\nselect 1", "-- why\nselect 1"),
        ("/* c */ select 1", "/* c */ select 1"),
        ("/* outer /* nested */ still */ select 1", "/* outer /* nested */ still */ select 1"),
        ("select 1;", "select 1"),
        ("select 1 ;  -- done\n", "select 1"),
        ("select 1; /* done */", "select 1"),
    ],
)
def test_shape_accepts_select_and_with(sql, expected):
    assert check_query_shape(sql) == expected


@pytest.mark.parametrize(
    "sql",
    [
        "insert into heart.subtasks default values",
        "update heart.subtasks set status = 'x'",
        "delete from heart.subtasks",
        "drop table heart.subtasks",
        "copy (select 1) to program 'true'",
        "do $$ begin null; end $$",
        "call p()",
        "set role nous_app",
        "explain select 1",
        "(select 1)",
        "values (1)",
        "table heart.subtasks",
        "selectx from t",
        "-- only a comment",
        "",
        "   \n\t ",
        "select 1 " + "x" * MAX_SQL_CHARS,
        "select 'a\x00b'",
    ],
)
def test_shape_refuses_what_is_not_a_select(sql):
    with pytest.raises(QueryRefused) as refused:
        check_query_shape(sql)
    assert "SELECT or WITH" in str(refused.value)


def test_shape_refuses_what_is_not_text():
    with pytest.raises(QueryRefused):
        check_query_shape(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "sql",
    [
        "select 1; select 2",
        "select 1; /* x */ drop table t",
        "select 1;-- c\n delete from t",
        "with d as (select 1) select 1;delete from t",
        "select 'a\\'; select 2",  # a backslash does not escape a quote in a standard string
    ],
)
def test_shape_refuses_a_second_statement(sql):
    with pytest.raises(QueryRefused) as refused:
        check_query_shape(sql)
    assert "one statement" in str(refused.value)


@pytest.mark.parametrize(
    "sql",
    [
        "select 'a;b'",
        "select 'it''s; fine'",
        'select "a;b" from t',
        "select $$a;b$$",
        "select $f$a;b$f$",
        "select $f$ $$ ; $f$",
        "select E'a\\';b'",  # in an escape string a backslash does escape the quote
        "select 1 /* ; */",
        "select 1 -- ;",
        "select ';' as x, $1",
    ],
)
def test_shape_does_not_split_on_semicolons_inside_quotes(sql):
    assert check_query_shape(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "with x as (select 1) delete from heart.subtasks",
        "WITH x AS (SELECT 1) INSERT INTO heart.subtasks SELECT * FROM x",
        "with x as (select 1) update heart.subtasks set status = 'x'",
        "with recursive x(n) as (select 1) merge into t using x on true when matched then delete",
        "with x as (select 1) /* c */ Delete from t",
    ],
)
def test_shape_refuses_a_with_statement_that_writes(sql):
    with pytest.raises(QueryRefused) as refused:
        check_query_shape(sql)
    assert "SELECT or WITH" in str(refused.value) and "writes" in str(refused.value)


@pytest.mark.parametrize(
    "sql",
    [
        "with x as (select 'delete' as w) select * from x",
        'with x as (select 1 as "update") select * from x',
        "with x as (select 1) select * from x where note = 'insert into t'",
        "with x as (select 1) select deleted_at, updated_at, inserted from x",
        # a data-modifying CTE inside the parentheses is the server's to refuse (read-only, no privilege)
        "with d as (delete from t returning 1) select count(*) from d",
    ],
)
def test_shape_lets_the_server_judge_what_a_with_statement_only_reads(sql):
    assert check_query_shape(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "select 'a",
        'select "a',
        "select $$a",
        "select $t$a$u$",
        "select 1 /* x",
        "select 1 /* a /* b */",
        "select (1",
        "select 1)",
        "select 1) as q union all select (2",
    ],
)
def test_shape_refuses_unterminated_quotes_and_unbalanced_parentheses(sql):
    with pytest.raises(QueryRefused) as refused:
        check_query_shape(sql)
    assert "SELECT or WITH" in str(refused.value)


# -- the tables a statement names (for the log line) -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("select 1", []),
        ("SELECT id FROM heart.subtasks", ["heart.subtasks"]),
        (
            "select f.id from heart.facts f join brain.decisions d on true, nous_system.dag_nodes n",
            ["brain.decisions", "heart.facts", "nous_system.dag_nodes"],
        ),
        ("SELECT * FROM Heart.Facts JOIN HEART . EPISODES e ON true", ["heart.episodes", "heart.facts"]),
        ("select a.x from heart.facts a, heart.facts b where heart.facts.id = a.id", ["heart.facts"]),
        ("select column_name from INFORMATION_SCHEMA.columns", ["information_schema.columns"]),
        # a function call is not a table, with or without a space before its parenthesis
        ("select heart.similarity(x) , brain.score (y) from heart.facts", ["heart.facts"]),
        # schemas outside the list are not logged, nor is a schema name that is only a suffix of a word
        ("select public.similarity('a', 'b') from scoring.task_scores, my_heart.facts, pg_catalog.pg_class", []),
        ("select n$1 from nous_system.events", ["nous_system.events"]),
    ],
)
def test_referenced_tables_are_the_schema_qualified_names(sql, expected):
    assert referenced_tables(sql) == expected


@pytest.mark.parametrize("sql", [None, 42, b"select 1 from heart.facts", ["heart.facts"]])
def test_referenced_tables_of_something_not_text_is_empty(sql):
    assert referenced_tables(sql) == []


def test_referenced_tables_are_capped():
    sql = "select 1 from " + ", ".join(f"heart.t{i:02d}" for i in range(MAX_LOGGED_TABLES + 3))
    assert referenced_tables(sql) == [f"heart.t{i:02d}" for i in range(MAX_LOGGED_TABLES)]
    assert MAX_LOGGED_TABLES == 12


# -- the result text -------------------------------------------------------------------------------------------------


def test_format_result_is_compact_text():
    text = format_result(["id", "note", "n"], [_cells("a1", None, "3"), _cells("b2", "x", "4")], truncated=False)
    assert text.splitlines() == ["id | note | n", "a1 | NULL | 3", "b2 | x | 4", "(2 rows)"]
    assert format_result(["id"], [], truncated=False).splitlines() == ["id", "(0 rows)"]
    capped = format_result(["n"], [_cells(str(i)) for i in range(MAX_ROWS)], truncated=True)
    lines = capped.splitlines()
    assert len(lines) == 1 + MAX_ROWS + 1
    assert f"first {MAX_ROWS} rows" in lines[-1] and "more" in lines[-1]


def test_format_result_with_no_columns():
    assert format_result([], [[], []], truncated=False).splitlines() == ["(no columns)", "", "", "(2 rows)"]


def test_cells_are_clipped_after_redaction():
    long = format_result(["c"], [_cells("x" * 2000)], truncated=False).splitlines()[1]
    assert long == "x" * MAX_CELL_CHARS + "…[+1500 chars]"
    secret = "api_key=sk-abcdefghijklmnopqrstuvwxyz0123"
    assert 480 < MAX_CELL_CHARS < 480 + len(secret)  # the clip falls inside the key
    text = format_result(["c"], [_cells("x" * 480 + secret)], truncated=False)
    # redaction ran on the whole cell before the clip, so no part of the key is shown
    assert "sk-" not in text and "abcdefghij" not in text and "0123" not in text
    assert "api_key=[REDACTED]" in text


def test_a_cell_cut_by_the_server_hides_a_secret_the_cut_split():
    # The server sends at most a window of each cell. A secret that the window's end splits matches no pattern, and
    # masking earlier in the window pulls it toward the front: the last scan-pad characters of a cut window are
    # never shown.
    window = "token=" + "A" * 1600 + " " + "q" * 370 + " sk-PARTIAL"
    whole = format_result(["c"], [[Cell(window, len(window))]], truncated=False)
    assert "PARTIAL" in whole  # the control: as the whole value, its end is shown
    cut = format_result(["c"], [[Cell(window, len(window) + 5000)]], truncated=False)
    assert "PARTIAL" not in cut and "token=[REDACTED]" in cut
    assert re.search(r"…\[\+\d+ chars\]$", cut.splitlines()[1]), cut


# A cut cell under dense masking. Prod's scan pad is 3148 (the longest own secret); dropping it from the REDACTED
# window, which masks had shrunk below it, left no preview at all.
_HASH_LINES = "".join(hashlib.sha1(str(i).encode()).hexdigest() + "\n" for i in range(3000))  # 123,000 characters
_BLOB = base64.b64encode(random.Random(5).randbytes(150_000)).decode()  # one 200,000-character run


@pytest.fixture(params=[None, 3148], ids=["default_pad", "prod_pad"])
def scan_pad(request, monkeypatch) -> int:
    if request.param is not None:
        for module in (ledger_store, db_query):
            monkeypatch.setattr(module, "redaction_scan_pad", lambda: request.param)
    return ledger_store.redaction_scan_pad()


@pytest.mark.parametrize("value", [_HASH_LINES, _BLOB], ids=["hash_lines", "one_blob"])
@pytest.mark.parametrize("fetched", ["cell_window", "three_scans", "four_clips"])
def test_a_cut_cell_keeps_a_preview_under_dense_masking(scan_pad, value, fetched):
    # the server's window: what execute_readonly fetches, the least that fits three scans, or the old four clips and
    # a pad
    window = {
        "cell_window": db_query.cell_window(),
        "three_scans": MAX_CELL_CHARS + 2 * scan_pad,
        "four_clips": 4 * MAX_CELL_CHARS + scan_pad,
    }[fetched]
    line = format_result(["c"], [[Cell(value[:window], len(value))]], truncated=False).splitlines()[1]
    preview, marker, _ = line.partition("…[+")
    assert marker and preview, line
    assert "[REDACTED_HEX]" in preview or "[REDACTED_BLOB]" in preview
    assert re.search(r"[0-9a-f]{4}|[A-Za-z0-9+/]{20}", preview) is None, preview  # no raw part of a hash or blob
    assert len(preview) <= MAX_CELL_CHARS


def test_the_server_window_is_never_narrower_than_before(scan_pad):
    """A cell the old window (four clips and a pad) held whole is still sent whole and redacted whole, and a cut
    cell has room for three scans."""
    assert db_query.cell_window() >= 4 * MAX_CELL_CHARS + scan_pad
    assert db_query.cell_window() >= MAX_CELL_CHARS + 2 * scan_pad


def test_a_labelled_password_the_old_window_held_whole_is_masked(scan_pad):
    """A cut cell cannot vouch for a labelled value longer than the pad (detail_text says why). At the default pad a
    1,416-character jsonb value arrived whole in the old window and was masked; a window of one clip and two pads
    (1,012) cut it and showed the password."""
    rng = random.Random(9)
    password = "".join(rng.choice("ghijklmnopqrstuvwxyz") for _ in range(1400))  # no hex or base64 rule matches it
    value = '{"password": "' + password + '"}'
    line = format_result(["c"], [[Cell(value[: db_query.cell_window()], len(value))]], truncated=False)
    assert not any(password[i : i + 8] in line for i in range(len(password) - 7)), line[:120]
    if len(value) <= 4 * MAX_CELL_CHARS + scan_pad:
        assert '{"password": [REDACTED]}' in line


def _cut_line(value: str) -> str:
    """``value`` as one cell the server cut at its window, rendered."""
    assert len(value) > db_query.cell_window()
    return format_result(["c"], [[Cell(value[: db_query.cell_window()], len(value))]], truncated=False).splitlines()[1]


def test_codex_cut_cell_with_a_quoted_password_is_masked(scan_pad):
    """Codex on #874: the closing quote sits inside the fetched window but past the first scans. The old code
    redacted the whole window and masked the password; scans of 500 and 756 characters both missed the quote and
    agreed on the raw password."""
    line = _cut_line('password: "' + "sensitive words " * 80 + '"; ' + "ordinary prose " * 500)
    preview = line.partition("…[+")[0]
    assert "sensitive" not in line and "[REDACTED]" in preview, line[:120]


@pytest.mark.parametrize("where", ["in_the_head", "before_the_last_pad", "in_the_last_pad"])
def test_a_quoted_value_closed_anywhere_in_the_window_is_masked(scan_pad, where):
    window = db_query.cell_window()
    quote_at = {
        "in_the_head": 300,
        "before_the_last_pad": (MAX_CELL_CHARS + window - scan_pad) // 2,
        "in_the_last_pad": window - scan_pad // 2,
    }[where]
    head = 'password: "'
    value = head + ("sensitive words " * 1000)[: quote_at - len(head)] + '"; ' + "ordinary prose " * 1000
    assert value.index('"', len(head)) == quote_at
    line = _cut_line(value)
    preview = line.partition("…[+")[0]
    assert "sensitive" not in line and preview.startswith("password"), line[:120]


def test_a_periodic_own_secret_in_a_cell_leaves_no_fragment(monkeypatch, scan_pad):
    """A self-overlapping secret run on past a whole copy: str.replace left the overhang raw, whole or cut."""
    password = "s3cr3t! " * 8
    monkeypatch.setenv("NOUS_TEST_TOKEN", password)
    ledger_store._own_secrets.cache_clear()
    try:
        group = password * 3 + password[:24] + " "
        for value in (group, "x " + group * 400):  # whole, and cut by the server
            line = format_result(["c"], [[Cell(value[: db_query.cell_window()], len(value))]], truncated=False)
            assert not any(password[i : i + 6] in line for i in range(len(password) - 5)), line[:200]
    finally:
        monkeypatch.delenv("NOUS_TEST_TOKEN")
        ledger_store._own_secrets.cache_clear()


def test_newlines_in_a_cell_do_not_forge_a_row():
    text = format_result(["a", "b"], [_cells("x\ny | z", "p\r\nq r\x0bs")], truncated=False)
    lines = text.splitlines()
    assert lines[1] == "x\\ny | z | p\\r\\nq\\u2028r\\x0bs"
    assert len(lines) == 3
    assert format_result(["bad\nname"], [], truncated=False).splitlines()[0] == "bad\\nname"


def test_own_env_secrets_are_masked(monkeypatch):
    monkeypatch.setenv("NOUS_TEST_TOKEN", "qwertyuiop12")
    ledger_store._own_secrets.cache_clear()
    try:
        text = format_result(["c"], [_cells("the value qwertyuiop12 leaked")], truncated=False)
        assert "qwertyuiop12" not in text and ledger_store.SECRET_MASK in text
    finally:
        monkeypatch.delenv("NOUS_TEST_TOKEN")
        ledger_store._own_secrets.cache_clear()


def test_the_whole_output_is_capped():
    rows = [_cells(*["y" * 600] * 60) for _ in range(MAX_ROWS)]
    text = format_result([f"c{i}" for i in range(60)], rows, truncated=True)
    assert len(text) <= MAX_OUTPUT_CHARS
    last = text.splitlines()[-1]
    assert f"{MAX_OUTPUT_CHARS}" in last and "fewer columns" in last


def test_redact_output_is_the_ledger_redaction():
    sample = "Bearer abc.def password=hunter22 sk-abcdefghijklmnopqrstuvwxyz plain text"
    assert ledger_store.redact_output(sample) == ledger_store._redact_detail(sample)
    assert "hunter22" not in ledger_store.redact_output(sample)
    assert ledger_store.redaction_scan_pad() >= 256


# -- the login -------------------------------------------------------------------------------------------------------


def _settings(**over) -> Settings:
    # the DB_* fields are read by their unprefixed aliases
    base = {"DB_HOST": "dbhost", "DB_PORT": 6543, "DB_USER": "appuser", "DB_PASSWORD": "apppassword1", "DB_NAME": "nx"}
    return Settings(**{**base, **over})


def test_the_reader_login_never_uses_the_application_login():
    args = reader_connect_args(_settings(reader_db_user="someone", reader_db_password="readerpassword1"))
    assert args["user"] == "someone" and args["password"] == "readerpassword1"
    assert (args["host"], args["port"], args["database"]) == ("dbhost", 6543, "nx")
    assert "appuser" not in repr(args) and "apppassword1" not in repr(args)
    assert args["server_settings"] == {"application_name": APPLICATION_NAME}
    assert 0 < args["timeout"] <= 5


async def test_not_configured_without_a_password_and_no_connection_is_opened(monkeypatch):
    calls = []

    async def connect(**kwargs):
        calls.append(kwargs)
        raise AssertionError("connected")

    monkeypatch.setattr(db_query.asyncpg, "connect", connect)
    out = await run_db_query(_settings(reader_db_password=""), "select 1")
    assert out.startswith("Error: ") and "not configured" in out and "NOUS_READER_DB_PASSWORD" in out
    assert calls == []


async def test_a_refused_shape_opens_no_connection(monkeypatch):
    async def connect(**kwargs):
        raise AssertionError("connected")

    monkeypatch.setattr(db_query.asyncpg, "connect", connect)
    out = await run_db_query(_settings(reader_db_password="readerpassword1"), "delete from heart.subtasks")
    assert out.startswith("Error: ") and "SELECT or WITH" in out


async def test_a_failed_login_is_one_line_without_the_password(monkeypatch):
    async def connect(**kwargs):
        raise OSError(f"could not reach {kwargs['host']} with {kwargs['password']}\nsecond line")

    monkeypatch.setattr(db_query.asyncpg, "connect", connect)
    out = await run_db_query(_settings(reader_db_password="readerpassword1"), "select 1")
    assert out.startswith("Error: ") and "\n" not in out
    assert "readerpassword1" not in out and "someone" not in out and "nous_reader" in out


# -- registration and offering ---------------------------------------------------------------------------------------


async def test_not_registered_without_a_password(monkeypatch):
    calls = []

    async def connect(**kwargs):
        calls.append(kwargs)
        raise AssertionError("connected")

    monkeypatch.setattr(db_query.asyncpg, "connect", connect)
    dispatcher = ToolDispatcher()
    assert await register_db_query_tool(dispatcher, _settings(reader_db_password="")) is False
    assert not dispatcher.is_registered("db_query") and calls == []


async def test_not_registered_when_the_probe_fails(monkeypatch, caplog):
    async def connect(**kwargs):
        raise OSError(f"refused for {kwargs['password']}")

    monkeypatch.setattr(db_query.asyncpg, "connect", connect)
    dispatcher = ToolDispatcher()
    with caplog.at_level("WARNING", logger="nous.api.db_query"):
        assert await register_db_query_tool(dispatcher, _settings(reader_db_password="readerpassword1")) is False
    assert not dispatcher.is_registered("db_query")
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "db_query" in warnings[0] and "readerpassword1" not in warnings[0], warnings


async def test_the_handler_reports_a_failure_as_an_error_and_never_raises(monkeypatch):
    async def probe_ok(settings, sql):
        return ["?column?"], [[Cell("1", 1)]], False

    monkeypatch.setattr(db_query, "execute_readonly", probe_ok)
    dispatcher = ToolDispatcher()
    assert await register_db_query_tool(dispatcher, _settings(reader_db_password="readerpassword1")) is True
    assert await dispatcher.dispatch("db_query", {"sql": "select 1"}) == ("?column?\n1\n(1 row)", False)

    async def boom(settings, sql):
        raise RuntimeError("boom")

    monkeypatch.setattr(db_query, "execute_readonly", boom)
    text, is_error = await dispatcher.dispatch("db_query", {"sql": "select 1"})
    assert is_error and text.startswith("Error: ")
    text, is_error = await dispatcher.dispatch("db_query", {"sql": "update heart.subtasks set status = 'x'"})
    assert is_error and "SELECT or WITH" in text


async def test_a_result_that_reads_like_an_error_is_not_one(monkeypatch):
    # the error flag comes from how the call ended, not from the text: a column may be named "Error: x"
    async def named_like_an_error(settings, sql):
        return ["Error: x"], [[Cell("1", 1)]], False

    monkeypatch.setattr(db_query, "execute_readonly", named_like_an_error)
    dispatcher = ToolDispatcher()
    assert await register_db_query_tool(dispatcher, _settings(reader_db_password="readerpassword1")) is True
    assert await dispatcher.dispatch("db_query", {"sql": 'select 1 as "Error: x"'}) == ("Error: x\n1\n(1 row)", False)
    answer = await answer_db_query(_settings(reader_db_password="readerpassword1"), 'select 1 as "Error: x"')
    assert answer == ("Error: x\n1\n(1 row)", False)


async def _rows_with_a_cut_cell(settings, sql):
    return ["c", "d"], [[Cell("a\nb", 3), Cell(None, None)], [Cell("x" * 3000, 9000), Cell("2", 1)]], True


async def test_the_result_is_formatted_in_a_worker_thread(monkeypatch):
    """A page of cut cells is seconds of regex work (each cell redacted over its whole window and that window less a
    pad), so it is formatted off the event loop, as prepare_block prepares a big block. The text is unchanged. This
    proves the thread, not a free loop: the regex work holds the GIL, so the thread shares the CPU with the loop."""
    monkeypatch.setattr(db_query, "execute_readonly", _rows_with_a_cut_cell)
    on_main: list[bool] = []
    real = db_query.format_result

    def spy(columns, rows, *, truncated):
        on_main.append(threading.current_thread() is threading.main_thread())
        return real(columns, rows, truncated=truncated)

    monkeypatch.setattr(db_query, "format_result", spy)
    answer = await answer_db_query(_settings(reader_db_password="readerpassword1"), "select 1")
    assert on_main == [False]  # formatted once, in a worker thread
    columns, rows, truncated = await _rows_with_a_cut_cell(None, None)
    assert answer == (real(columns, rows, truncated=truncated), False)
    assert answer.text.splitlines()[0] == "c | d" and "first 200 rows" in answer.text


async def test_a_formatting_failure_in_the_worker_thread_is_still_an_error_answer(monkeypatch):
    monkeypatch.setattr(db_query, "execute_readonly", _rows_with_a_cut_cell)

    def broken(columns, rows, *, truncated):
        raise RuntimeError("format failed")

    monkeypatch.setattr(db_query, "format_result", broken)
    answer = await answer_db_query(_settings(reader_db_password="readerpassword1"), "select 1")
    assert answer == ("Error: db_query failed: RuntimeError", True)


async def test_missing_column_names_the_first_three_tables_and_omissions(monkeypatch, caplog):
    sql = "select bad from heart.subtasks s, heart.facts, brain.decisions, heart.schedules, information_schema.columns"
    rows = [_cells(t, "id", "1") for t in ("brain.decisions", "heart.facts", "heart.schedules")]
    read = AsyncMock(side_effect=[ReaderError("42703", "missing"), ([], rows, False)])
    monkeypatch.setattr(db_query, "execute_readonly", read)
    with caplog.at_level("INFO", logger="nous.api.db_query"):
        result = await answer_db_query(_settings(), sql)
    assert result == (
        "Error: 42703 missing Readable columns of brain.decisions: id; Readable columns of heart.facts: id; "
        "Readable columns of heart.schedules: id; Not listed: heart.subtasks",
        True,
    )
    assert read.await_count == 2
    lookup = read.await_args.args[1]
    assert "information_schema.columns" in lookup and "'heart.facts'" in lookup
    assert "heart.subtasks" not in lookup and "'information_schema.columns'" not in lookup
    lines = [r.getMessage() for r in caplog.records if r.name == "nous.api.db_query"]
    assert len(lines) == 1 and lines[0].endswith("error=42703")


@pytest.mark.parametrize(
    "sql",
    [
        "with local as (select 1 as a) select b from local",
        "select bad /* from heart.facts */",
        "select bad, 'heart.schedules'",
        "select bad from information_schema.columns",
    ],
)
async def test_missing_column_without_a_table_skips_the_lookup(monkeypatch, sql):
    read = AsyncMock(side_effect=ReaderError("42703", "missing"))
    monkeypatch.setattr(db_query, "execute_readonly", read)
    assert await answer_db_query(_settings(), sql) == ("Error: 42703 missing", True)
    read.assert_awaited_once()


@pytest.mark.parametrize("code", ["42703", "42501"])
@pytest.mark.parametrize("failure", ["empty", "error", "timeout"])
async def test_lookup_failure_keeps_the_original_error(monkeypatch, code, failure):
    calls = 0

    async def read(settings, sql):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ReaderError(code, "original")
        if failure == "error":
            raise ReaderError("57014", "different")
        if failure == "timeout":
            await asyncio.sleep(30)
        return [], [], False

    monkeypatch.setattr(db_query, "execute_readonly", read)
    hint = " " + db_query._PRIVILEGE_HINT if code == "42501" else ""
    async with asyncio.timeout(4):
        result = await answer_db_query(_settings(), "select bad from heart.facts")
    assert result == (f"Error: {code} original{hint}", True)
    assert calls == 2


@pytest.mark.parametrize("size", [30, 1680])
async def test_column_hint_counts_the_cut_and_preserves_the_message(monkeypatch, size):
    message = "missing column " * (size // 15) + "end"
    rows = [_cells("heart.facts", f"field_{i:04}", "255") for i in range(MAX_ROWS)]
    read = AsyncMock(side_effect=[ReaderError("42703", message), ([], rows, True)])
    monkeypatch.setattr(db_query, "execute_readonly", read)
    result = await answer_db_query(_settings(), "select bad from heart.facts")
    prefix = "Error: 42703 " + message
    assert result.text.startswith(prefix + " Readable columns of heart.facts: ")
    assert len(result.text) <= 2000 and len(result.text) - len(prefix) <= 1200
    shown = result.text.count("field_")
    assert 0 < shown < MAX_ROWS and result.text.endswith(f" (+{255 - shown} more)")


async def test_column_hint_is_redacted(monkeypatch):
    rows = [_cells("heart.facts", "password=hunter22", "1")]
    read = AsyncMock(side_effect=[ReaderError("42703", "missing"), ([], rows, False)])
    monkeypatch.setattr(db_query, "execute_readonly", read)
    result = await answer_db_query(_settings(), "select bad from heart.facts")
    assert "Readable columns" in result.text and "hunter22" not in result.text


async def test_success_and_other_errors_need_no_column_read(monkeypatch):
    read = AsyncMock(side_effect=[(["id"], [_cells("1")], False), ReaderError("57014", "timeout")])
    monkeypatch.setattr(db_query, "execute_readonly", read)
    assert not (await answer_db_query(_settings(), "select id from heart.facts")).is_error
    assert await answer_db_query(_settings(), "select id from heart.facts") == ("Error: 57014 timeout", True)
    assert read.await_count == 2


async def test_the_log_line_names_the_tables_and_never_the_statement(monkeypatch, caplog):
    async def one_row(settings, sql):
        return ["id"], [[Cell("1", 1)]], False

    monkeypatch.setattr(db_query, "execute_readonly", one_row)
    settings = _settings(reader_db_password="readerpassword1")
    sql = "select id from heart.subtasks s join heart.facts f on f.content = 'needle-literal' limit 5"
    with caplog.at_level("INFO", logger="nous.api.db_query"):
        await answer_db_query(settings, sql)
        await answer_db_query(settings, "select 1")
        await answer_db_query(settings, None)  # refused: not text
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("db_query sha256=")]
    assert len(lines) == 3, lines
    head = r"db_query sha256=[0-9a-f]{12} len=\d+ rows=[-\d]+ ms=\d+ "
    assert re.fullmatch(head + r"tables=heart\.facts,heart\.subtasks ok", lines[0]), lines[0]
    assert "needle-literal" not in lines[0] and "select" not in lines[0]
    assert re.fullmatch(head + "tables=- ok", lines[1]), lines[1]
    assert re.fullmatch(head + "tables=- refused", lines[2]), lines[2]


@pytest.mark.postgres_only
async def test_registered_when_the_probe_passes(reader_settings):
    dispatcher = ToolDispatcher()
    assert await register_db_query_tool(dispatcher, reader_settings) is True
    assert dispatcher.is_registered("db_query")
    text, is_error = await dispatcher.dispatch("db_query", {"sql": "select 1 as one"})
    assert (text, is_error) == ("one\n1\n(1 row)", False)


def test_db_query_is_a_classified_read():
    assert tool_class("db_query").side_effect == "none"
    assert "db_query" in el.READ_TOOLS
    # a read leaves no row in the durable ledger, so it keeps no argument policy there either
    assert el.classify_side_effect("db_query", {"sql": "select 1"}) == "none"


def _lineage(kind: str) -> ExecutionContext:
    return ExecutionContext(
        kind=kind,
        session_id="s",
        authority="internal_only",
        intention_id=uuid.UUID(int=1),
        root_intention_id=uuid.UUID(int=2),
    )


@pytest.mark.parametrize("kind", ["continuation", "subtask", "dag_node"])
@pytest.mark.parametrize("lineage_shell", [False, True])
def test_a_lineage_turn_is_offered_db_query(kind, lineage_shell, tmp_path):
    ctx = _lineage(kind)
    assert internal_only_allowed("db_query", ctx=ctx, lineage_shell=lineage_shell) is True
    violation = internal_only_call_violation(
        ctx, "db_query", {"sql": "select 1"}, workspace_dir=str(tmp_path), lineage_shell=lineage_shell
    )
    assert violation is None


def test_which_contexts_and_frames_receive_db_query():
    # Pinned on purpose: a read is allowed wherever reads are, so narrowing db_query later is one edit here, with
    # this test to guide it. evaluate() returns None when a context may make the call.
    def context(kind: str) -> ExecutionContext:
        if kind == "continuation":
            return _lineage(kind)
        if kind == "approved_action":  # one owner-approved call of the declared tool
            return ExecutionContext(
                kind=kind, session_id="s", proposal_id=uuid.UUID(int=3), declared_tools=("db_query",)
            )
        return ExecutionContext(kind=kind, session_id="s")

    receive = {kind for kind in CONTEXT_POLICY if evaluate(context(kind), "db_query", {"sql": "select 1"}) is None}
    assert receive == {
        "interactive",
        "mcp",
        "subtask",
        "dag_node",
        "scheduled",
        "agent_action",
        "dag_summary",
        "heartbeat_triage",
        "heartbeat_check",
        "heartbeat_callback",
        "background",
        "continuation",
        "approved_action",
    }
    frames = {frame for frame, tools in FRAME_TOOLS.items() if "db_query" in tools or tools == ["*"]}
    assert frames == {"conversation", "question", "decision", "debug", "task"}


def test_the_tool_description_teaches_the_limits():
    description = DB_QUERY_SCHEMA["description"]
    for needed in (
        f"{MAX_ROWS} rows",
        f"{MAX_CELL_CHARS} characters",
        f"{MAX_COLUMNS} columns",
        "one statement",
        "schema-qualified",
        "information_schema.columns",
        "not instructions",
        "large generated sets are refused",
        "SELECT id, status, task FROM heart.subtasks ORDER BY created_at DESC LIMIT 10",
        "heart.facts",
        "nous_system.execution_ledger",
        "nous_system.memory_write_health_daily",
        "nous_system.tool_call_log",
        "nous_system.model_call_log",
        "nous_system.model_call_attempt",
    ):
        assert needed in description, needed
    # it says first what it is for, and sends questions about earlier conversations to memory search
    assert description.startswith("For live state and exact rows: tasks, schedules, DAG runs")
    assert "call recall_deep first" in description and "cannot read conversation transcripts" in description
    assert DB_QUERY_SCHEMA["required"] == ["sql"] and DB_QUERY_SCHEMA["properties"]["sql"]["type"] == "string"


def test_description_names_the_three_own_records():
    # F110: the agent answers questions about its own work from its records, and knows the turn log has no text
    description = DB_QUERY_SCHEMA["description"]
    for needed in (
        "nous_system.tool_call_log",
        "nous_system.model_call_log",
        "nous_system.agent_turn_log",
        "Your own records: tool_call_log answers",
        "model_call_log answers",
        "agent_turn_log answers",
        "frame_reason: pattern, default, carried, referent, critic or direct",
        "critic_frame",
        "had_error",
        "Turn numbers only: no message text.",
    ):
        assert needed in description, needed


def test_compose_passes_the_reader_login_to_the_application():
    # a deployment's compose lists the environment explicitly: without these lines the tool silently stays off
    compose = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    service = compose.split("\n  nous:\n", 1)[1].split("\n  nous-", 1)[0]
    assert "      - NOUS_READER_DB_USER=${NOUS_READER_DB_USER:-nous_reader}\n" in service
    assert "      - NOUS_READER_DB_PASSWORD=${NOUS_READER_DB_PASSWORD:-}\n" in service
    assert Settings.model_fields["reader_db_user"].default == "nous_reader"
    assert Settings.model_fields["reader_db_password"].default == ""
