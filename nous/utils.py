"""Shared utility functions for Nous."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
from typing import Any

logger = logging.getLogger(__name__)

# How long kill_process_group waits, after the kill, for the shell and for the
# command's pipes. Killing the whole group closes the pipes and the wait ends
# in milliseconds; the bound is for a process outside the group that still
# holds them, or for a kill the kernel refused.
_KILL_WAIT_SECONDS = 5.0

# The only variables a command the agent runs (bash, a DAG completion check, a run guard) inherits. The process holds
# every API key and the app's database login, which owns the memory and settings tables. GITHUB_TOKEN stays: gh and
# git authenticate through it, and runner.sh hands it to Claude Code jobs (which read their own login from a file),
# as it does CSTP_TOKEN and CSTP_MCP_URL, the decisions server's login and address for the jobs' forge plugin.
# The user a command runs as is NOUS_COMMAND_USER (command_start).
AGENT_COMMAND_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TERM",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        "NO_COLOR",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GH_HOST",
        "GH_REPO",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "NOUS_WORKSPACE_DIR",
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_PLUGIN_SEED_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "HF_HOME",
        "CSTP_TOKEN",
        "CSTP_MCP_URL",
        # Windows only (development): without SYSTEMROOT a child Python cannot start there.
        "SYSTEMROOT",
        "COMSPEC",
        "PATHEXT",
    }
)


def agent_command_env() -> dict[str, str]:
    """The environment of a command the agent runs: the AGENT_COMMAND_ENV variables, plus the db_query tool's
    read-only login as the PG* variables psql reads, when that login is set up (NOUS_READER_DB_PASSWORD)."""
    env = {k: v for k, v in os.environ.items() if k in AGENT_COMMAND_ENV}
    reader_password = os.environ.get("NOUS_READER_DB_PASSWORD", "")
    if reader_password:
        env.update(
            PGHOST=os.environ.get("DB_HOST", "localhost"),
            PGPORT=os.environ.get("DB_PORT", "5432"),
            PGDATABASE=os.environ.get("DB_NAME", "nous"),
            PGUSER=os.environ.get("NOUS_READER_DB_USER", "nous_reader"),
            PGPASSWORD=reader_password,
        )
    return env


def command_user() -> Any:
    """The password entry of the user NOUS_COMMAND_USER names, None when it is empty. An unknown user is an error."""
    name = os.environ.get("NOUS_COMMAND_USER", "").strip()
    if not name:
        return None
    import pwd  # POSIX only

    user = pwd.getpwnam(name)
    if user.pw_uid == 0 or user.pw_gid == 0:
        raise PermissionError("NOUS_COMMAND_USER must have a non-root user and group")
    return user


def command_start(env: dict[str, str], *, keyed_workspace: str | None = None) -> dict[str, Any]:
    """The arguments that start a command the agent runs, with ``env``, as the user NOUS_COMMAND_USER names: that
    user's ids and home, no other groups, and files its group may write (the workspace is shared by group). Empty:
    this process's own user. An unknown user, or a process that may not change its user, is an error at the start
    of the command, never a start as another user."""
    user = command_user()
    if user is None:
        if keyed_workspace is not None:
            raise PermissionError("Saved keys require a separate command user.")
        return {"env": env}
    if os.geteuid() != 0:
        raise PermissionError(f"NOUS_COMMAND_USER is {user.pw_name}, and only root may start a command as that user")
    env = {k: v for k, v in env.items() if k != "HF_HOME"}  # this process's own cache folder
    if keyed_workspace is not None:
        from nous.integrations.command_accounts import current_account

        user = current_account()
        workspace = os.path.realpath(keyed_workspace)
        env.update(
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_0="safe.directory", GIT_CONFIG_VALUE_0=workspace,
            GIT_CONFIG_KEY_1="safe.directory", GIT_CONFIG_VALUE_1=os.path.join(workspace, "*"),
        )
    return {
        "env": {**env, "HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name},
        "user": user.pw_uid,
        "group": user.pw_gid,
        "extra_groups": [],
        "umask": 0o002,
    }


def text_overlap(a: str, b: str) -> float:
    """Word overlap ratio for deduplication.

    Filters words shorter than 3 characters to avoid false positives
    from stop words (the, is, a, in, etc.).

    Returns 0.0-1.0 representing what fraction of the smaller
    text's words appear in the larger text.
    """
    words_a = set(w for w in a.lower().split() if len(w) >= 3)
    words_b = set(w for w in b.lower().split() if len(w) >= 3)
    if not words_a or not words_b:
        return 0.0
    overlap = len(words_a & words_b)
    smaller = min(len(words_a), len(words_b))
    return overlap / smaller


async def _discard(stream: asyncio.StreamReader | None) -> None:
    """Read a stream to its end and throw the data away."""
    while stream is not None and await stream.read(65536):
        pass


def _pid_in_use(pid: int) -> bool:
    """Whether some process has this pid now, whoever it belongs to."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def kill_process_group(proc: asyncio.subprocess.Process, *, even_if_exited: bool = False) -> None:
    """Kill a shell command as a whole, and wait for its shell and its pipes, but not forever.

    ``proc`` must have been started with ``start_new_session=True``, which
    makes its pid its process group. ``proc.kill()`` alone signals only the
    shell: what the shell started runs on and keeps the stdout/stderr pipes
    open, and a ``proc.wait()`` entered before the shell's exit is known
    returns only once those pipes are closed, so the caller would wait for
    the whole command. That holds up to Python 3.12; 3.13 and 3.14 report
    the shell's exit at once in their current releases (3.13.16, 3.14.8;
    CPython gh-119710). It explains only why waiting for the shell alone
    held the caller. This helper waits for the command's pipes as well, so
    its bound and its WARNING do not depend on the interpreter: a process
    outside the group that still holds the pipes runs into the bound on all
    of them.

    By default a shell whose exit is already known (``returncode`` is set)
    is left alone, and so is a job it left running: ``proc.wait()`` returns
    at once for it, so nothing holds the caller, and its pid is no longer
    ours to signal. ``bash_tool`` relies on that: a job that outlived its
    shell survives the timeout of the call that started it.

    With ``even_if_exited=True`` the group is killed all the same. A DAG
    completion check asks for that: it is polled again and again, and a job
    that outlived its shell would otherwise leave one more process and two
    more open pipes behind after every timed-out poll. The group is then
    named by the pid the shell had, and it is signalled only if no process
    has that pid now. The kernel does not give the number to a new process
    while anything of the command is still in the group. A process that has
    it now is therefore a newer one, whose group is not the command's.

    Two ways remain in which that kill reaches a newer group, and both need
    the pid counter to come round to the number: a new group leader is given
    it between the probe and the kill, which are two consecutive system
    calls; or a newer group lives on after its leader has exited and been
    collected. Closing them needs a handle the kernel cannot give out again,
    such as a shell that is not reaped until its group has been killed.
    """
    if proc.returncode is not None and not even_if_exited:
        return
    try:
        if not hasattr(os, "killpg"):  # Windows has no process groups: the shell only
            proc.kill()
        elif proc.returncode is None or not _pid_in_use(proc.pid):
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # nothing is left in the group, or nothing in it may be signalled
    try:
        # Read the pipes to their end while waiting: once communicate() has
        # been cancelled nobody reads them, and asyncio stops watching a pipe
        # that has more than 128 KiB unread, so it would never see it close.
        await asyncio.wait_for(
            asyncio.gather(_discard(proc.stdout), _discard(proc.stderr), proc.wait()),
            timeout=_KILL_WAIT_SECONDS,
        )
    except TimeoutError:
        logger.warning(
            "Shell command (pid %d) had not ended %.1fs after the attempt to kill it: "
            "something it started may still be running and holding its output",
            proc.pid,
            _KILL_WAIT_SECONDS,
        )


# Trailing run of leaked XML tool syntax inside a JSON string arg. The model
# can slip from JSON tool-input into Claude's internal XML tool-call format
# mid-string (observed in prod 2026-07-13: record_decision's description
# string ended with '</description>\n<parameter name="confidence">0.55', so
# the parsed input had no top-level confidence key). Anchored to end-of-string
# so legitimate XML/HTML quoted mid-string is never touched.
#
# The run must END in an UNTERMINATED <parameter> tag. That is the actual
# evidence of a syntax transition: the model stopped emitting JSON and never
# closed what it started. A well-formed '<parameter name="x">v</parameter>' at
# the end of a string is far more likely to be prose QUOTING the format --
# a decision describing this very bug would otherwise have its text truncated
# and a value invented from the example. When the evidence is ambiguous we do
# not guess: salvage declines, and the missing-arg error tells the model to
# re-emit. Being told beats being silently repaired from a quotation.
# Located by a backward walk rather than one combined pattern. A single regex
# has to lead with `\s*`, which forces the engine to retry that greedy run at
# every start position and rescan the suffix -- quadratic. Measured on the
# combined form: 2k spaces 0.10s, 5k 0.62s, 10k 2.50s, 20k 10.78s, all inside
# an async dispatcher, so one whitespace-heavy arg on a call that is missing a
# required key stalls the shared event loop. Each pattern below is anchored at
# `\Z` and led by a literal, so every non-matching start position is rejected
# on its first character and the whole locator is linear.
_XML_LEAK_FINAL = re.compile(r'<parameter\s+name="[^"]+">[^<]*\Z')
_XML_LEAK_COMPLETE = re.compile(r'<parameter\s+name="[^"]+">[^<]*</parameter>\s*\Z')
_XML_LEAK_CLOSER = re.compile(r"</\w+>\s*\Z")


def leaked_markup_start(value: str) -> int | None:
    """Index where the trailing XML-leak run begins, or None if there is none.

    Walks right to left: the final UNTERMINATED tag (the syntax-transition
    evidence -- see the note above), then any complete tags immediately before
    it, then an optional closing tag, then preceding whitespace. Equivalent to
    the old single-regex match, without its backtracking.
    """
    final = _XML_LEAK_FINAL.search(value)
    if final is None:
        return None
    start = final.start()
    # Step to each preceding tag via rfind rather than re-searching the whole
    # prefix. `search(value, 0, start)` rescans from offset zero on every
    # iteration, which is quadratic in the tag count -- measured on that form:
    # 500 tags 0.015s, 1000 0.067s, 2500 0.40s, 5000 (202 KB) 1.67s. rfind
    # walks backward over each gap exactly once, so the whole loop is linear.
    # ("</parameter>" cannot false-match "<parameter" -- the slash is inside.)
    while (cand := value.rfind("<parameter", 0, start)) != -1:
        complete = _XML_LEAK_COMPLETE.match(value, cand, start)
        if complete is None:
            break
        start = cand
    if (closer := _XML_LEAK_CLOSER.search(value, 0, start)) is not None:
        start = closer.start()
    while start > 0 and value[start - 1].isspace():
        start -= 1
    return start


# Retrieval failure text is persisted in `nous_system.retrieval_log.legs`, so it
# is bounded and never carries memory content.
_ERROR_TEXT_MAX = 200


def short_error(exc: BaseException) -> str:
    """The exception's class and the first line of its message, at most 200 chars.

    Only the first line: SQLAlchemy appends ``[SQL: ...]`` and ``[parameters: ...]``
    on later lines, and the parameters can hold the query text or a vector.
    """
    lines = str(exc).strip().splitlines()
    name = type(exc).__name__
    return (f"{name}: {lines[0]}" if lines else name)[:_ERROR_TEXT_MAX]


def note_stage_error(
    stage_errors: dict[str, int] | None,
    stage_error_msgs: dict[str, str] | None,
    key: str,
    exc: BaseException,
    *,
    cause: str | None = None,
) -> None:
    """Count a retrieval stage failure under ``key`` and keep its first error text.

    Either map may be None (the caller did not ask). The first message wins: a
    later failure under the same key is often a consequence of the first.
    ``cause`` goes before the error text when ``exc`` is not this stage's own
    failure (a skip forced by an earlier one). The failure note shows the text's
    first field in brackets, so it then shows ``cause``, not the class.
    """
    if stage_errors is not None:
        stage_errors[key] = stage_errors.get(key, 0) + 1
    if stage_error_msgs is not None:
        text = short_error(exc) if cause is None else f"{cause}: {short_error(exc)}"[:_ERROR_TEXT_MAX]
        stage_error_msgs.setdefault(key, text)
