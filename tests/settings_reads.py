"""Where each ``Settings`` field is read, by AST (settings to UI, Phase 0a gate). A test helper, not a test.

``scan()`` classes every read of a field off a settings receiver as a start read (the value is copied once, so a change
set in place reaches it only after a restart) or a live one, collects the fields read off a fresh ``Settings()`` (it
never sees a stored value), and lists the dynamic ``getattr``/``setattr`` sites it cannot resolve. ``problems()`` says
why a registered key may not be stored, or not as it is registered. The scan is a tripwire, not proof: the runtime
test per key (Phase 2) is the authority.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, get_origin

from nous.config import Settings

ROOT = Path(__file__).resolve().parents[1]
FIELDS: frozenset[str] = frozenset(Settings.model_fields)
# Each field's env variable: a string constant naming one is read from (or handed to) the process env, which a
# stored value never reaches.
ENV_NAMES: dict[str, str] = {
    (f.validation_alias if isinstance(f.validation_alias, str) else f"NOUS_{name.upper()}"): name
    for name, f in Settings.model_fields.items()
}

# The names that hold the shared Settings, as the receiver's source text.
RECEIVERS = frozenset({"settings", "self._settings", "self.settings", "s", "_settings", "router._settings"})

# Non-constant getattr/setattr on a receiver, reviewed: each reaches LIMITS or ENTRIES keys or one named constant;
# only the store's own sites reach SETTINGS keys (it is their writer, not a reader that copies them). Keyed by file and
# enclosing function, so moving a line keeps it allowed.
DYNAMIC_ALLOWLIST = frozenset(
    {
        ("nous/llm/directory.py", "Directory.__init__"),  # fixed SETTING and LIMITS, host defaults only
        ("nous/brain/rebuild.py", "Rebuild.publish"),  # fixed search cutoffs, excludes the active Settings editor
        ("nous/llm/directory.py", "Directory.publish"),  # same fixed keys after an owner save
        ("nous/api/goal_routes.py", "sandbox_of"),  # sandbox.MAKE_KEY, an entry
        ("nous/api/rest.py", "create_app._apply_heartbeat_config"),  # writes heartbeat_* by PUT /heartbeat/config
        ("nous/autonomy/sandbox.py", "may_make"),  # MAKE_KEY
        ("nous/autonomy/store.py", "AutonomyStore.__init__"),  # LIMITS and SETTINGS keys, the host's values
        ("nous/autonomy/store.py", "AutonomyStore._set"),  # LIMITS and SETTINGS keys, the store's own apply
        ("nous/autonomy/store.py", "AutonomyStore.entry_value"),  # ENTRIES and SETTINGS keys, read for the screen
        ("nous/autonomy/store.py", "AutonomyStore.effective"),  # LIMITS keys
        ("nous/autonomy/tool_guard.py", "owner_send_tools"),  # OWNER_SEND_NEEDS, entries
        ("nous/goals/store.py", "GoalStore.change_sandbox"),  # MAKE_KEY
        ("nous/goals/team.py", "starting"),  # _STARTING, LIMITS keys
    }
)

# Start reads the store keeps up to date through an on_apply hook, as (field, file, function): each permanent check
# copies its interval when it is built, and main._hook_check_intervals pushes every later change to the running check.
HOOKED_START_READS = frozenset(
    {
        ("a2ui_page_cards_enabled", "nous/a2ui/page_publish.py", "register_page_tool"),
        ("heartbeat_health_interval", "nous/heartbeat/checks.py", "HealthCheck.__init__"),
        ("heartbeat_self_initiated_interval", "nous/heartbeat/checks.py", "SelfInitiatedCheck.__init__"),
    }
)
# Env names a file uses only as the cache key of a fresh Settings the app never reads, as (field, file): the search
# resolvers take the shared Settings when the app registered one (evals and CLIs have none).
ENV_NAME_ALLOWLIST = frozenset({("vector_weight", "nous/heart/search.py"), ("rrf_k", "nous/heart/search.py")})

# A start-style function runs once at start: every read in its own body (an if test, a local handed to range or
# create_task, a constructor argument) is a start read. Per-call builders (build_prompt, DAGStore.create) are not.
# shortcut: by name, not by call graph; a start function with another name is missed (the probe and the runtime
# test per key cover it), a per-call function that matches is refused too eagerly.
_START_FN = re.compile(
    r"^_?(start|configure|setup|install|wire|register)(_|$)"
    r"|^_?(build|make|create)_\w*(routes|app|client|adapter|reconciler|judge|pool|runner|tools)$"
)
_LOOPS = re.compile(r"^_?(start|run|serve|loop)(_|$)|_loop$")
_LOG_CALL = re.compile(r"^_?(logger|log|logging)\.(debug|info|warning|warn|error|exception|critical)$")
# shortcut: an env is a dict literal or an item set on a mapping named env/check_env/environ; an env built another
# way is missed, upgrade if a subprocess hand-off turns up that way.
_ENV = re.compile(r"(^|_)env(iron(ment)?)?$", re.I)
_FOREVER = re.compile(r"stop|closed|shutdown|running|cancel", re.I)
_CACHE_DECORATORS = {"lru_cache", "cache"}
_CONFIG_DECORATORS = {"property", "cached_property", "computed_field", "model_validator", "field_validator"}
_SHARED = ("nous/main.py", "main")  # builds the one shared Settings


@dataclass(frozen=True)
class Read:
    field: str
    file: str
    func: str  # dotted name of the enclosing function, "<module>" outside one
    line: int
    start: str = ""  # why the value is copied at start; "" = read at each use


@dataclass
class Scan:
    reads: list[Read] = field(default_factory=list)
    fresh: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # field -> {"file::func"}
    dynamic: list[str] = field(default_factory=list)  # unallowlisted "file::func:line"
    allowed: list[tuple[str, str]] = field(default_factory=list)  # allowlisted sites seen
    env_named: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # field -> files naming its env
    forced: set[str] = field(default_factory=set)  # fields a Settings validator writes (a cascade)
    validated: set[str] = field(default_factory=set)  # fields a Settings validator reads or is declared on

    def start_reads(self, key: str) -> list[Read]:
        return [r for r in self.reads if r.field == key and r.start]


def _name(node: ast.AST) -> str:
    """The last name of a callee or decorator: ``functools.lru_cache(maxsize=1)`` -> ``lru_cache``."""
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _fstring_fields(node: ast.JoinedStr) -> set[str]:
    """``f"heartbeat_{short}"`` -> every field the pattern can name."""
    parts = [re.escape(v.value) if isinstance(v, ast.Constant) else ".+" for v in node.values]
    pattern = re.compile("".join(parts))
    return {f for f in FIELDS if pattern.fullmatch(f)}


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    names = [a.arg for a in fn.args.posonlyargs + fn.args.args]
    return names[1:] if names[:1] in (["self"], ["cls"]) else names


def _fields_off(tree: ast.AST, holders: set[str]) -> set[str]:
    """Fields read off any of ``holders`` (receiver source texts) in ``tree``."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr in FIELDS and ast.unparse(n.value) in holders:
            out.add(n.attr)
        elif isinstance(n, ast.Call) and _name(n.func) == "getattr" and len(n.args) >= 2:
            if ast.unparse(n.args[0]) in holders and isinstance(n.args[1], ast.Constant) and n.args[1].value in FIELDS:
                out.add(n.args[1].value)
    return out


def _runs_forever(fn: ast.AST) -> bool:
    """A ``while True`` or ``while not stopped`` loop in ``fn`` itself (not in a nested function)."""
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        n = todo.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        if isinstance(n, ast.While) and (
            (isinstance(n.test, ast.Constant) and n.test.value) or _FOREVER.search(ast.unparse(n.test))
        ):
            return True
        todo.extend(ast.iter_child_nodes(n))
    return False


def _is_fresh(node: ast.AST | None, factories: set[str], shared_ok: bool = False) -> bool:
    """A new ``Settings()``, from a factory, or ``x or Settings()``. Where ``shared_ok`` (read at each call, after
    ``create_components`` registered the app's object), ``shared_settings() or Settings()`` is that shared object, so it
    is not fresh; at import, in ``__init__``, in a cached or start-style function it may run before the registration
    and keep the fresh copy."""
    if isinstance(node, ast.Call):
        return _name(node.func) in ("Settings", "_Settings") or _name(node.func) in factories
    if isinstance(node, ast.BoolOp):
        first = node.values[0]
        shared = isinstance(first, ast.Call) and _name(first) == "shared_settings"
        if shared_ok and shared and isinstance(node.op, ast.Or):
            return False
        return any(_is_fresh(v, factories, shared_ok) for v in node.values)
    if isinstance(node, ast.IfExp):
        return _is_fresh(node.body, factories, shared_ok) or _is_fresh(node.orelse, factories, shared_ok)
    return False


def _per_call(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Runs at each call, after start: not ``__init__``, not cached, not start-style."""
    cached = any(_name(d) in _CACHE_DECORATORS for d in fn.decorator_list)
    return fn.name not in ("__init__", "__post_init__") and not cached and not _START_FN.match(fn.name)


class _Frame:
    def __init__(self, name: str, node: ast.AST | None, kind: str) -> None:
        self.name, self.node, self.kind = name, node, kind
        self.flags: list[str] = []  # what the current expression feeds: self_capture, env, local, loop
        self.cached = kind == "def" and any(_name(d) in _CACHE_DECORATORS for d in node.decorator_list)  # type: ignore[union-attr]
        self.has_loop = kind == "def" and _runs_forever(node)  # type: ignore[arg-type]
        self.local: set[str] = set()  # the local names the current expression is assigned to


class _Visitor(ast.NodeVisitor):
    def __init__(self, rel: str, out: Scan, defs: dict[str, list[ast.AST]], factories: set[str]) -> None:
        self.rel, self.out, self.defs, self.factories = rel, out, defs, factories
        self.frames = [_Frame("<module>", None, "module")]

    # --- scopes -------------------------------------------------------------------------------------------------
    def _qual(self) -> str:
        names = [f.name for f in self.frames[1:] if f.kind in ("def", "class")]
        return ".".join(names) or "<module>"

    def _scope(self, node: ast.AST, name: str, kind: str) -> None:
        self.frames.append(_Frame(name, node, kind))
        if kind == "def":
            self._fresh(node)  # type: ignore[arg-type]
        self.generic_visit(node)
        self.frames.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope(node, node.name, "class")

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scope(node, node.name, "def")

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._scope(node, "<lambda>", "lambda")  # a getter: read when called

    def _with(self, flag: str, nodes: Iterable[ast.AST]) -> None:
        flags = self.frames[-1].flags
        flags.append(flag)
        for n in nodes:
            self.visit(n)
        flags.pop()

    # --- what an expression feeds -------------------------------------------------------------------------------
    def visit_Assign(self, node: ast.Assign | ast.AnnAssign) -> None:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if node.value is None:
            return
        root = [t.value if isinstance(t, ast.Subscript) else t for t in targets]
        if any(isinstance(t, ast.Attribute) and ast.unparse(t.value) == "self" for t in targets):
            flag = "self_capture"
        elif any(_ENV.search(ast.unparse(t)) for t in root) and (
            isinstance(node.value, ast.Dict) or any(isinstance(t, ast.Subscript) for t in targets)
        ):
            flag = "env"
        elif all(isinstance(t, ast.Name) for t in targets):
            flag = "local"
        else:
            flag = ""
        for t in targets:
            self.visit(t)
        frame = self.frames[-1]
        if flag == "local":
            frame.local = {t.id for t in targets}  # type: ignore[attr-defined]
        self._with(flag, [node.value])
        frame.local = set()

    visit_AnnAssign = visit_Assign

    def visit_While(self, node: ast.While) -> None:
        self._with("loop", ast.iter_child_nodes(node))

    def visit_Call(self, node: ast.Call) -> None:
        self._dynamic(node)
        self.visit(node.func)
        if _LOG_CALL.match(ast.unparse(node.func)):  # a value only logged is not captured
            self._with("log", [*node.args, *(kw.value for kw in node.keywords)])
            return
        for n in node.args:
            self.visit(n)
        for kw in node.keywords:
            env = kw.arg in ("env", "environment") and isinstance(kw.value, ast.Dict)  # not env=envelope(...)
            self._with("env" if env else "", [kw.value])

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in FIELDS and ast.unparse(node.value) in RECEIVERS:
            self._record(node.attr, node.lineno)
        self.generic_visit(node)

    def _dynamic(self, node: ast.Call) -> None:
        fn = ast.unparse(node.func)
        if fn not in ("getattr", "setattr", "object.__setattr__") or len(node.args) < 2:
            return
        if ast.unparse(node.args[0]) not in RECEIVERS:
            return
        key, getter = node.args[1], fn == "getattr"
        if isinstance(key, ast.Constant):
            if getter and key.value in FIELDS:
                self._record(key.value, node.lineno)
        elif isinstance(key, ast.JoinedStr):
            for name in _fstring_fields(key) if getter else ():
                self._record(name, node.lineno)
        elif (self.rel, self._qual()) in DYNAMIC_ALLOWLIST:
            self.out.allowed.append((self.rel, self._qual()))
        else:
            self.out.dynamic.append(f"{self.rel}::{self._qual()}:{node.lineno}")

    # --- classing a read ----------------------------------------------------------------------------------------
    def _record(self, name: str, line: int) -> None:
        self.out.reads.append(Read(name, self.rel, self._qual(), line, self._why()))

    def _why(self) -> str:
        frame = self.frames[-1]
        flags = set(frame.flags)
        if "log" in flags:
            return ""
        if frame.kind in ("module", "class"):
            return "at import"
        if frame.kind == "lambda":
            return "env" if "env" in flags else ""
        if frame.name in ("__init__", "__post_init__"):
            return "in __init__"
        if frame.cached:
            return "in a cached function"
        if "self_capture" in flags:
            return "copied to self"
        if "env" in flags:
            return "handed to an env"
        if self.rel == _SHARED[0] and len([f for f in self.frames if f.kind == "def"]) == 1:
            return "in main.py at start"
        if "loop" not in flags:  # a read in a while loop's test or body is made at each pass
            if _START_FN.search(frame.name):
                return "in a start-style function"
            if frame.local and frame.has_loop and _LOOPS.search(frame.name):
                return "captured before a loop"
        return ""

    # --- fresh Settings() ---------------------------------------------------------------------------------------
    def _fresh(self, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        where = (self.rel, self._qual())
        if where == _SHARED:
            return
        factories, ok = self.factories, _per_call(fn)
        holders = {
            ast.unparse(t)
            for n in ast.walk(fn)
            if isinstance(n, (ast.Assign, ast.AnnAssign)) and _is_fresh(n.value, factories, ok)
            for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
        }
        found = _fields_off(fn, holders)
        for n in ast.walk(fn):
            if isinstance(n, ast.Attribute) and n.attr in FIELDS and _is_fresh(n.value, factories, ok):
                found.add(n.attr)  # Settings().x
            if isinstance(n, ast.Call) and (holders or any(_is_fresh(a, factories, ok) for a in n.args)):
                found |= self._escape(n, holders, factories, ok)
        for name in found:
            self.out.fresh[name].add(f"{self.rel}::{self._qual()}")

    def _escape(self, call: ast.Call, holders: set[str], factories: set[str], ok: bool) -> set[str]:
        """Fields the callee reads off a fresh object passed to it.
        shortcut: one call level, matched by function name across nous/; a deeper hand-off is missed (Phase 2's
        runtime test per key is the authority)."""
        passed = [
            (i, None) for i, a in enumerate(call.args) if ast.unparse(a) in holders or _is_fresh(a, factories, ok)
        ]
        passed += [(None, k.arg) for k in call.keywords if k.arg and ast.unparse(k.value) in holders]
        out: set[str] = set()
        for fn in self.defs.get(_name(call.func), []) if passed else []:
            params = _params(fn)  # type: ignore[arg-type]
            for pos, kw in passed:
                param = kw if kw in params else (params[pos] if pos is not None and pos < len(params) else None)
                if param:
                    out |= _fields_off(fn, {param})
        return out


def _factories(tree: ast.Module) -> set[str]:
    """Module functions that return a fresh Settings, directly or through another such function."""
    found: set[str] = set()
    fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    for _ in range(3):
        for fn in fns:
            if any(isinstance(r, ast.Return) and _is_fresh(r.value, found, _per_call(fn)) for r in ast.walk(fn)):
                found.add(fn.name)
    return found


def _settings_class(src: str) -> ast.ClassDef:
    return next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == "Settings")


def _validator_writes(src: str) -> set[str]:
    """Fields a ``Settings`` validator writes (``object.__setattr__(self, "<field>", ...)`` or ``self.<field> = ...``):
    a change to one of them can be undone or forced by construction."""
    out = set()
    for fn in _settings_class(src).body:
        if not isinstance(fn, ast.FunctionDef) or not any(
            _name(d) in ("model_validator", "field_validator") for d in fn.decorator_list
        ):
            continue
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Call)
                and ast.unparse(n.func) == "object.__setattr__"
                and len(n.args) >= 2
                and ast.unparse(n.args[0]) == "self"
                and isinstance(n.args[1], ast.Constant)
            ):
                out.add(n.args[1].value)
            elif isinstance(n, ast.Assign):
                out |= {t.attr for t in n.targets if isinstance(t, ast.Attribute) and ast.unparse(t.value) == "self"}
    return out & FIELDS


def _validator_reads(src: str) -> set[str]:
    """Fields a ``Settings`` validator reads: off ``self`` or ``info.data``, or named in a ``field_validator``."""
    out = set()
    for fn in _settings_class(src).body:
        kinds = ("model_validator", "field_validator")
        validators = [d for d in getattr(fn, "decorator_list", ()) if _name(d) in kinds]
        if not isinstance(fn, ast.FunctionDef) or not validators:
            continue
        out |= _fields_off(fn, {"self"})
        for d in validators:
            if isinstance(d, ast.Call) and _name(d) == "field_validator":
                out |= {a.value for a in d.args if isinstance(a, ast.Constant)}
        for n in ast.walk(fn):
            if isinstance(n, ast.Subscript) and ast.unparse(n.value).endswith(".data"):
                if isinstance(n.slice, ast.Constant):
                    out.add(n.slice.value)
            elif isinstance(n, ast.Call) and ast.unparse(n.func).endswith(".data.get") and n.args:
                if isinstance(n.args[0], ast.Constant):
                    out.add(n.args[0].value)
    return out & FIELDS


def _config_reads(src: str) -> list[Read]:
    """Fields a ``Settings`` property or validator reads: they take effect through construction."""
    cls = _settings_class(src)
    out = []
    for fn in cls.body:
        if isinstance(fn, ast.FunctionDef) and any(_name(d) in _CONFIG_DECORATORS for d in fn.decorator_list):
            for name in sorted(_fields_off(fn, {"self"})):
                out.append(
                    Read(name, "nous/config.py", f"Settings.{fn.name}", fn.lineno, "config.py property/validator")
                )
    return out


def sources(root: Path = ROOT) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in sorted((root / "nous").rglob("*.py"))
    }


def scan(srcs: dict[str, str] | None = None) -> Scan:
    """Scan ``srcs`` (relative path -> source; default: the real ``nous/`` tree)."""
    srcs = sources() if srcs is None else srcs
    trees = {rel: ast.parse(src) for rel, src in srcs.items()}
    defs: dict[str, list[ast.AST]] = defaultdict(list)
    for tree in trees.values():
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs[n.name].append(n)
    out = Scan()
    for rel, tree in trees.items():
        if rel == "nous/config.py":
            out.reads += _config_reads(srcs[rel])
            out.forced = _validator_writes(srcs[rel])
            out.validated = _validator_reads(srcs[rel])
            continue
        _Visitor(rel, out, defs, _factories(tree)).visit(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value in ENV_NAMES:
                out.env_named[ENV_NAMES[n.value]].add(rel)
    return out


def problems(registered: Iterable[Any], found: Scan, preload: set[str]) -> dict[str, list[str]]:
    """Why each registered ``Setting`` may not be stored, or not with its ``applies``; an empty dict is a pass."""
    from nous.autonomy.registry import NEVER_REGISTER, RUNTIME_CONFIG_KEYS

    out: dict[str, list[str]] = {}
    for setting in registered:
        key, why = setting.key, []
        if key not in FIELDS:
            why.append("not a Settings field")
        if key in NEVER_REGISTER:
            why.append("a host control or a switch read before the store load (NEVER_REGISTER)")
        if key in preload:
            why.append("read before the store load")
        if key in found.fresh:
            why.append(f"read by a fresh Settings(): {sorted(found.fresh[key])}")
        env_files = {rel for rel in found.env_named.get(key, ()) if (key, rel) not in ENV_NAME_ALLOWLIST}
        if env_files:
            why.append(f"its env variable is named in {sorted(env_files)}")
        if found.dynamic:
            why.append(f"dynamic getattr/setattr not allowlisted: {found.dynamic}")
        # What the store can hold: a live key or a restart one (saved, applied only at the next start), one no
        # validator writes (cascades come later), of a plain type (a stored null would collide with "None means the
        # server's value").
        if setting.applies not in ("at_once", "restart"):
            why.append(f"applies={setting.applies}: the store sets keys at once or at the next start only")
        hooked = {field for field, _, _ in HOOKED_START_READS}
        if setting.applies == "restart" and (key in RUNTIME_CONFIG_KEYS or key in hooked):
            why.append("applies=restart but it is also written live (RUNTIME_CONFIG_KEYS or an on_apply hook)")
        if key in found.forced:
            why.append("written by a Settings validator (a cascade)")
        # A live save is validated with the restart values of the next start, so a validator over a restart key and
        # another would never check the pair that runs.
        if setting.applies == "restart" and key in found.validated:
            why.append("applies=restart but a Settings validator reads it")
        kind = Settings.model_fields[key].annotation if key in FIELDS else None
        if key in FIELDS and kind not in (bool, int, float, str) and get_origin(kind) is not Literal:
            why.append(f"type {kind} is not bool, int, float, str or a Literal")
        starts = [r for r in found.start_reads(key) if (r.field, r.file, r.func) not in HOOKED_START_READS]
        if setting.applies == "restart" and not starts:
            why.append("applies=restart but nothing copies it at start")
        if setting.applies != "restart" and starts:
            why.append(f"copied at start: {sorted({f'{r.file}::{r.func} ({r.start})' for r in starts})}")
        if why:
            out[key] = why
    return out
