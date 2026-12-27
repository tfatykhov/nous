"""Optional details for a team member's final report. Legacy summaries keep their meaning."""

from __future__ import annotations

from nous.cognitive.ledger_store import redact_output

DETAILS = {
    "files": "Paths of outputs kept for the next task",
    "unchecked": "What still needs checking",
    "questions": "Questions for the lead",
    "handoff": "What the next member needs to know",
}


def schema(base):
    """Extend a fresh schema for ordinary team members only."""
    base["description"] += (
        " Say what is done, findings, files, unchecked work, questions and handoff. "
        "Use status question if you need the lead's answer before continuing."
    )
    properties = base["input_schema"]["properties"]
    properties["status"] = {"type": "string", "enum": ["done", "partial", "question"]}
    for name, description in DETAILS.items():
        properties[name] = {"type": "string", "maxLength": 500, "description": description}
    return base


def collect(payload):
    """Normalize optional details before the regular validator checks the summary."""
    if not isinstance(payload, dict):
        return payload, {}
    data = dict(payload)
    status = data.pop("status", None)
    details = {}
    for name in DETAILS:
        value = data.pop(name, None)
        if isinstance(value, str) and value.strip():
            details[name] = redact_output(value.strip())[:500]
    if status in ("partial", "question"):
        data["incomplete"] = True
        if not data.get("blocked_reason"):
            data["blocked_reason"] = details.get("questions") or details.get("unchecked") or "Needs follow-up."
    if details or status:
        details["status"] = ("question" if status == "question" else "partial") if data.get("incomplete") else "done"
    return data, details


def summary(report, limit=1500):
    """Bound the fields before the inbox's own limit. A long finding cannot hide a blocking question."""
    files = report.get("files")
    if isinstance(files, list):
        files = ", ".join(str(name) for name in files[:8])
    fields = [
        ("Status", report["status"]),
        ("Question", report.get("questions") or report.get("blocked_reason")),
        ("Files", files),
        ("Unchecked", report.get("unchecked")),
        ("Handoff", report.get("handoff")),
    ]
    lines = [f"{label}: {text[:190]}" for label, text in fields if isinstance(text, str) and text]
    if report.get("summary"):
        lines.append(f"Result: {report['summary']}")
    for key, label, count in (("findings", "Findings", 5), ("next_actions", "Next", 3)):
        values = report.get(key)
        if isinstance(values, list) and values:
            lines.append(f"{label}: " + " ".join(str(v) for v in values[:count]))
    return "\n".join(lines)[:limit]
