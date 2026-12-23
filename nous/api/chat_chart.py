"""Data-only charts in owner chat. Both the tool and the saved part use normalize()."""

from __future__ import annotations

import sys
from typing import Any

_TONES = ["neutral", "good", "bad", "warn"]
_TEXT = {"type": "string", "maxLength": 24}
SCHEMA = {
    "name": "show_chart",
    "description": (
        "Show numbers in this reply. Use line for 2 to 60 points over time with 1 to 4 series, "
        "bar for 1 to 12 comparisons with one series (use percentages for parts of a whole), "
        "or figures for 1 to 4 key values with units included in the text. Give line and bar one common unit, "
        "one label per point (YYYY-MM-DD for dates), and a number or null for each label in every series. "
        "Use null only for missing readings. Longer sets become tables of up to 60 rows."
    ),
    "input_schema": {
        "type": "object",
        "required": ["kind", "title"],
        "properties": {
            "kind": {"type": "string", "enum": ["line", "bar", "figures"]},
            "title": {"type": "string", "maxLength": 80},
            "unit": {"type": "string", "maxLength": 12},
            "labels": {"type": "array", "items": _TEXT},
            "series": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "values"],
                    "properties": {
                        "name": _TEXT,
                        "values": {"type": "array", "items": {"type": ["number", "null"]}},
                    },
                },
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["label", "value"],
                    "properties": {
                        "label": _TEXT,
                        "value": {"type": "string", "maxLength": 16},
                        "delta": _TEXT,
                        "tone": {"type": "string", "enum": _TONES},
                    },
                },
            },
        },
    },
}


def _text(value: Any, field: str, limit: int = 24) -> str:
    if isinstance(value, str):
        value = " ".join(value.split())
        if (value or field == "unit") and len(value) <= limit and value.isprintable():
            return value
    raise ValueError(f"Use plain text of up to {limit} characters for {field}.")


def normalize(data: dict[str, Any]) -> dict[str, Any]:
    """Check the whole dataset before choosing its presentation. Copy only fields a client knows."""
    if not isinstance(data, dict) or data.get("kind") not in ("line", "bar", "figures"):
        raise ValueError("Choose line, bar or figures for kind.")
    kind = data["kind"]
    chart = {"kind": kind, "title": _text(data.get("title"), "title", 80)}
    if kind == "figures":
        items = data.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= 4:
            raise ValueError("Give 1 to 4 figures in items.")
        chart["items"] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Give each figure a label and a value.")
            figure = {"label": _text(item.get("label"), "label"), "value": _text(item.get("value"), "value", 16)}
            if "delta" in item:
                figure["delta"] = _text(item["delta"], "delta")
            if "tone" in item:
                if item["tone"] not in _TONES:
                    raise ValueError("Choose neutral, good, bad or warn for tone.")
                figure["tone"] = item["tone"]
            chart["items"].append(figure)
        return chart

    labels, series = data.get("labels"), data.get("series")
    minimum, maximum = (2, 4) if kind == "line" else (1, 1)
    if not isinstance(labels, list) or len(labels) < minimum:
        raise ValueError(f"Give at least {minimum} point labels for a {kind} chart.")
    if not isinstance(series, list) or not 1 <= len(series) <= maximum:
        raise ValueError("Give one series for bars or 1 to 4 for lines.")
    chart["unit"] = _text(data.get("unit", ""), "unit", 12)
    chart["labels"] = [_text(label, "label") for label in labels]
    chart["series"] = []
    for row in series:
        values = row.get("values") if isinstance(row, dict) else None
        if not isinstance(values, list) or len(values) != len(labels):
            raise ValueError("Give every series one value per label, with null for missing readings.")
        for v in values:
            if v is not None and (type(v) not in (int, float) or not -sys.float_info.max <= v <= sys.float_info.max):
                raise ValueError("Use finite numbers or null for missing readings.")
        chart["series"].append({"name": _text(row.get("name"), "name"), "values": values.copy()})
    return chart


def _number(value: float | None) -> str:
    if value is None:
        return "–"
    return str(value).removesuffix(".0")


def table(chart: dict[str, Any]) -> str:
    """Markdown for older clients and oversized datasets."""
    if chart["kind"] == "figures":
        header = ["Figure", "Value", "Change"]
        rows = [[item["label"], item["value"], item.get("delta", "")] for item in chart["items"]]
        left = 0
    else:
        series, labels = chart["series"], chart["labels"]
        suffix = f" ({chart['unit']})" if chart["unit"] else ""
        header = ["Label", *(s["name"] + suffix for s in series)]
        rows = [[label, *(_number(s["values"][i]) for s in series)] for i, label in enumerate(labels[:60])]
        left = len(labels) - len(rows)

    def line(row: list[str]) -> str:
        return "| " + " | ".join(cell.replace("|", r"\|") for cell in row) + " |"

    lines = [chart["title"], "", line(header), line(["---", *(["---:"] * (len(header) - 1))])]
    lines.extend(line(row) for row in rows)
    if left:
        lines.extend(["", f"{left} more {'row' if left == 1 else 'rows'} left out."])
    return "\n".join(lines)


def part(chart: dict[str, Any]) -> dict[str, Any]:
    if chart["kind"] != "figures" and len(chart["labels"]) > (12 if chart["kind"] == "bar" else 60):
        return {"type": "text", "text": table(chart)}
    return {"type": "chart", "chart": chart}


def telegram(chart: dict[str, Any]) -> str:
    lines = [chart["title"]]
    if chart["kind"] == "figures":
        for item in chart["items"]:
            lines.append(f"{item['label']}: {item['value']}" + (f" ({item['delta']})" if "delta" in item else ""))
        return "\n".join(lines)

    labels, series = chart["labels"], chart["series"]
    indices = list(range(len(labels)))
    if len(indices) > 8:
        keep = {0, len(labels) - 1}
        points = [(v, i) for s in series for i, v in enumerate(s["values"]) if v is not None]
        if points:
            keep.update((min(points)[1], max(points)[1]))
        indices = sorted(keep)
    for i in indices:
        values = []
        for s in series:
            value = s["values"][i]
            prefix = s["name"] + " " if len(series) > 1 else ""
            unit = " " + chart["unit"] if chart["unit"] and value is not None else ""
            values.append(prefix + _number(value) + unit)
        lines.append(f"{labels[i]}: {', '.join(values)}")
    return "\n".join(lines)


def result(data: dict[str, Any], origin: str) -> tuple[str, bool]:
    try:
        chart = normalize(data)
    except ValueError as error:
        return str(error), True
    return (telegram(chart) if origin == "telegram" else "Shown in the reply."), False


async def for_app(**data: Any) -> tuple[str, bool]:
    """The same per-turn tool for the web client and every paired phone."""
    return result(data, "companion")
