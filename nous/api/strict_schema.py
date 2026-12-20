"""The JSON Schema subset the API takes for structured outputs and strict tools."""

from __future__ import annotations

from typing import Any

# The keywords a structured-output or strict tool schema keeps; the rest, limits and defaults, are dropped: whoever
# reads the answer still checks them. A schema with any of _FORMAT_REFUSED is not expressed at all. (minItems may be 0
# or 1 only.)
_FORMAT_KEEPS = frozenset(
    {"type", "description", "title", "properties", "required", "items", "minItems"}
    | {"anyOf", "allOf", "enum", "const", "pattern"}
)
_FORMAT_REFUSED = frozenset({"oneOf", "not", "$ref", "$defs", "definitions", "patternProperties", "if"})


def report_format(schema: Any) -> dict[str, Any] | None:
    """``output_config.format`` for a tool's ``input_schema``: every object closed with additionalProperties false,
    only the keywords of _FORMAT_KEEPS kept. None when a part cannot be expressed: a list of types, an object with no
    properties of its own, oneOf, references.
    shortcut: such a schema (the F062 ``payload`` property, the extractor's facts) is sent as it was, not strict and
    with no JSON request; upgrade by writing its lists of types as anyOf."""

    def strict(node: Any) -> dict[str, Any]:
        if not isinstance(node, dict) or isinstance(node.get("type"), list) or _FORMAT_REFUSED & node.keys():
            raise ValueError(node)
        out = {key: value for key, value in node.items() if key in _FORMAT_KEEPS}
        if "properties" in node:
            out["properties"] = {name: strict(sub) for name, sub in node["properties"].items()}
        if "items" in node:
            out["items"] = strict(node["items"])
        for key in ("anyOf", "allOf"):
            if key in node:
                out[key] = [strict(sub) for sub in node[key]]
        if node.get("type") == "object":
            if not node.get("properties"):
                raise ValueError(node)
            out["additionalProperties"] = False
        return out

    try:
        return {"type": "json_schema", "schema": strict(schema)}
    except (ValueError, AttributeError):
        return None
