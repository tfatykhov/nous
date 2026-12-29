"""Page read declarations. Only the server builds the disclosure and records consent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from datetime import date

from .pages import PageError

STATUS = {"dag", "dag_throughput_series", "heartbeat_findings", "subtasks", "schedules"}
MEMORY = {"facts_search", "recent_episodes", "unreviewed_decisions", "decision_outcomes_series"}
SOURCES = STATUS | MEMORY | {"health_series", "agent_script"}


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise PageError("Use dates in YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise PageError("Invalid date.") from None


def accepts(source, name, rule, value):
    if not isinstance(rule, dict):
        return False
    kind = rule.get("type")
    if kind == "choice" and set(rule) == {"type", "values"}:
        values = rule["values"]
        return (
            isinstance(values, list)
            and 1 <= len(values) <= 50
            and all(type(v) in (str, int) or type(v) is float and math.isfinite(v) for v in values)
            and type(value) in (str, int, float)
            and value in values
        )
    if source == "agent_script":
        return False
    if kind == "number" and set(rule) == {"type", "min", "max"}:
        return all(type(n) is int for n in (rule["min"], value, rule["max"])) and rule["min"] <= value <= rule["max"]
    if kind == "date" and rule.keys() <= {"type", "min", "max"}:
        return day(rule.get("min", "0001-01-01")) <= day(value) <= day(rule.get("max", "9999-12-31"))
    if kind == "text" and set(rule) == {"type", "max_length"}:
        limit = rule["max_length"]
        return (
            source == "facts_search"
            and name == "q"
            and type(limit) is int
            and 1 <= limit <= 200
            and isinstance(value, str)
            and len(value) <= limit
        )
    return False


def validate_inputs(query, inputs):
    rules = query.get("inputs", {})
    if (
        not isinstance(inputs, dict)
        or not isinstance(rules, dict)
        or inputs.keys() != rules.keys()
        or len(encoded(inputs)) > 2000
    ):
        raise PageError("Supply exactly the declared query inputs within 2,000 characters.")
    for name, rule in rules.items():
        if (
            not name
            or name.startswith("_")
            or name in query.get("params", {})
            or not accepts(query["source"], name, rule, inputs[name])
        ):
            raise PageError("Check the query input names, types and bounds.")


def declarations(sources, queries, seconds):
    lines, grants = [], []
    scripts = False
    for items, field in ((sources, "key"), (queries, "id")):
        seen = set()
        for item in items:
            source, key, params = item.get("source"), item.get(field), item.get("params", {})
            if not isinstance(source, str) or source not in SOURCES:
                raise PageError("Choose a listed page source.")
            if not isinstance(params, dict) or any(k.startswith("_") for k in params):
                raise PageError("Supply object params without reserved names.")
            if not isinstance(key, str) or key in seen:
                raise PageError("Give each source a unique key and each query a unique id.")
            seen.add(key)
            allowed = {field, "source", "params"}
            if field == "key":
                if not re.fullmatch(r"[\w-]+", key) or key == "meta":
                    raise PageError("Give the source a simple key other than meta.")
                scripts |= source == "agent_script"
            else:
                allowed.update(("inputs", "example"))
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", key):
                    raise PageError("Use up to 40 letters, digits, hyphens or underscores for query ids.")
                validate_inputs(item, item.get("example"))
            if source == "agent_script":
                allowed.add("describes")
                label = item.get("describes")
                if not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable():
                    raise PageError("Give each script a plain one-line describes of up to 80 characters.")
                if not isinstance(params.get("code"), str) or not params["code"].strip():
                    raise PageError("Give each script its fixed code in params.code.")
                line = "Data from a script: " + label
            elif source in STATUS:
                line = "Your tasks, schedules and alerts"
            elif source in MEMORY:
                line = "Your memory"
            else:
                line = "Your health data"
            if item.keys() - allowed:
                raise PageError("Unrecognized field in page read declaration.")
            if line not in lines:
                lines.append(line)
            if source not in STATUS:
                # The example is a trial input, never authority to read more.
                scope = {k: v for k, v in item.items() if k != "example"}
                scope.setdefault("params", {})
                if field == "id":
                    scope.setdefault("inputs", {})
                grants.append(hashlib.sha256(encoded(scope).encode()).hexdigest())
    if seconds is None:
        seconds = 300 if scripts else 30
    minimum = 60 if scripts else 15
    if seconds and not minimum <= seconds <= 3600:
        raise PageError(f"Use 0 or {minimum} to 3600 seconds for refresh_seconds.")
    return dict(reads=lines, grants=grants, interval=seconds if sources else 0)


def covered(spec, items, field):
    expected = declarations(items if field == "key" else [], items if field == "id" else [], 0)
    return set(expected["grants"]).issubset(spec.get("grants", []))


async def query_data(service, query, inputs):
    validate_inputs(query, inputs)
    params = query.get("params", {})
    declaration = dict(source=query["source"], key="result", params=params)
    if query["source"] == "agent_script":
        declaration["inputs"] = inputs
    else:
        declaration["params"] = params | inputs
    async with asyncio.timeout(20):
        data = await service.page_sources.resolve([declaration], for_compose=False, page=True, query=True)
        result = data["result"]
        if len(encoded(result)) > 12_000:
            raise PageError("Reduce the query result to 12,000 characters.")
        return result
