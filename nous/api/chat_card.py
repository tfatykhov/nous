"""Small questions in a chat reply. An answer is a message, never a surface action."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

_LABEL = {"type": "string", "maxLength": 40}
SCHEMA = {
    "name": "ask_with_card",
    "description": (
        "Ask once for a small choice, harmless yes/no or short form. Use tables for comparisons, charts for numbers, "
        "approval cards for external actions, micro apps for later use. End the reply here without repeating options. "
        "All text and date fields are required. Choice and ticks use zero-based positions for start."
    ),
    "input_schema": {
        "type": "object",
        "required": ["title", "buttons"],
        "properties": {
            "title": {"type": "string", "maxLength": 80},
            "text": {"type": "string", "maxLength": 500},
            "fields": {
                "type": "array",
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "required": ["kind", "label"],
                    "properties": {
                        "kind": {"type": "string", "enum": ["text", "date", "choice", "ticks"]},
                        "label": _LABEL,
                        "options": {"type": "array", "items": _LABEL, "maxItems": 8},
                        "start": {"type": ["string", "integer", "array"], "items": {"type": "integer"}},
                    },
                },
            },
            "buttons": {"type": "array", "minItems": 1, "maxItems": 4, "items": _LABEL},
        },
    },
}


def _printable(text: str) -> bool:
    # Phone keyboards use both nonbreaking spaces and the joiner in emoji sequences.
    return all(ch.isprintable() or ch in "\u00a0\u202f\u200d" for ch in text)


def _line(value: Any, limit: int) -> str:
    if isinstance(value, str) and len(value) <= limit and value.replace("\u200d", "").strip() and _printable(value):
        return value.strip()
    raise ValueError(f"Use one line of up to {limit} characters.")


def _labels(values: Any, minimum: int, maximum: int) -> list[str]:
    if not isinstance(values, list) or not minimum <= len(values) <= maximum:
        raise ValueError(f"Give {minimum} to {maximum} labels.")
    labels = [_line(value, 40) for value in values]
    if len(set(labels)) != len(labels):
        raise ValueError("Give each option or button a different label.")
    return labels


def _value(field: dict, value: Any) -> Any:
    kind = field["kind"]
    if kind == "text":
        return _line(value, 200)
    if kind == "date":
        try:
            if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
        raise ValueError("Use a date in YYYY-MM-DD form.")
    indices = [value] if kind == "choice" else value
    count = len(field["options"])
    if (
        not isinstance(indices, list)
        or len(indices) > count
        or any(type(i) is not int or not 0 <= i < count for i in indices)
        or len(set(indices)) != len(indices)
    ):
        raise ValueError("Choose from the listed options by position, starting at zero.")
    return value if kind == "choice" else sorted(indices)


def normalize(data: dict) -> dict:
    fields = data.get("fields", [])
    if not isinstance(fields, list) or len(fields) > 4:
        raise ValueError("Give up to four fields.")
    buttons = _labels(data.get("buttons"), 1, 4)
    card = {
        "title": _line(data.get("title"), 80),
        "buttons": [{"id": f"b{i}", "label": label} for i, label in enumerate(buttons, 1)],
        "fields": [],
    }
    text = data.get("text", "")
    if not isinstance(text, str) or len(text) > 500 or not _printable(text.replace("\n", "")):
        raise ValueError("Give up to 500 characters of text.")
    if text.strip():
        card["text"] = text.strip()
    for i, raw in enumerate(fields, 1):
        if not isinstance(raw, dict) or raw.get("kind") not in ("text", "date", "choice", "ticks"):
            raise ValueError("Choose text, date, choice or ticks for each field.")
        kind = raw["kind"]
        field = {"id": f"f{i}", "label": _line(raw.get("label"), 40), "kind": kind}
        if kind in ("choice", "ticks"):
            field["options"] = _labels(raw.get("options"), 2 if kind == "choice" else 1, 8)
        if "start" in raw:
            field["start"] = _value(field, raw["start"])
        card["fields"].append(field)
    return card


def part(data: dict) -> dict:
    until = datetime.now(UTC) + timedelta(days=1)
    return {"type": "card", "id": str(uuid4()), **normalize(data), "open_until": until.isoformat()}


def lines(card: dict) -> str:
    lines = [card["title"]]
    if "text" in card:
        lines.append(card["text"])
    for field in card["fields"]:
        lines.append((field["label"] + ": " + ", ".join(field.get("options", []))).rstrip())
    lines.extend(f"{i}. {button['label']}" for i, button in enumerate(card["buttons"], 1))
    return "\n".join(lines)


def expired(card: dict) -> bool:
    return datetime.fromisoformat(card["open_until"]) <= datetime.now(UTC)


def answer(card: dict, request: dict) -> dict:
    """The first line always starts with our words. Only stored labels reach the turn."""
    label = next((b["label"] for b in card["buttons"] if b["id"] == request.get("button")), None)
    values = request.get("values", {})
    if not label or not isinstance(values, dict) or values.keys() != {f["id"] for f in card["fields"]}:
        raise ValueError("Choose a button and supply each field once.")
    words = [f'Answer to "{card["title"]}": {label}']
    positions = {}
    for field in card["fields"]:
        value = _value(field, values[field["id"]])
        if "options" in field:
            positions[field["id"]] = value
            if field["kind"] == "choice":
                value = field["options"][value]
            else:
                value = ", ".join(field["options"][i] for i in value) or "None"
        words.append(f"{field['label']}: {value}")
    # Positions disambiguate two tick sets whose labels contain commas.
    return {"type": "text", "text": "\n".join(words), "answer": label, "positions": positions}
