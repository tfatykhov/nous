"""Read literal deletion targets without evaluating the supplied code."""

import ast
import os
import re
from pathlib import Path

from nous.cognitive import bash_side_effect as shell
from nous.team_task import session_folder

UNKNOWN = ("cannot_tell", "dynamic_target")
SCRIPT = ("cannot_tell", "script")
WIDE = ("stop", "wide_pattern")
PROTECTED = ("stop", "protected_folder")


def connected_delete(name):
    # Split snake_case, kebab-case and camelCase without matching the tail of "profile".
    words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", name).lower()))
    return bool(words & {"delete", "remove", "trash", "unlink"}) and any(
        word.removesuffix("s") in {"file", "folder", "directory", "document", "attachment"} or word == "directories"
        for word in words
    )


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
    temp = Path("/tmp")
    if (
        real in (Path("/"), Path.home(), workspace, temp)
        or ".git" in real.parts
        or (real / ".git").exists()
        or real in workspace.parents
    ):
        return PROTECTED
    literal = Path(os.path.abspath(path))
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
        if folder in literal.parents:
            return "stop", "link_outside"
    if temp in literal.parents and workspace not in literal.parents:
        if temp not in real.parents:
            return "stop", "link_outside"
        if workspace not in real.parents:
            return "allow", "system_temp"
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
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                module = node.module if isinstance(node, ast.ImportFrom) else item.name
                aliases[item.asname or item.name] = (module, item.name)
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute):
            obj = getattr(fn.value, "id", None)
            module, name = aliases.get(obj, (obj, None))[0], fn.attr
        else:
            module, name = aliases.get(getattr(fn, "id", None), (None, None))
        if module == "subprocess" and name in (
            "run",
            "Popen",
            "call",
            "check_call",
            "check_output",
            "getoutput",
            "getstatusoutput",
        ):
            yield UNKNOWN
            continue
        if name in ("chdir", "fchdir"):
            path = node.args[0] if node.args else None
            if cwd and isinstance(path, ast.Constant) and isinstance(path.value, str):
                cwd = cwd / path.value
            else:
                cwd = None
        if name not in ("remove", "unlink", "rmdir", "removedirs", "rmtree"):
            continue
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


def _commands(command):
    # Use the existing shell reader but retain the wrapper words. xargs supplies
    # additional arguments at run time even when the rest of the command is literal.
    text, _ = shell._split_heredocs(command)
    tokens = shell._lex(text)
    if tokens is None:
        raise ValueError("Unreadable shell input")
    words = []
    redirect = False
    for token, operator in tokens:
        if not operator:
            if not redirect:
                words.append(token)
            redirect = False
            continue
        for op in shell._OPERATOR.findall(token):
            redirect = op in shell._INPUT_REDIRECTS or op in shell._OUTPUT_REDIRECTS or op == ">&"
            if not redirect and words:
                yield words
                words = []
    if words:
        yield words


def _shell(command, cwd, check, depth=0):
    if depth > 3:
        yield UNKNOWN
        return
    for words in _commands(command):
        start = shell._command_start(words)
        if start is None:
            continue
        program, *args = words[start:]
        name = Path(program).name.lower()
        if name == "git":
            while len(args) >= 2 and args[0] in ("-C", "-c", "--git-dir", "--work-tree"):
                args = args[2:]
        paths = [arg for arg in args if not arg.startswith("-")]
        if name in ("cd", "set-location"):
            cwd = cwd / paths[0] if cwd and paths and not re.search(r"[$`~*]", paths[0]) else None
        elif name in ("rm", "rmdir", "unlink", "remove-item", "del", "erase", "rd"):
            if any(Path(word).name == "xargs" for word in words[:start]):
                yield UNKNOWN
                continue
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
