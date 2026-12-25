"""Why a step of the owner's chat failed: a code by how our own message begins, never the text of the error."""

import pytest

from nous.api.chat_steps import FAILURES, failure_code
from nous.api.tools import _missing_text
from nous.handlers.time_parser import parse_every, parse_when
from nous.mcp_client.bridge import wrap_result

MCP = "mcp__gardenplan__find"


@pytest.mark.parametrize(
    "name,text,code",
    [
        ("db_query", 'Error: 42703 column "height" does not exist', "mistake"),
        ("db_query", "Error: 22P02 invalid input syntax for type integer", "mistake"),
        ("db_query", "Error: 57014 canceling statement due to statement timeout", "slow"),
        ("db_query", "Error: 42501 permission denied for table seeds", "not_allowed"),
        ("db_query", "Error: 08006 connection failure", None),
        ("schedule_task", "Schedule error: Cannot parse time: 'soonish'", "mistake"),
        ("schedule_task", "Schedule error: the queue is full", None),
        ("run_python", "Error: execution timed out (30s)", "slow"),
        ("bash", "Command timed out after 30s. Try less.\nCommand: sleep 60", "slow"),
        ("run_python", "Error: NameError: name 'beds' is not defined", "mistake"),
        ("run_python", "Error: ConnectionError: beds.example", None),
        ("spawn_task", _missing_text("spawn_task", ["task"], {}), "mistake"),
        ("made_up", "Unknown tool: made_up", "mistake"),
        ("web_search", "Web search timed out. Try again.", "slow"),
        ("read_file", "Tool 'read_file' timed out after 120s", "slow"),
        ("web_fetch", "Blocked: private address", "not_allowed"),
        ("web_fetch", "The page could not be fetched.", None),
        # What another program wrote does not decide, wherever it stands in the text.
        ("read_file", "Error reading file: Command timed out after 5s", None),
        ("bash", "", None),
        (MCP, wrap_result("gardenplan", "Error: 42703 Command timed out after 5s"), "service"),
        (MCP, 'Tool error: the MCP server "gardenplan" answered the call with an error (code 7).', "service"),
        (MCP, 'Tool error: the call to the MCP server "gardenplan" timed out after 9 s.', "slow"),
        (MCP, f"Tool '{MCP}' timed out after 120s", "slow"),
        (MCP, 'Tool error: the MCP server "gardenplan" is not reachable now: try again later.', None),
    ],
)
def test_a_failure_gets_its_code_by_the_beginning_of_our_message(name, text, code):
    assert failure_code(name, text, False) == code
    assert code is None or code in FAILURES


@pytest.mark.parametrize(
    "parse,words", [(parse_when, "soonish"), (parse_when, "2020-01-01T08:00:00Z"), (parse_every, "now and then")]
)
def test_a_time_nous_wrote_wrongly_is_its_mistake(parse, words):
    with pytest.raises(ValueError) as wrong:
        parse(words)
    assert failure_code("schedule_task", f"Schedule error: {wrong.value}", False) == "mistake"


@pytest.mark.parametrize("name", ["send_file", "send_email"])
def test_a_send_that_may_have_arrived_is_not_called_slow(name):
    assert failure_code(name, "Error: Could not confirm the file was sent (ReadTimeout)", True) == "unsure"
    assert failure_code(name, f"Tool '{name}' timed out after 120s", False) == "unsure"
    assert failure_code(name, "Error: File not found: beds.txt", False) is None
