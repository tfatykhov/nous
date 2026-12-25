"""F092.1 §4.1: the micro-app grammar — machine-checked, not documented.

Fresh composition without constraints produces a different-looking app every
Friday, which is unusable as a habit. Consistency comes from an enforced
grammar, not from a recipe cache (Q8): every micro-app surface must satisfy
these rules IN ADDITION to schema + structural validation, and a violation
is a compose-repair input or a push rejection — never a rendered surface.

Rules (each yields its own error string, so the repair loop can fix
precisely what broke):

- Fixed skeleton: root is a Column whose children are, in order,
  one AppHeader, zero-or-one StatRow, one to five Section, one AppFooter.
- Depth <= 5.
- Component budget <= 40 nodes.
- Catalog subset: nous-core + basic DISPLAY components only. Input
  components are banned — free text and forms live in the Conversation
  surface, and this lint is what mechanically enforces Q7 (read-only).
- Every Section carries a non-empty title.
- Freshness stamp mandatory: AppHeader.composedAt present (as a data-model
  binding, so app.refresh can update it without touching components).
- No duplicate refs within one children array, and no component referenced
  by two different parents — the renderer's keyed each treats a repeated
  ref as a duplicate key, which is a Svelte crash that takes down the
  whole surface (rev-ui #4; the composer is an LLM).
- No {path} binding nested inside a literal array prop (KeyValueTable rows
  etc.): the renderer resolves the array once and prints each cell raw.
"""

from __future__ import annotations

from typing import Any

MAX_DEPTH = 5
MAX_COMPONENTS = 40
MAX_SECTIONS = 5

# Q7's lint rule: these exist for the Conversation and form surfaces, never
# inside a micro-app. A refine button is not a free-form prompt in disguise.
BANNED_COMPONENTS = frozenset(
    {"TextField", "Slider", "DateTimeInput", "CheckBox", "ChoicePicker"}
)

# nous-core + the basic DISPLAY subset the companion renders (AudioPlayer is
# deliberately unimplemented in the renderer).
ALLOWED_COMPONENTS = frozenset(
    {
        # basic display
        "Text",
        "Image",
        "Video",
        "Icon",
        "Row",
        "Column",
        "List",
        "Card",
        "Tabs",
        "Modal",
        "Divider",
        "Button",
        # nous-core
        "ApprovalPanel",
        "ActionReviewCard",
        "StatTile",
        "KeyValueTable",
        "DecisionCard",
        "ConfidenceMeter",
        "MemoryGraph",
        "DagGraph",
        # F092.1 Phase 3
        "AppHeader",
        "AppFooter",
        "Section",
        "StatRow",
        "Timeline",
        # F094 chart primitives
        "Sparkline",
        "LineChart",
        "BarChart",
        # F096 report vocabulary
        "MetricCard",
        "ScoreCard",
        "DeltaList",
        "DataTable",
        "ChipRow",
    }
)

# F093 §5.1 / F094 §5 — components that are meaningless without their data:
# a chart with no `path` cannot render. A missing/blank `path` is a hard
# error (unlike a Text with no binding, which is merely lazy).
BINDING_MANDATORY = frozenset({"Sparkline", "LineChart", "BarChart"})

_CHILD_KEYS = ("child", "children", "trigger", "content")


def _children_of(component: dict) -> list[str]:
    ids: list[str] = []
    for key in _CHILD_KEYS:
        value = component.get(key)
        if isinstance(value, str):
            ids.append(value)
        elif isinstance(value, list):
            ids.extend(v for v in value if isinstance(v, str))
        elif isinstance(value, dict) and isinstance(value.get("componentId"), str):
            # F093 §6.2 Repeat: a `{componentId, path}` template child. The
            # renderer (Children.svelte) already expands the referenced
            # component over the bound array with a per-item scope; the
            # template child was INVISIBLE here (the "unreachable prior
            # art"), so the reference check and depth walk never saw it.
            ids.append(value["componentId"])
    for tab in component.get("tabs") or []:
        if isinstance(tab, dict) and isinstance(tab.get("child"), str):
            ids.append(tab["child"])
    return ids


# List-valued props whose renderer resolves a {path} on each ITEM, so a nested
# binding there is correct. Every other literal array (KeyValueTable/DataTable/
# DeltaList rows, DataTable columns, Timeline/ChipRow/ScoreCard items,
# LineChart series, ...) is resolved ONCE as a whole and each cell printed with
# toDisplayString — a nested binding renders as the raw JSON `{"path":"price"}`.
#   - Tabs.tabs: TabsView resolves each tab's title.
#   - Button.checks: runChecks resolves each condition (and its args).
# Child keys are skipped too: they hold id refs or a repeat template.
_PER_ITEM_RESOLVED = frozenset({("Tabs", "tabs"), ("Button", "checks")})
# Literal-only array props (schema `type: array`, not a DynamicValue): the
# repair hint cannot be "bind the whole prop".
_LITERAL_ONLY = frozenset({("DataTable", "columns"), ("LineChart", "series")})


def _nested_bindings(value: Any, where: str, depth: int = 0) -> list[str]:
    """Locations of every {path} binding nested inside a literal array prop.

    Mirrors the renderer's isDataBinding: a dict with a string `path` and no
    string `call` (isFunctionCall); extra keys do not disqualify it. `value`
    starts as the array prop itself (depth 0), and only depth >= 2 counts:
    its items are records the renderer reads fields from and never resolves,
    so a row or column with a `path` field (`{"path": "/usr/bin", "size":
    12}`) is data. A call object is walked into, since inside a literal array
    it is printed raw too. Type-guarded throughout — lint runs before schema
    validation and must never raise.
    """
    if isinstance(value, dict):
        if depth >= 2 and isinstance(value.get("path"), str) and not isinstance(value.get("call"), str):
            return [where]
        return [loc for k, v in value.items() for loc in _nested_bindings(v, f"{where}.{k}", depth + 1)]
    if isinstance(value, list):
        return [loc for i, v in enumerate(value) for loc in _nested_bindings(v, f"{where}[{i}]", depth + 1)]
    return []


def _template_children(component: dict) -> list[dict]:
    """The `{componentId, path}` template children of a component (F093 §6.2)."""
    out = []
    for key in _CHILD_KEYS:
        value = component.get(key)
        if isinstance(value, dict) and isinstance(value.get("componentId"), str):
            out.append(value)
    return out


# F093 §6.3 — list-heavy archetypes get a larger budget. MAX_DEPTH stays
# 5 for all (depth is a complexity smell, not an expressiveness need).
# F096 §5 — `report` is a third tier: the reference trend report already
# needs eight panels (goals, movers, four source grids, table, freshness) and
# a method note makes nine, so ledger/briefing's 8 sections had zero headroom.
_ARCHETYPE_CAPS: dict[str, tuple[int, int]] = {
    "ledger": (80, 8),
    "briefing": (80, 8),
    "report": (80, 10),
}
_ROOMY_ARCHETYPES = frozenset(_ARCHETYPE_CAPS)


def caps_for(archetype: str | None) -> tuple[int, int]:
    """(max_components, max_sections) for an archetype. Default 40/5;
    ledger/briefing get 80/8 (a 16-day itinerary or a metrics dashboard
    does not fit 40/5, and Repeat keeps the component count low anyway);
    report gets 80/10."""
    # `in` would hash the value — a non-string archetype (a model emitting an
    # object/array) raises TypeError, which escapes _validate's repair loop and
    # the guaranteed fallback (codex P2). A non-string is simply not roomy.
    if isinstance(archetype, str) and archetype in _ARCHETYPE_CAPS:
        return _ARCHETYPE_CAPS[archetype]
    return MAX_COMPONENTS, MAX_SECTIONS


def lint_micro_app(
    components: list[dict[str, Any]], *, archetype: str | None = None
) -> list[str]:
    """Return every grammar violation (empty list = conforming).

    Operates on the raw component array (the shape BuiltSurface carries and
    the composer emits) so both compose output and refine recomposition run
    through the identical check. ``archetype`` selects the component/section
    caps (F093 §6.3).
    """
    errors: list[str] = []
    by_id = {c.get("id"): c for c in components if isinstance(c, dict)}
    max_components, max_sections = caps_for(archetype)

    if len(components) > max_components:
        errors.append(
            f"component budget exceeded: {len(components)} > {max_components} — "
            "summarize and offer an app.refine drill-down instead"
        )

    for comp in components:
        ctype = comp.get("component", "")
        if ctype in BANNED_COMPONENTS:
            errors.append(
                f"input component {ctype!r} ({comp.get('id')}) is banned in "
                "micro-apps — free text and forms belong to the Conversation surface"
            )
        elif ctype not in ALLOWED_COMPONENTS:
            errors.append(
                f"component {ctype!r} ({comp.get('id')}) is outside the "
                "micro-app catalog subset"
            )
        # Issue #620 gap 2 — the grammar is REFERENCE-based: a `children`
        # array holds component ids. When the model emits inline child
        # OBJECTS instead (a very common LLM failure), `_children_of` filtered
        # them out and nothing complained: no dangling ref (the ref never
        # existed), no depth accounting, no repair error. The section the
        # model believed it filled validated clean and rendered EMPTY, and the
        # pipeline reported success with repairs:0. Accept-and-degrade is the
        # exact class the _validate codex guards were written to remove, so
        # this is a hard error like an unknown theme — not a silent drop.
        for key in _CHILD_KEYS:
            value = comp.get(key)
            if not isinstance(value, list):
                continue
            inline = sum(1 for v in value if not isinstance(v, str))
            if inline:
                errors.append(
                    f"{ctype} {comp.get('id')!r} has {inline} inline child "
                    f"object(s) in `{key}` — children must be component ID "
                    "strings; define each child as its own component and "
                    "reference it by id"
                )
        # Prod 2026-09-05 / 2026-10-17: `rows: [{key, value: {path}}]` passed
        # every gate and shipped cells reading `{"path":"price"}`.
        for prop, value in comp.items():
            if (
                not isinstance(value, list)
                or prop in _CHILD_KEYS
                or (ctype, prop) in _PER_ITEM_RESOLVED
            ):
                continue
            locs = _nested_bindings(value, f"{comp.get('id')}.{prop}")
            if not locs:
                continue
            # One error per prop: a 20-row table with 3 bound cells would
            # otherwise flood the repair prompt with 60 identical lines.
            more = f" (and {len(locs) - 1} more)" if len(locs) > 1 else ""
            if (ctype, prop) in _LITERAL_ONLY:
                fix = f"`{prop}` is literal-only — write each value as a literal string"
            else:
                first = value[0] if isinstance(value[0], dict) else {}
                keys = ", ".join(k for k in first if isinstance(k, str))
                fields = f"{{{keys}}}" if keys else "field"
                fix = (
                    f"Bind the whole prop instead ({prop}: {{path: '<list>'}}) to a "
                    f"source whose records already have the final {fields} "
                    "strings, or show each live value as its own component "
                    "(e.g. a StatTile with value: {path})"
                )
            errors.append(
                f"{locs[0]}{more} is a {{path}} binding inside a literal array — "
                f"this renders as raw JSON. {fix}"
            )
        if ctype == "Section":
            title = comp.get("title")
            if not isinstance(title, str) or not title.strip():
                errors.append(f"Section {comp.get('id')!r} has no title — no anonymous blocks")
        if ctype == "AppHeader" and not comp.get("composedAt"):
            errors.append("AppHeader is missing composedAt — the freshness stamp is mandatory")
        if ctype in BINDING_MANDATORY:
            path = comp.get("path")
            if not isinstance(path, str) or not path.strip():
                errors.append(
                    f"{ctype} {comp.get('id')!r} has no `path` — a chart with no "
                    "bound series is meaningless (F094 §5)"
                )
        if ctype == "Tabs":
            # The prompt teaches "2-5 ALTERNATIVE views"; without this the rule
            # was prompt-only (codex P2) — the vendored basic catalog carries
            # only minItems:1, and a one-tab control is a section with extra
            # chrome while 6+ tabs stop fitting a phone-width tab bar. Enforced
            # HERE rather than the catalog because vendored catalogs are pinned
            # byte-identical (catalogs/VENDORED.md).
            n_tabs = len(comp.get("tabs") or []) if isinstance(comp.get("tabs"), list) else 0
            if not 2 <= n_tabs <= 5:
                errors.append(
                    f"Tabs {comp.get('id')!r} has {n_tabs} tab(s) — use 2-5 "
                    "alternative views; one view is just a Section, and more "
                    "than five do not fit a tab bar"
                )
        if ctype == "LineChart":
            # Data-free arity, so the repair loop leads with THIS clean message
            # instead of the schema's maxItems error — which reads "remove path
            # and series" (both valid) because the failed `series` branch marks
            # them unevaluated, guiding the model to make the app worse (rev-be
            # P2). `minItems:1` in the schema still backstops the empty case.
            n_series = len(comp.get("series") or []) if isinstance(comp.get("series"), list) else 0
            if n_series > 4:
                errors.append(
                    f"LineChart {comp.get('id')!r} declares {n_series} series — max 4"
                )
        if ctype == "DataTable":
            # F096 §7.1 — data-free column checks with type guards at every
            # step: lint runs BEFORE schema validation, so a raise here would
            # escape the repair loop AND the markdown fallback (the class fixed
            # four times already above). The clean messages lead; the schema's
            # maxItems / additionalProperties backstop.
            cols = comp.get("columns")
            if not isinstance(cols, list):
                errors.append(
                    f"DataTable {comp.get('id')!r} columns must be a list of "
                    "{key, label} objects"
                )
            else:
                keys: list[str] = []
                for i, col in enumerate(cols):
                    key = col.get("key") if isinstance(col, dict) else None
                    if not isinstance(key, str) or not key.strip():
                        errors.append(
                            f"DataTable {comp.get('id')!r} column #{i} has no "
                            "non-empty string key"
                        )
                    else:
                        keys.append(key)
                if len(cols) > 6:
                    errors.append(
                        f"DataTable {comp.get('id')!r} has {len(cols)} columns — "
                        "max 6 (a phone-width table)"
                    )
                dupes = sorted({k for k in keys if keys.count(k) > 1})
                if dupes:
                    errors.append(
                        f"DataTable {comp.get('id')!r} has duplicate column keys: {dupes}"
                    )
                # F128: the usual-range strip of one column.
                ranged = [c for c in cols if isinstance(c, dict) and "range" in c]
                if len(ranged) > 1:
                    errors.append(
                        f"DataTable {comp.get('id')!r} has {len(ranged)} columns with a range — max 1"
                    )
                for col in ranged:
                    field = col["range"]
                    if not isinstance(field, str) or not field.strip():
                        errors.append(
                            f"DataTable {comp.get('id')!r} column {col.get('key')!r} range must be "
                            "a non-empty string: the row field that holds the numbers"
                        )
                    elif field in keys:
                        errors.append(
                            f"DataTable {comp.get('id')!r} range {field!r} is also the key of a "
                            "column — keep the numbers in a field of their own"
                        )
                    if col.get("align") == "end":
                        errors.append(
                            f"DataTable {comp.get('id')!r} column {col.get('key')!r} has a range "
                            "and align end — a column with a range is start-aligned"
                        )
        if ctype == "MetricCard" and "trend" in comp:
            # F096 §3.1 — `trend` is optional, but a PRESENT blank path resolves
            # to the root of the data model (pointer.ts `absolute('')` → '/')
            # and renders a bogus empty chart on a card that should have none.
            trend = comp.get("trend")
            if not isinstance(trend, str) or not trend.strip():
                errors.append(
                    f"MetricCard {comp.get('id')!r} has a blank trend — omit "
                    "trend for a count"
                )
        for tmpl in _template_children(comp):
            # F093 §6.2 Repeat: a template child must name a real component
            # and bind an array path; the referenced component renders ONCE
            # per array item, so it must exist in the flat list.
            if not isinstance(tmpl.get("path"), str) or not tmpl["path"].strip():
                errors.append(
                    f"repeat template in {comp.get('id')!r} has no `path` — it "
                    "must bind the array to expand over"
                )
            if tmpl["componentId"] not in by_id:
                errors.append(
                    f"repeat template in {comp.get('id')!r} references unknown "
                    f"component {tmpl['componentId']!r}"
                )
        if ctype == "StatRow":
            # Type-check the children (codex round 3): the catalog schema
            # only bounds children to <=4 strings, so a Text or Card ref
            # would otherwise render arbitrary content in the summary grid.
            for kid in comp.get("children") or []:
                if not isinstance(kid, str):
                    # An inline child object is already reported above; feeding
                    # the dict to `by_id.get` raises `TypeError: unhashable
                    # type` — and lint runs BEFORE schema validation, so that
                    # escapes _validate entirely, taking the repair loop and
                    # the guaranteed fallback with it (codex P2). A lint pass
                    # must always return errors, never raise.
                    continue
                kid_type = (by_id.get(kid) or {}).get("component")
                if kid_type is not None and kid_type != "StatTile":
                    errors.append(
                        f"StatRow {comp.get('id')!r} child {kid!r} is a "
                        f"{kid_type} — StatRow holds StatTiles only"
                    )

    # --- duplicate refs (rev-ui #4) ----------------------------------------
    # A repeated id inside one children array, or one component referenced by
    # two parents, becomes a duplicate key in the renderer's keyed each — a
    # crash, not a glitch. The structural validator catches duplicate ids and
    # dangling refs but not repeated refs.
    referenced_by: dict[str, str] = {}
    for comp in components:
        cid = str(comp.get("id"))
        kids = _children_of(comp)
        dupes = {k for k in kids if kids.count(k) > 1}
        if dupes:
            errors.append(f"duplicate child refs in {cid!r}: {sorted(dupes)}")
        for kid in set(kids):
            if kid in referenced_by and referenced_by[kid] != cid:
                errors.append(
                    f"component {kid!r} is referenced by both "
                    f"{referenced_by[kid]!r} and {cid!r} — one parent per component"
                )
            referenced_by.setdefault(kid, cid)

    # --- fixed skeleton -----------------------------------------------------
    root = by_id.get("root")
    if root is None or root.get("component") != "Column":
        errors.append("root must be a Column")
    elif not isinstance(root.get("children"), list):
        # The skeleton is a fixed ordered list; a template child at root
        # (F093 §6.2) would make the skeleton unrepresentable. Repeat lives
        # inside a Section, never at root.
        errors.append("root children must be an ordered list, not a repeat template")
    else:
        order = [
            by_id[cid].get("component")
            for cid in root.get("children") or []
            # `cid in by_id` HASHES cid, so an inline child object raises
            # TypeError here — the same crash already fixed for StatRow, in a
            # second place (codex P2). Lint runs before schema validation, so
            # it would escape _validate and take the repair loop and fallback
            # with it. The inline children are reported above; skip them here.
            if isinstance(cid, str) and cid in by_id
        ]
        skeleton_error = _skeleton_error(order, max_sections)
        if skeleton_error:
            errors.append(skeleton_error)

    # --- depth --------------------------------------------------------------
    if root is not None:
        depth = _max_depth(by_id, "root")
        if depth > MAX_DEPTH:
            errors.append(f"nesting depth {depth} exceeds {MAX_DEPTH}")

    return errors


def _skeleton_error(order: list[str | None], max_sections: int = MAX_SECTIONS) -> str | None:
    """AppHeader · StatRow? · Section{1,N} · AppFooter — anything else fails."""
    want = f"AppHeader, optional StatRow, 1-{max_sections} Section, AppFooter"
    i = 0
    if i >= len(order) or order[i] != "AppHeader":
        return f"skeleton: first top-level child must be AppHeader (want {want})"
    i += 1
    if i < len(order) and order[i] == "StatRow":
        i += 1
    sections = 0
    while i < len(order) and order[i] == "Section":
        sections += 1
        i += 1
    if sections < 1 or sections > max_sections:
        return f"skeleton: need 1-{max_sections} Section blocks, got {sections} (want {want})"
    if i >= len(order) or order[i] != "AppFooter":
        return f"skeleton: last top-level child must be AppFooter (want {want})"
    if i + 1 != len(order):
        return f"skeleton: unexpected components after AppFooter (want {want})"
    return None


def _max_depth(by_id: dict, root_id: str) -> int:
    """Iterative DFS with a visited set — a cycle must not hang the linter
    (the structural validator rejects cycles separately)."""
    best = 0
    stack: list[tuple[str, int]] = [(root_id, 1)]
    seen: set[str] = set()
    while stack:
        cid, depth = stack.pop()
        if cid in seen or cid not in by_id:
            continue
        seen.add(cid)
        best = max(best, depth)
        if depth > MAX_DEPTH:
            # Deep enough to fail — no need to walk further down this arm.
            continue
        for child in _children_of(by_id[cid]):
            stack.append((child, depth + 1))
    return best
