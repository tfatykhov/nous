"""Text checks on long and short versions of the same input."""

from time import thread_time
from timeit import Timer

import pytest

from nous.api.tool_classes import code_reaches_network
from nous.api.tool_policy import heartbeat_outward_violation
from nous.cognitive.claim_verifier import _addresses
from nous.cognitive.layer import _LEARNED_PATTERN
from nous.handlers import parse_llm_json
from nous.handlers.job_fixes import parse_verdict


def _outward(code):
    return heartbeat_outward_violation("run_python", {"code": code})


@pytest.mark.parametrize(
    ("check", "prefix", "part", "suffix", "size"),
    [
        (_LEARNED_PATTERN.findall, "", " ", "plain", 4_000),
        (parse_llm_json, "```json", " ", "{}", 240),
        (code_reaches_network, "", "\n", "plain", 4_000),
        (_outward, "", "gh ", "local", 4_000),
        (_addresses, "", "a", "", 4_000),
        (parse_verdict, "", "```json\n", "", 1_000),
    ],
    ids=["reflection", "json", "network", "outward", "addresses", "verdict"],
)
def test_check_time_tracks_length(check, prefix, part, suffix, size):
    def cost(n):
        text = prefix + part * n + suffix
        # Measure a batch because the Windows thread clock can round one call to zero.
        calls, elapsed = Timer(lambda: check(text), timer=thread_time).autorange()
        return elapsed / calls

    assert cost(4 * size) < 10 * cost(size)


def test_indented_lines_and_words_on_later_lines():
    assert _LEARNED_PATTERN.findall("first\n\n -\n Learned: one\n\t* Learned: two") == ["one", "two"]
    assert code_reaches_network("pass\n\n\tfrom\n http import client")
    assert not code_reaches_network("pass from requests import get")
    assert _outward("gh list\ngh api")
    assert _outward("git status\nother git\npush")
    assert not _outward("push before git")
    assert _outward("curl\nwget --post-data")
    assert not _outward("gh note about api")


def test_addresses_keep_adjacent_matches_and_skip_incomplete_domains():
    assert _addresses("plain @word a@b.c+d@e.f М@Я.РФ") == {"a@b.c", "+d@e.f", "м@я.рф"}


def test_verdict_uses_only_complete_blocks_and_ignores_inner_openers():
    value = '{"verdict":"no_fault_found","checked":"garden"}'
    block = "```JSON\r\n" + value + "\r\n``` \t\r\n"
    assert parse_verdict("```text\n" + block) is None
    assert parse_verdict(block * 2) is None
    assert parse_verdict(block + "```json\n") == {"verdict": "no_fault_found", "checked": "garden"}
    assert parse_llm_json("```json " + value) == parse_verdict(block)
