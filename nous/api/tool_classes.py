"""Every tool's risk class, declared once (harness Phase 2a).

A leaf module: no imports from the rest of ``nous``, so the ledger, ActionGate,
the claim verifier and the runner can all read it at import time. Registration
happens later and conditionally in ``main.py``; ``tests/test_tool_classes.py``
fails if any ``dispatcher.register("<name>", ...)`` has no entry here.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal

SideEffect = Literal["none", "write", "external", "irreversible"]
Ingress = Literal["none", "outside"]


@dataclass(frozen=True)
class ToolClass:
    side_effect: SideEffect   # a level: none < write < external < irreversible
    spawns: bool = False      # starts other agent work: a subtask, schedule, check or DAG
    compensable: bool = False  # P2.8: a compensator can undo a successful call
    ingress: Ingress = "none"  # "outside": its result can carry text from outside (the web, a document)
    # F123, what a tool list may not mix. Stated per tool in TOOL_CLASSES from what its handler returns and sends, with
    # no default: None is a class nobody stated it for, which counts as True (worker_options.reach).
    reads_private: bool | None = None  # it reads the owner's private things: memory, a file, a connected account
    sends_out: bool | None = None  # it can carry text to somewhere the owner does not control


_READ = ToolClass("none")
_READ_OUT = ToolClass("none", ingress="outside")
_WRITE = ToolClass("write")
_WRITE_OUT = ToolClass("write", ingress="outside")
_WRITE_C = ToolClass("write", compensable=True)
_SPAWN = ToolClass("write", spawns=True)
# A parent that spawned work receives what it found, web-derived results included.
_SPAWN_OUT = ToolClass("write", spawns=True, ingress="outside")
_EXTERNAL = ToolClass("external")
# A tool of an external MCP server (``mcp__<server>__<tool>``): it reaches another host, and its result is that
# server's text (and, when the owner turned its images switch on, its images as encoded again here). Every such
# name has this class, registered or not; the server's own annotations never change it.
MCP_TOOL_PREFIX = "mcp__"
# Real MCP server names start with an alphanumeric. This namespace is reserved for host-run services.
SANDBOX_SERVICE_PREFIX = "mcp__-svc__"
_MCP = ToolClass("external", ingress="outside", reads_private=True, sends_out=True)


# F125: the tools of the separate box (nous/api/box_tools.py), for a team task's run whose list names one.
BOX_TOOLS: frozenset[str] = frozenset({"box_run", "box_keep"})
# F124: a file of a task's folder of the goal (nous/goals/team_work.py), for a team task's run only.
READ_GOAL_FILE = "read_goal_file"
# A skill Nous has, for a team task's run only (nous/goals/team_work.py).
READ_SKILL = "read_skill"
# The tools only a team task's run is offered and may call.
MEMBER_ONLY_TOOLS: frozenset[str] = frozenset({READ_GOAL_FILE, READ_SKILL})


def _reach(cls: ToolClass, *, private: bool, out: bool) -> ToolClass:
    return replace(cls, reads_private=private, sends_out=out)


TOOL_CLASSES: Mapping[str, ToolClass] = MappingProxyType({
    # reads
    "recall_deep": _reach(_READ, private=True, out=False),
    "read_file": _reach(_READ, private=True, out=False),  # a file of the workspace
    "get_procedure": _reach(_READ, private=True, out=False),  # a stored procedure, learned ones included
    "web_search": _reach(_READ_OUT, private=False, out=True),
    "read_email": _reach(_WRITE_OUT, private=True, out=True),  # IMAP queries and optional workspace files
    "web_fetch": _reach(_READ_OUT, private=False, out=True),
    "list_tasks": _reach(_READ, private=True, out=False),  # other tasks' results
    "cache_retrieve": _reach(_READ_OUT, private=False, out=False),  # a result this session's own tools returned
    # its own task's folder and those of its session's online tasks, whose files can hold text from outside
    READ_GOAL_FILE: _reach(_READ_OUT, private=False, out=False),
    # a skill-tagged procedure, never one on the owner's private list
    READ_SKILL: _reach(_READ, private=False, out=False),
    "list_decisions": _reach(_READ, private=True, out=False),
    # read-only SQL as its own login, which PostgreSQL holds to SELECT on a fixed list
    "db_query": _reach(_READ, private=True, out=False),
    # injected via extra_tools in hardened subtasks
    "ask_with_card": _reach(_READ, private=False, out=False),  # owner chat only
    "show_web_media": _reach(_READ, private=False, out=False),  # local display; a separate web_fetch gets pictures
    "show_chart": _reach(_READ, private=False, out=False),  # owner chat only
    "submit_final_report": _reach(_READ, private=False, out=False),
    # local writes — compensable where a compensator exists. heartbeat_check_manage
    # is compensable for action="disable" with no active run ONLY: see is_compensable_call.
    "write_file": _reach(_WRITE_C, private=False, out=False),
    "learn_fact": _reach(_WRITE, private=True, out=False),  # answers with the stored fact it contradicts
    "record_decision": _reach(_WRITE, private=False, out=False),
    "create_censor": _reach(_WRITE, private=False, out=False),
    "store_identity": _reach(_WRITE, private=False, out=False),
    "learn_skill": _reach(_WRITE_OUT, private=False, out=True),  # fetches the address it is given
    "complete_initiation": _reach(_WRITE, private=False, out=False),
    "cancel_task": _reach(_WRITE, private=True, out=False),  # an ambiguous id is answered with the tasks it matches
    "heartbeat_check_manage": _reach(_WRITE_C, private=True, out=False),  # lists the checks and what they do
    "ingest_document": _reach(_WRITE_OUT, private=False, out=False),
    "resolve_decisions": _reach(_WRITE_C, private=False, out=False),
    "push_surface": _reach(_WRITE, private=False, out=False),
    "publish_page": _reach(_WRITE, private=True, out=True),
    "compose_surface": _reach(_WRITE, private=True, out=True),  # reads memory, can run a script, can store a task
    "dag_manage": _reach(_WRITE, private=True, out=False),  # other work's results
    # F111: a ledger row with a deadline. _WRITE, not _SPAWN: it starts no work, so every context may call it.
    "commit": _reach(_WRITE, private=False, out=False),
    "commitment_close": _reach(_WRITE, private=False, out=False),
    # F099: a continuation's decision and its staged proposals, injected per turn via extra_tools (never
    # registered); classified so the ledger and the internal_only rules read one table.
    "resolve_intention": _reach(_WRITE, private=False, out=False),
    "propose_action": _reach(_WRITE, private=False, out=False),
    # F114: a goal session's decision turn records its progress (per-turn extra tools, never registered).
    "goal_note": _reach(_WRITE, private=False, out=False),
    "goal_plan": _reach(_WRITE, private=False, out=False),
    # F124: a coordinator gives a member a task, and reads how its tasks stand (per-turn extra tools, the same way).
    "ask_nous": _reach(_SPAWN, private=False, out=False),
    "task_assign": _reach(_SPAWN, private=False, out=False),
    "team_status": _reach(_READ, private=False, out=False),
    # The team review: the coordinator declares the finished work ready, and the harness freezes it for review.
    "ready_for_review": _reach(_WRITE, private=False, out=False),
    "task_drop": _reach(_WRITE, private=False, out=False),  # the lead drops a task that ended without its work
    "run_python": _reach(_WRITE, private=True, out=True),  # the floor; code that reaches the network is external
    "bash": _reach(_WRITE, private=True, out=True),  # the floor; classify_side_effect reads the command itself
    # start other agent work — NOT compensable: cancelling a schedule or check
    # after it fired does not undo the work it already spawned
    "spawn_task": _reach(_SPAWN_OUT, private=True, out=True),  # an inline call returns the task's result
    "spawn_sync": _reach(_SPAWN_OUT, private=True, out=True),
    "schedule_task": _reach(_SPAWN, private=False, out=True),
    "heartbeat_check_create": _reach(_SPAWN, private=False, out=True),
    "dag_create": _reach(_SPAWN_OUT, private=False, out=True),
    # leave the host — NOT compensable (cannot unsend)
    "send_file": _reach(_EXTERNAL, private=True, out=True),  # reads the file it sends
    "send_email": _reach(_EXTERNAL, private=True, out=True),  # reads the files it attaches
    # another person's Nous: notes come from there, text goes there; its two reading actions are rated in
    # classify_side_effect
    "message_nous": _reach(ToolClass("external", ingress="outside"), private=True, out=True),
    # F125: a command in the separate box, and a file of it: what is there can be sent, so both state sends_out
    "box_run": _reach(_WRITE_OUT, private=False, out=True),
    "box_keep": _reach(_WRITE_OUT, private=False, out=True),
    # F100: acts on live websites
    "browser_task": _reach(ToolClass("external", ingress="outside"), private=False, out=True),
})

# Python that opens a connection to another host: a network module imported
# or used (`requests.get`, `socket.socket` -- not the English word in a
# string), a connection helper, a URL literal, or a network program run
# through a shell. Errs toward external by design: a URL in a comment counts,
# even when nothing is sent.
_NETWORK_MODULES = (
    r"(?:smtplib|requests|httpx|aiohttp|urllib3?|http\.client|socket|ssl|ftplib|paramiko|telnetlib"
    r"|imaplib|poplib|nntplib|websockets?|pycurl|xmlrpc\.client)")
_NETWORK_CODE = re.compile(
    r"^[^\S\n]*(?:import|from)\s+" + _NETWORK_MODULES + r"\b"        # import smtplib / from urllib.request import
    r"|^[^\S\n]*from\s+http\s+import\b"                               # from http import client
    r"|\b" + _NETWORK_MODULES + r"\."                            # requests.get(...), socket.socket()
    r"|\b(?:open_connection|create_connection|create_server)\("  # asyncio / socket helpers
    r"|https?://|\bapi\.telegram\.org\b"
    r"|\b(?:curl|wget|ssh|scp|sftp|rsync|telnet)\b",             # a network program run by the script
    re.MULTILINE)


@dataclass(frozen=True)
class McpIdentity:
    """Which server and which of its tools a registered MCP client tool is: the server's row id (``server_id``), the
    SHA-256 of the server's full URL (``url_sha256``, never the URL itself) and the server's own name for the tool
    (``remote_tool``). Two identities are equal when these three are; ``server_name`` and ``server_host`` are for
    showing it and are not compared."""

    server_id: uuid.UUID
    url_sha256: str
    remote_tool: str
    server_name: str = field(default="", compare=False)
    server_host: str = field(default="", compare=False)

    def token(self) -> str:
        """Return the persisted grant fingerprint for this exact tool identity."""
        raw = f"{self.server_id}\n{self.url_sha256}\n{self.remote_tool}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# The MCP client's tools that are registered now, each with its server's "available to background work" switch.
# Filled by nous.mcp_client's manager through note_mcp_tool / forget_mcp_tool; read by refuse_denylist and the
# runner's MCP floor. A dict, not the frozen table above: the set changes when the manager starts and closes.
_MCP_TOOLS: dict[str, bool] = {}
_MCP_READ_ONLY: set[str] = set()
# The identity of each registered MCP client tool the manager named one for (note_mcp_tool's ``identity``).
_MCP_IDENTITIES: dict[str, McpIdentity] = {}


GOOGLE_READ_TOOLS = {
    "gmail": {"get_draft", "get_message", "get_thread", "list_drafts", "list_labels", "search_threads"},
    "google-calendar": {"get_event", "list_calendars", "list_events", "search_events"},
}


def google_tool(name: object) -> bool:
    return isinstance(name, str) and name.startswith(("mcp__gmail__", "mcp__google-calendar__"))


def tool_class(name: str) -> ToolClass | None:
    """The declared class, or None for a tool nobody classified. Any ``mcp__`` name is external with outside
    ingress."""
    if isinstance(name, str) and name.startswith(MCP_TOOL_PREFIX):
        return _MCP
    return TOOL_CLASSES.get(name)


def note_mcp_tool(
    name: str, *, background: bool, identity: McpIdentity | None = None, read_only: bool = False
) -> None:
    """Record that the MCP client registered ``name``; ``background`` is its server's background switch and
    ``identity`` which server and remote tool it is (None: none is known, and any earlier one is dropped)."""
    if not name.startswith(MCP_TOOL_PREFIX):
        raise ValueError(f"{name!r} is not an MCP client tool name")
    _MCP_TOOLS[name] = background
    if read_only:
        _MCP_READ_ONLY.add(name)
    else:
        _MCP_READ_ONLY.discard(name)
    if identity is None:
        _MCP_IDENTITIES.pop(name, None)
    else:
        _MCP_IDENTITIES[name] = identity


def forget_mcp_tool(name: str) -> None:
    """Record that the MCP client no longer has ``name`` registered (no error when it never had)."""
    _MCP_TOOLS.pop(name, None)
    _MCP_READ_ONLY.discard(name)
    _MCP_IDENTITIES.pop(name, None)


def background_mcp_names() -> tuple[str, ...]:
    """Currently registered background tools with a verifiable server identity."""
    return tuple(name for name in _MCP_IDENTITIES if _MCP_TOOLS.get(name))


def mcp_tool_read_only(name: str) -> bool:
    return name in _MCP_TOOLS and name in _MCP_READ_ONLY


def mcp_tool_background(name: str) -> bool | None:
    """The background switch of a registered MCP client tool, or None when ``name`` is not one."""
    return _MCP_TOOLS.get(name)


def mcp_tool_identity(name: str) -> McpIdentity | None:
    """The identity of a registered MCP client tool, or None when ``name`` is not one or has none."""
    return _MCP_IDENTITIES.get(name)


def is_compensable_call(name: str, tool_input: Mapping[str, object]) -> bool:
    """True when THIS call can be undone. ``heartbeat_check_manage`` is
    compensable only for ``action="disable"`` (compared exactly as the handler
    does): enable/update/delete re-arm or rewrite a check's future runs, which
    a snapshot cannot take back. A disable is undoable only while the check
    has no active run -- cancelling one cannot be undone -- which is decided
    at dispatch, not here: ``DynamicCheckLoader.manage_check`` refuses it in an
    undoable context and records no revertible state anywhere else. Nor is the
    disable of a DAG node's check compensable -- the DAG loop reads it as that
    node's completion -- which needs the database, so the runner's snapshot
    gate (``AgentRunner._capture_compensation_snapshot``) decides it."""
    cls = TOOL_CLASSES.get(name)
    if cls is None or not cls.compensable:
        return False
    if name == "heartbeat_check_manage":
        return tool_input.get("action") == "disable"
    return True


def code_reaches_network(code: str) -> bool:
    """True when Python source can open a connection to another host."""
    return bool(_NETWORK_CODE.search(code))


def refuse_denylist() -> frozenset[str]:
    """Tools an F078 refuse-tier censor strips: everything that is not a read, the registered MCP tools included."""
    return frozenset(name for name, cls in TOOL_CLASSES.items() if cls.side_effect != "none") | frozenset(_MCP_TOOLS)
