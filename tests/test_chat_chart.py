"""Shared chat chart cases and the tool's validation boundary."""

import json
from pathlib import Path

import pytest

from nous.api import chat_chart
from nous.api.tool_classes import tool_class
from nous.api.tool_loading import PINNED

CASES = json.loads((Path(__file__).parent / "fixtures/chat/charts.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_chart(case):
    raw = case["input"]
    if "error" in case:
        assert chat_chart.result(raw, "companion") == (case["error"], True)
        return
    chart = chat_chart.normalize(raw)
    assert chat_chart.part(chart) == case["part"]
    assert chat_chart.table(chart) == case["table"]
    assert chat_chart.result(raw, "telegram") == (case["telegram"], False)
    assert chat_chart.result(raw, "companion") == ("Shown in the reply.", False)


def test_chart_is_pinned_and_neither_reads_private_data_nor_sends_anything():
    cls = tool_class("show_chart")
    assert cls.side_effect == "none" and cls.reads_private is False and cls.sends_out is False
    assert "owner chat" in PINNED["show_chart"]


def test_limits_and_only_checked_fields_in_output():
    bar = next(c["input"] for c in CASES if c["name"] == "Single")
    assert chat_chart.normalize(dict(bar, scale=2, colour="red", path="/x")) == bar
    for change in (
        {"title": "a" * 81},
        {"labels": ["a" * 25]},
        {"unit": "a" * 13},
        {"series": [{"name": "Row", "values": [True]}]},
        {"series": bar["series"] * 2},
        {"kind": "line"},
        {"kind": "figures", "items": [{"label": "L", "value": "x" * 17}]},
        {"kind": "figures", "items": [{"label": "L", "value": "1", "tone": "red"}]},
    ):
        message, failed = chat_chart.result(dict(bar, **change), "companion")
        assert message and failed


def test_too_many_points_check_the_tail_and_bound_the_table():
    values = list(range(61))
    data = dict(CASES[0]["input"], labels=[f"Day | {i}" for i in values], series=[{"name": "Count", "values": values}])
    part = chat_chart.part(chat_chart.normalize(data))
    assert part["type"] == "text" and part["text"].count("Day \\|") == 60
    assert part["text"].endswith("1 more row left out.")
    values[-1] = "oops"
    assert chat_chart.result(data, "companion")[1]
