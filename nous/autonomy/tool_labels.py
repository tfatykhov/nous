"""F123: a plain label for each tool, as the dashboard names it. Every tool of ``TOOL_CLASSES`` has one (a test holds
the two equal); a tool of a connected service has none and is named as its server names it."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

TOOL_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "bash": "Run commands",
        "box_keep": "Keep a file from the sandbox",
        "box_run": "Run commands in the sandbox",
        "browser_task": "Use a website in a browser",
        "cache_retrieve": "Read back a long result",
        "cancel_task": "Cancel a task",
        "commit": "Record a commitment",
        "commitment_close": "Close a commitment",
        "complete_initiation": "Finish first-time setup",
        "publish_page": "Publish an offline page",
        "compose_surface": "Build a companion app",
        "create_censor": "Create a censor",
        "dag_create": "Start a workflow",
        "dag_manage": "Manage workflows",
        "db_query": "Read the database",
        "get_procedure": "Read a skill",
        "goal_note": "Note progress on a goal",
        "goal_plan": "Change a goal's plan",
        "heartbeat_check_create": "Create a monitor",
        "heartbeat_check_manage": "Manage monitors",
        "ingest_document": "Store a document",
        "learn_fact": "Remember a fact",
        "learn_skill": "Learn a skill",
        "list_decisions": "Read decisions",
        "list_tasks": "List tasks and their results",
        "propose_action": "Propose an action",
        "push_surface": "Show a companion card",
        "read_file": "Read files",
        "ready_for_review": "Send the team's work to review",
        "task_drop": "Drop a team task that failed",
        "read_goal_file": "Read a file of a goal's task",
        "read_skill": "Read a skill, as a team member",
        "recall_deep": "Read memory",
        "record_decision": "Record a decision",
        "resolve_decisions": "Resolve decisions",
        "resolve_intention": "End a decision turn",
        "run_python": "Run Python",
        "schedule_task": "Schedule a task",
        "read_email": "Read mail",
        "send_email": "Send mail",
        "send_file": "Send a file to chat",
        "message_nous": "Write to another person's Nous",
        "spawn_sync": "Start a task and wait",
        "spawn_task": "Start a task",
        "store_identity": "Change the identity",
        "ask_with_card": "Ask a question",
        "show_web_media": "Show web media",
        "show_chart": "Draw a chart",
        "submit_final_report": "Report the result",
        "task_assign": "Give a member a task",
        "ask_nous": "Ask Nous for help",
        "team_status": "Read how the team's tasks stand",
        "web_fetch": "Read a web page",
        "web_search": "Search the web",
        "write_file": "Write files",
    }
)


def tool_label(name: str) -> str:
    """The tool's label, or its name when it has none."""
    return TOOL_LABELS.get(name, name)
