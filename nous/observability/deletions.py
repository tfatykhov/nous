"""Read literal deletion targets without evaluating the supplied code."""

import ast
import os
import re
import shlex
from pathlib import Path

from nous.team_task import session_folder

UNKNOWN = ("cannot_tell", "dynamic_target")
SCRIPT = ("cannot_tell", "script")
WIDE = ("stop", "wide_pattern")
PROTECTED = ("stop", "protected_folder")


def _target(raw, cwd, workspace, job, remote):
    if remote:
        return "cannot_tell", "remote_target"
    if not isinstance(raw, str) or not raw or any(ch in raw for ch in "$`%") or "\x00" in raw:
        return UNKNOWN
    if raw in ("~", "/", "\\") or re.fullmatch(r"[a-zA-Z]:[/\\]?", raw):
        return PROTECTED
    if any(ch in raw for ch in "*?[]{}"):
        return WIDE
    if raw.startswith("~") or ("\\" in raw and os.name != "nt") or not cwd and not Path(raw).is_absolute():
        return UNKNOWN
    path = (cwd or Path("/")) / raw
    real = path.resolve()
    if (
        real in (Path("/"), Path.home(), workspace)
        or ".git" in real.parts
        or (real / ".git").exists()
        or real in workspace.parents
    ):
        return PROTECTED
    base = workspace / job.path if job else None
    if job and job.closed and real.is_relative_to(base / job.closed):
        return "stop", "outside"
    for folder, reason in ((workspace / "tmp", "temp_folder"), (base, "job_folder")):
        if folder is None:
            continue
        if real == folder:
            return PROTECTED
        if folder in real.parents:
            return "allow", reason
        if folder in Path(os.path.abspath(path)).parents:
            return "stop", "link_outside"
    return "stop", "outside"


def _python(code, cwd, check):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        if re.search(r"\b(unlink|remove|rmdir|removedirs|rmtree)\s*\(", code):
            yield UNKNOWN
        return
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            aliases[node.asname or node.name] = node.name
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else aliases.get(getattr(fn, "id", ""))
        if name in ("chdir", "fchdir"):
            path = node.args[0] if node.args else None
            if cwd and isinstance(path, ast.Constant) and isinstance(path.value, str):
                cwd = cwd / path.value
            else:
                cwd = None
        if name not in ("remove", "unlink", "rmdir", "removedirs", "rmtree"):
            continue
        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
            module = aliases.get(fn.value.id, fn.value.id)
            if name == "remove" and module != "os":
                continue
        arg = next((kw.value for kw in node.keywords if kw.arg == "path"), node.args[0] if node.args else None)
        if arg is None and isinstance(fn, ast.Attribute):
            arg = fn.value
        if isinstance(arg, ast.Call) and getattr(arg.func, "id", None) == "Path" and len(arg.args) == 1:
            arg = arg.args[0]
        if any(k.arg == "dir_fd" for k in node.keywords):
            yield UNKNOWN
        else:
            yield check(arg.value if isinstance(arg, ast.Constant) else None, cwd)


def _shell(command, cwd, check, depth=0):
    if depth > 3:
        yield UNKNOWN
        return
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    parts = []
    for token in [*lex, ";"]:
        if not re.fullmatch(r"[;&|()\n]+", token):
            parts.append(token)
            continue
        if not parts:
            continue
        program, *args = parts
        parts = []
        if program in ("sudo", "command", "exec", "env") and args:
            program, *args = args
        name = Path(program).name.lower()
        if name == "git":
            while len(args) >= 2 and args[0] in ("-C", "-c", "--git-dir", "--work-tree"):
                args = args[2:]
        paths = [arg for arg in args if not arg.startswith("-")]
        if name in ("cd", "set-location"):
            cwd = cwd / paths[0] if cwd and paths and not re.search(r"[$`~*]", paths[0]) else None
        elif name in ("rm", "rmdir", "unlink", "remove-item", "del", "erase", "rd"):
            for path in paths or [None]:
                yield check(path, cwd)
        elif name == "find" and (
            "-delete" in args
            or any(
                k in ("-exec", "-execdir") and Path(v).name in ("rm", "rmdir", "unlink") for k, v in zip(args, args[1:])
            )
        ):
            yield WIDE
        elif (
            name == "git"
            and paths[:1] == ["clean"]
            and not any(a == "--dry-run" or re.fullmatch("-[dfixXq]*n[dfixXq]*", a) for a in args)
        ):
            yield WIDE
        elif name in ("bash", "sh", "zsh", "pwsh", "powershell", "powershell.exe") or program.endswith((".sh", ".ps1")):
            if len(args) >= 2 and args[0].lower() in ("-c", "-lc", "-command"):
                yield from _shell(args[1], cwd, check, depth + 1)
            elif paths or program.endswith((".sh", ".ps1")):
                yield SCRIPT
        elif name.startswith("python") or name.endswith(".py"):
            if len(args) >= 2 and args[0] == "-c":
                yield from _python(args[1], cwd, check)
            elif paths or name.endswith(".py"):
                yield SCRIPT


def deletion(code, workspace, ctx, *, python=False, remote=False):
    root = Path(workspace).resolve()
    job = ctx.write_folder
    if not ctx.one_folder and ctx.root_intention_id:
        job = session_folder(ctx.root_intention_id)

    def check(raw, cwd):
        return _target(raw, cwd, root, job, remote)

    if len(code) > 65536:
        return UNKNOWN
    try:
        results = _python(code, Path.cwd(), check) if python else _shell(code, root, check)
        result = max(results, default=None, key=lambda item: ("allow", "cannot_tell", "stop").index(item[0]))
        if remote and result == WIDE:
            return "cannot_tell", "remote_target"
        return result
    except (ValueError, RecursionError, RuntimeError):
        return UNKNOWN
