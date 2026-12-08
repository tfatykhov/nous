"""F118: every marker the harness's redaction and cutting can put in a judged text is named in the judges' instructions
as ours, so a judge never reads one as a failed call or a missing result. The list is read from the code."""

from __future__ import annotations

import inspect
import re

from nous.cognitive import execution_ledger, ledger_store
from nous.judge import evidence, instructions, jev_judge
from nous.mcp_client import bridge
from nous.resource_link_privacy import OMITTED


def _emitted() -> set[str]:
    found = {evidence.CUT_MARKER, evidence.LEFT_OUT, OMITTED, bridge.WITHHELD, ledger_store.SECRET_MASK}
    # The MCP bridge's stand-ins for content it does not pass on, the default kind included.
    found |= {f"[{kind} omitted]" for kind in (*bridge._OMITTED.values(), "content")}
    found |= set(re.findall(r"\[[a-z ]+ omitted\]", inspect.getsource(bridge)))
    # Every mask the redaction rules write.
    for module in (execution_ledger, ledger_store):
        found |= set(re.findall(r"\[REDACTED[A-Z_]*\]", inspect.getsource(module)))
    return found


def test_each_marker_the_code_can_emit_is_named_as_ours_in_every_instruction():
    markers = _emitted()
    assert len(markers) >= 15  # the scan still finds them
    texts = {
        "decisions": instructions.DECISION_INSTRUCTIONS,
        "reports": instructions.REPORT_INSTRUCTIONS,
        "jev": jev_judge.VERDICT_QUESTION,
    }
    for name, text in texts.items():
        missing = sorted(marker for marker in markers if f'"{marker}"' not in text)
        assert missing == [], (name, missing)
        assert "never an error, a failure or a missing result" in text, name
