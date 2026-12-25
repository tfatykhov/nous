"""F092.1: the micro-app composer — LLM composition inside hard walls.

Pipeline (F092 §9.2, amended by F092.1):

1. Resolve the declared ``data_sources`` server-side FIRST — the server
   owns every sourced value; the model only ever binds paths to them.
2. Prompt = catalog summary (~component names + props, not full schemas)
   + the three archetypes + the grammar rules + the resolved source keys
   (with a small sample so the model knows the shape) + the intent.
3. Model emits ``{title, archetype, components, dataModel, refine_options}``.
4. Validate: schema + structure (BuiltSurface.validate) + grammar lint +
   composer-level constraints (stable ids root/header/footer, sourced keys
   not overwritten). On failure, feed the error list back — max 2 repairs.
5. Fallback: a grammar-conforming markdown surface carrying the intended
   content as prose. Nothing unvalidated ever reaches a client.

Model-supplied data is the sanctioned exception to the self-sourcing rule,
confined to compose: any dataModel subtree the model invented (no source
behind it) is recorded in ``app_spec.provenance`` and its Section rendered
amber via the ``provenance: "model"`` prop. The gap is visible, never
silent — and Phase 5 measures the unsourced fraction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from nous.handlers import call_background_llm

from .catalog_summary import catalog_property_summary
from .dsl import BuiltSurface, SurfaceValidationError
from .grammar import _children_of, caps_for, lint_micro_app
from .sources import BusyRecords, SourceRegistry, UnknownSourceError, is_series

logger = logging.getLogger(__name__)

MAX_REPAIRS = 2
_META_KEY = "meta"

# F093 §3 — the closed theme enum. Unknown ⇒ validation error (a silently
# ignored theme is indistinguishable from a broken one). Absent ⇒ default.
_THEMES: dict[str, str] = {
    "nous-default": "chart-paper light with an Atlantic-blue bar, the standard companion look",
    "nous-dark": "a dark violet card (the previous standard look)",
    "alpine-dusk": "warm near-black with an alpenglow accent — trips, outdoor plans",
    "harbor": "cool blue-grey — status, ops, monitoring dashboards",
    "paper": "warm light with a serif display — reading, briefings, digests",
    "signal": "high-contrast dark with an electric accent — alerts, dense data",
    "report": "cool slate dark with a serif display — trend reports, scorecards, periodic reviews",
}
_DEFAULT_THEME = "nous-default"

_ARCHETYPES = """\
Pick ONE archetype and fill it:
- status — "where does X stand": StatRow of counts/deadlines, sections by
  subsystem, open items last. (vacation, project status, DAG overview)
- briefing — "what's happening in window W": a time-ordered Timeline,
  conditions summary, linked sources. (sailing forecast, weekly digest)
- ledger — "list of things with attributes": KeyValueTable per item,
  drill-down per row offered as a refine option. (bookings, decisions)
- report — "how are things moving vs the prior window": ScoreCards for the
  goals, DeltaLists of movers, MetricCard grids per source, a DataTable of
  the raw lane, a freshness ChipRow. (health trends, calibration review,
  weekly ops report) See REPORT below.
"""

_GRAMMAR_RULES = """\
Hard rules (violations are rejected and returned to you to fix):
- Skeleton: component id "root" is a Column whose children are, in order:
  one AppHeader (id "header"), optionally one StatRow, 1-5 Section blocks,
  one AppFooter (id "footer").
- A StatRow holds AT MOST 4 StatTile children. More stats than that?
  Keep the 4 that matter.
- AppHeader.composedAt MUST be the binding {"path": "/meta/composedAt"}.
  Do NOT put a literal timestamp there and do NOT write /meta yourself —
  the server owns it.
- Every Section has a non-empty title and exactly one body component via
  "child" (a single component id STRING — Section has no "children" array;
  wrap multiple components in a Column and point child at it).
- Budget: 40 components and 5 Sections (ledger/briefing: 80 and 8; report:
  80 and 10), nesting depth max 5. Over budget? Use a repeat template
  (below) or summarize + a refine option.
- Allowed components ONLY: the ones listed under "Component properties"
  below — nothing else exists. Input components (TextField, Slider,
  DateTimeInput, CheckBox, ChoicePicker) are BANNED — micro-apps are
  read-only.
- No component id may appear twice, be referenced by two parents, or be
  repeated inside one children array.
- Do NOT use Button: its schema requires an `action` and actions are
  rejected in micro-apps, so every Button fails one way or the other
  (the AppFooter renders the app's controls natively).
- Sections whose data came from a provided source key get
  "provenance": "source". Sections showing data YOU supplied (no source
  key behind it) MUST get "provenance": "model".
- Bind data through the data model ({"path": "/key/..."}), don't inline
  long literals. A source that resolved data MUST be bound by something —
  an unbound source is rejected.

CHARTS (bind `path` to a source marked kind=series; REQUIRED, no literal):
- Sparkline {path, label?, tone?} — inline trend, tone ∈ neutral|ok|warn|crit.
- LineChart {path, series:[{key,label?,tone?}], label?, xLabel?, yLabel?} —
  ≤4 series; each `key` must be a numeric key present in the series points.
- BarChart {path, label?, orientation?: vertical|horizontal, tone?} —
  categorical (each point's `t` is a category, `v` its bar value).
The renderer owns scale, axes, colour and gaps — you pick tone/series, never
a colour. Binding a chart to a record LIST (not a series) is rejected.

REPEAT a component over an array instead of hand-writing N bindings: set a
Column's "children" to {"componentId": "<template-id>", "path": "/array"};
the template component renders once per item, and bare paths inside it (or
"@index") resolve relative to the item. This counts as ONE component and
renders ALL items — a fixed /array/0../k slice that under-covers the source
is rejected.

SECTION LAYOUT via Section "layout": stack (default) | hero (large/primary,
for the headline section) | grid-2 | grid-3 (N-column grid over the child's
items) | cards (auto-fit grid of MetricCards/ScoreCards) | rail (horizontal
scroll) | accordion (collapsed until tapped — use for long secondary detail
like raw tables or per-item breakdowns, never for the headline section).
grid-N and cards reshape the section's DIRECT Column/Row child, so that child
must be a Column or Row (a list of cards, or a repeat template of one card).
Use hero to create hierarchy — a flat stack of equal sections reads as
generated. Section "caption" (optional, may be a binding) is the right-aligned
qualifier in the head — put source attribution and the comparison window
THERE, never in the title.

TABS for 2-5 ALTERNATIVE views of the same subject (e.g. "By day" vs "By
category"): Tabs {tabs: [{"title": "...", "child": "<component id>"}]} — each
child is its own component in the flat list, exactly like a Section child, and
only the active panel renders. Prefer Tabs over stacking near-duplicate
sections; prefer separate Sections when the user should see both at once.
"""

_THEME_MENU = "Pick a `theme` (or omit for nous-default):\n" + "\n".join(
    f"- {tid}: {desc}" for tid, desc in _THEMES.items()
)

# F096 §8.1 — the shapes the grammar and the data rules would otherwise
# reject. Written as the shape to EMIT, because every item here was a real
# failure mode in review: ScoreCards at root or in the StatRow (skeleton
# error), `trend` as a {path} object (schema error), a records source with
# per-item series declared as `shape: series` (whole grid becomes one empty
# series), attribution in the title, one Section per list (cap blown).
_REPORT_RULES = """\
REPORT apps (the `report` archetype; also any metric grid or scorecard):
- Goals: ONE Section (layout cards) → a Column → the ScoreCards (or a repeat
  template over the goals array). Metric grid: ONE Section (layout cards) →
  a Column whose "children" is {"componentId": "<one MetricCard>", "path":
  "/<metrics>"}. ScoreCards and MetricCards are NEVER StatRow children and
  NEVER root children — the StatRow holds StatTiles only.
- Inside that MetricCard template, "trend": "trend" is a BARE STRING like
  Sparkline.path — NOT {"path": "trend"} — relative to the item. Omit trend
  for a count (a count is not a series). DataTable "columns" is a literal
  array, never a binding.
- A [records] source whose records each carry a series (tagged "each
  carries a series at: <key>") is chartable PER ITEM through that template.
- Tone colours the judgement, not the reading: MetricCard.tone lands on the
  delta pill and the trend, never the value; ScoreCard.tone on the status
  pill and its rule; each DeltaList/ScoreCard row carries its own tone.
- A DeltaList with no rows is a STATE — give it "emptyText" ("no significant
  adverse moves" is the good news). Never drop the section.
- Packing: both movers lists under ONE Section (layout grid-2, a Row of two
  DeltaLists); freshness chips and the method note under ONE Section; one
  Section per source grid. Source attribution goes in Section "caption".
- /meta is server-owned and holds ONLY composedAt. AppHeader.note ("data
  through …") and a bound Section.caption must bind a SOURCE field (e.g.
  {"path": "/summary/reach"}) or be literals — a /meta/* binding resolves
  empty and is rejected.
"""

# Judgement lines for components whose property list alone doesn't tell the
# model WHEN to reach for them or what data shape they consume. Deliberately
# sparse: layout primitives (Row, Column, Card, Divider, Icon, Image, Text)
# are self-evident from their property lines, and charts/Repeat/Section/Tabs
# have their own blocks above. MemoryGraph is deliberately ABSENT — no
# registered source produces memory nodes/edges, so a composed app cannot
# feed it honestly (it belongs to the Phase 2 memory_graph template).
# A test asserts every key here is a real ALLOWED_COMPONENTS name.
_COMPONENT_USAGE: dict[str, str] = {
    "StatTile": (
        "headline tile, StatRow only (≤4); intent ∈ neutral|good|bad|warn "
        "(NOT tone — it colours the VALUE). Anything inside a Section is a "
        "MetricCard."
    ),
    "MetricCard": (
        "one metric's story inside a section: label, value, unit?, delta "
        "(pill text) + tone ∈ neutral|ok|warn|crit (a literal, or {\"path\": "
        "\"tone\"} so each repeated card carries its record's tone), caption "
        "(from → to), trend = series path (bare string), trendline?, footnote. "
        "Grid them with Section layout cards + a repeat template."
    ),
    "ScoreCard": (
        "a verdict on an objective: title, status (pill text) + tone (literal "
        "or {\"path\": …}), value?/unit?/caption?, items = [{label, value, "
        "tone?, format?}] evidence rows, note. No value is fine — the verdict "
        "plus evidence is the card. The renderer lays each row out as "
        "label+figure or stacked prose by classifying the value; format?: "
        "\"figure\" | \"prose\" (on the card, or per row) is the ONLY accepted "
        "override, for when that inference misreads a value — omit it "
        "otherwise."
    ),
    "DeltaList": (
        "ranked movers: rows = [{label, delta, from?, to?, tone?}]; set "
        "emptyText — an empty list is a state, not a missing section."
    ),
    "DataTable": (
        "a real table: columns = literal [{key, label, align?: start|end, "
        "secondary?}] (1-6), rows = path to record objects; align end for "
        "numbers/dates, secondary for a supporting column. Only for a "
        "reading against a known usual range, one column may add range: "
        "\"<row field>\" beside its text; that field holds {value, low?, "
        "high?, tone?} as numbers from the source, or null. Never put a "
        "{\"path\": …} inside a literal rows/columns array — it renders as "
        "raw JSON."
    ),
    "ChipRow": (
        "labelled status chips (data freshness, lane health): items = "
        "[{label, value, detail?, tone?}]."
    ),
    "Timeline": (
        "time-ordered events (the briefing spine); items = "
        "[{at, label, detail?, flag?}] — flag=true highlights an entry."
    ),
    "KeyValueTable": (
        "attribute pairs for ONE thing (ledger per-item detail); "
        "rows = {\"path\": \"<list>\"} bound to records whose key and value "
        "are already final strings, or a fully literal [{key, value}]. Never "
        "a {\"path\": …} inside a literal rows array (value: {\"path\": "
        "\"price\"}) — it renders as raw JSON."
    ),
    "List": (
        "light repeated children when a table is too heavy; "
        "direction vertical|horizontal."
    ),
    "DecisionCard": (
        "one Nous decision; feed from unreviewed_decisions records "
        "(id→decisionId, description, confidence, stakes, category), "
        "usually as a repeat template — never invent a decisionId."
    ),
    "ConfidenceMeter": (
        "a 0-1 confidence as a meter; pairs with DecisionCard or a stat."
    ),
    "DagGraph": (
        "DAG topology + node status; bind nodes/edges from the `dag` source "
        "(nodes = [{name, status, node_type}], edges = [{from, to}]) — "
        "never hand-write graph data."
    ),
    "Modal": (
        "long secondary detail behind a tap: `trigger` (a Text or Icon — "
        "NOT a Button, see above) + `content` component ids; open/close is "
        "renderer-owned, no action wiring needed."
    ),
    "Video": (
        "a playable video: url (required) is ONE of — a file you saved under "
        "companion-assets, written /dashboard/v2/<app>/<name>.mp4 or .webm; a "
        "direct https link ending .mp4/.webm; a youtube.com/watch?v=, "
        "youtu.be/, youtube.com/shorts/ or vimeo.com/<digits> link "
        "(embedded). Anything else renders 'Video unavailable'. posterUrl? is "
        "an image URL. Use only a url given in the request or the "
        "server-resolved data; never invent one."
    ),
}

_COMPONENT_USAGE_BLOCK = "WHEN TO USE (easy-to-miss components):\n" + "\n".join(
    f"- {name}: {tip}" for name, tip in _COMPONENT_USAGE.items()
)

_RESPONSE_SHAPE = """\
Respond with ONLY a JSON object (no prose, no code fence) shaped:
{
  "title": "...",
  "archetype": "status" | "briefing" | "ledger" | "report",
  "theme": "<one of the listed theme ids>",  // optional; omit for nous-default
  "components": [ ... A2UI component objects, each with "id" and "component" ... ],
  "dataModel": { ... ONLY the subtrees you are supplying yourself ... },
  "refine_options": [ {"id": "slug", "label": "Button label"} ]  // 0-4. Each RE-RENDERS
  // the SAME data sources from a different angle (narrower window, one grouping, one section
  // expanded). There is no component that exports, downloads, emails, notifies or schedules,
  // so a button promising one cannot work and will be dropped — label them as VIEWS
  // ("Last 7 days", "Group by category"), never as actions ("Email report").
}
"""


_AGENT_ACTIONS_MAX = 4
_AGENT_ACTION_LABEL_MAX = 40
_AGENT_ACTION_INSTRUCTION_MAX = 500
_AGENT_ACTION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def _normalize_agent_actions(raw: Any) -> list[dict] | str:
    """Validate + normalize compose_surface's agent_actions. Returns the
    clean list or an error STRING (caller input error, like data_sources).

    Caps are load-bearing, not cosmetic: the instruction is stored and
    replayed into a future agent turn with nobody in the loop, so it is
    bounded at declaration time — the only moment the agent is deliberate
    about it."""
    if not isinstance(raw, list):
        return "agent_actions must be an array of {id, label, instruction}"
    if len(raw) > _AGENT_ACTIONS_MAX:
        return f"agent_actions: at most {_AGENT_ACTIONS_MAX} actions"
    out: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return f"agent_actions[{i}] must be an object"
        action_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        instruction = str(item.get("instruction") or "").strip()
        if not _AGENT_ACTION_ID_RE.match(action_id):
            return f"agent_actions[{i}].id must be a slug ([a-z0-9][a-z0-9_-]{{0,39}})"
        if action_id in seen:
            return f"agent_actions[{i}].id is a duplicate"
        seen.add(action_id)
        if not label or len(label) > _AGENT_ACTION_LABEL_MAX:
            return f"agent_actions[{i}].label required, max {_AGENT_ACTION_LABEL_MAX} chars"
        if not instruction or len(instruction) > _AGENT_ACTION_INSTRUCTION_MAX:
            return f"agent_actions[{i}].instruction required, max {_AGENT_ACTION_INSTRUCTION_MAX} chars"
        out.append({"id": action_id, "label": label, "instruction": instruction})
    return out


def _source_status(data: dict) -> tuple[dict, dict, dict]:
    """An empty source, a wholly erased value and a shortened list need different handling."""
    empty, erased, trimmed = {}, {}, {}
    for key, value in data.items():
        if isinstance(value, BusyRecords):
            empty[key] = "script slots already in use"
        elif isinstance(value, list):
            if not value:
                empty[key] = "empty records"
            for row in value:
                if isinstance(row, dict) and row.get("_truncated"):
                    trimmed[key] = row.get("omitted") or "tail"
        elif isinstance(value, dict) and value.get("_truncated"):
            erased[key] = value.get("reason") or "truncation marker"
        elif is_series(value) and not value.get("points"):
            empty[key] = str((value.get("meta") or {}).get("reason") or "empty series")
    return empty, erased, trimmed


class _AuthoredApp(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    title: str
    components: list[dict]
    dedup_key: str
    archetype: str | None = None
    theme: str | None = None
    data_model: dict | None = None
    refine_options: Any = None  # ignored, a model rewrite would replace the authored tree
    intent: str | None = None
    update_hint: str | None = None
    data_sources: list[dict] = []
    agent_actions: list[dict] = []
    notify: bool = False
    dry_run: bool = False


@dataclass
class ComposedApp:
    built: BuiltSurface
    app_spec: dict
    fallback: bool
    repairs: int


class SurfaceComposer:
    """Composes, validates, repairs — and always returns something renderable."""

    def __init__(self, llm_client: Any, settings: Any, sources: SourceRegistry) -> None:
        self._client = llm_client
        self._settings = settings
        self._sources = sources
        # LLM discipline (every LLM feature carries both — F050, epistemic
        # gate): a per-round timeout and an hourly budget, serialized by an
        # in-process lock like the F050 counter.
        self._recent_calls: list[float] = []
        self._budget_lock = asyncio.Lock()

    async def compose(
        self,
        intent: str,
        *,
        archetype: str | None = None,
        data_sources: list[dict] | None = None,
        origin: str = "chat",
        priority: int = 0,
        agent_actions: list[dict] | None = None,
    ) -> ComposedApp:
        data_sources = list(data_sources or [])
        # F092.2: pre-validated by the TOOL layer (caller input, like
        # data_sources) — the inner compose LLM never sees or authors these.
        agent_actions = list(agent_actions or [])
        # 1. Server-resolved data first. An unknown source here is the
        # CALLER's error (the agent declared it), not a repair case.
        source_data = await self._sources.resolve(data_sources)
        composed_at = datetime.now(UTC).isoformat(timespec="seconds")

        prompt = self._build_prompt(intent, archetype, source_data)
        errors: list[str] = []
        raw: str | None = None
        parsed: dict | None = None
        repairs = 0

        for attempt in range(MAX_REPAIRS + 1):
            repairs = attempt
            user_message = prompt if not errors else (
                prompt
                + "\n\nYour previous attempt was REJECTED. Fix exactly these "
                + "violations and resend the full JSON object:\n- "
                + "\n- ".join(errors)
                + (f"\n\nYour previous attempt:\n{raw}" if raw else "")
            )
            raw = await self._call_llm(user_message)
            if raw is None:
                # Transport failure or timeout — a TERMINAL condition, not a
                # repair case: retrying an unreachable model burns the repair
                # budget on nothing the model can fix (rev-arch 7b).
                errors = ["LLM unavailable (transport failure or timeout)"]
                break
            parsed = _parse_json_object(raw)
            if parsed is None:
                errors = ["response was not a parseable JSON object"]
                continue
            errors = self._validate(parsed, source_data)
            if not errors:
                break

        if errors or parsed is None:
            logger.warning(
                "F092.1 compose fell back to markdown after %d attempts: %s",
                MAX_REPAIRS + 1,
                errors[:3],
            )
            return self._fallback(
                intent,
                composed_at,
                data_sources,
                source_data,
                origin,
                priority,
                agent_actions=agent_actions,
            )

        built = self._build(
            parsed,
            source_data,
            composed_at,
            data_sources,
            agent_actions,
            intent=intent,
            archetype=archetype,
            origin=origin,
            priority=priority,
        )
        return ComposedApp(built=built, app_spec=built.app_spec, fallback=False, repairs=repairs)

    def _build(
        self,
        parsed: dict,
        source_data: dict,
        composed_at: str,
        data_sources: list[dict],
        agent_actions: list[dict],
        *,
        intent: str,
        archetype: str | None,
        origin: str,
        priority: int,
        authored: bool = False,
    ) -> BuiltSurface:
        data_model = self._merge_data_model(parsed, source_data, composed_at)
        provenance = (
            {} if authored else {key: "model" for key in (parsed.get("dataModel") or {}) if key not in source_data}
        )
        refine_options = _clean_refine_options(parsed.get("refine_options"))
        built = BuiltSurface(
            kind="micro_app",
            origin=origin,
            title=str(parsed.get("title") or intent)[:200],
            priority=min(int(priority), 1),
            # F092.2: app.act joins the allowlist only when the agent declared
            # actions — allowed_actions is SERVER-constructed, so the compose
            # LLM cannot widen it (push_built's fail-closed guard holds).
            allowed_actions=["app.close"] + (["app.act"] if agent_actions else []),
            components=self._with_footer_options(
                parsed["components"],
                refine_options,
                has_sources=authored or bool(data_sources),
                agent_actions=agent_actions,
            ),
            data_model=data_model,
            expires_in=None,
        )
        app_spec = {
            "intent": intent,
            "archetype": str(parsed.get("archetype") or archetype or ""),
            "composed_at": composed_at,
            "refine_options": refine_options,
            "data_sources": data_sources,
            "provenance": provenance,
            # Validated against _THEMES in _validate. The default, nous-default,
            # is the paper look since the dashboard redesign (PR 6); the old
            # violet-on-dark default stays pickable as nous-dark (F093 §3.1).
            "theme": str(parsed.get("theme") or ("default" if authored else _DEFAULT_THEME)),
        }
        if agent_actions:
            # Full records incl. instruction live here (server truth for
            # app.act validation + the subtask prompt); the footer gets only
            # {id, label}.
            app_spec["agent_actions"] = agent_actions
        built.app_spec = app_spec
        return built

    async def publish_app(self, app: dict, service: Any, *, origin: str, session_id: str | None) -> dict:
        """Publish a script's finished tree, with no model, repair cycle or fallback."""
        if not self._settings.a2ui_enabled or not self._settings.a2ui_compose_enabled:
            return {"published": False, "error": "compose_surface is disabled"}
        try:
            card = _AuthoredApp.model_validate(app)
        except ValidationError as exc:
            fields = {str(e["loc"][0]) for e in exc.errors(include_input=False) if e["loc"]}
            names = sorted(fields.intersection(_AuthoredApp.model_fields))
            return {"published": False, "error": "invalid or missing fields: " + (", ".join(names) or "app")}
        for field in ("dedup_key", "title"):
            if not getattr(card, field).strip():
                return {"published": False, "error": f"{field} is required"}
        if card.theme is not None and card.theme not in _THEMES:
            return {"published": False, "error": "invalid theme"}
        limits = caps_for(card.archetype)
        if len(card.components) > limits[0]:
            return {"published": False, "error": f"components allows at most {limits[0]} entries"}
        # SourceRegistry enforces the same time, row and payload budgets as a refresh.
        # Also cap fan-out before a script can schedule many tiny fetches.
        if len(card.data_sources) > limits[0]:
            return {"published": False, "error": f"data_sources allows at most {limits[0]} entries"}
        keys = set()
        for i, decl in enumerate(card.data_sources):
            key = decl.get("key")
            if (
                not isinstance(key, str)
                or not key.strip()
                or key == _META_KEY
                or key in keys
                or not isinstance(decl.get("source"), str)
                or not isinstance(decl.get("params", {}), dict)
            ):
                return {"published": False, "error": f"invalid data_sources[{i}].key, source or params"}
            keys.add(key)
        if card.agent_actions and not getattr(self._settings, "a2ui_agent_actions_enabled", False):
            return {"published": False, "error": "agent_actions are disabled"}
        actions = _normalize_agent_actions(card.agent_actions)
        if isinstance(actions, str):
            return {"published": False, "error": actions}

        started = time.monotonic()
        for attempt in range(1, 4):
            try:
                data = await self._sources.resolve(card.data_sources, for_compose=False)
            except Exception:
                return {"published": False, "error": "could not resolve data_sources, check source and params"}
            empty, erased, trimmed = _source_status(data)
            busy = [k for k, reason in empty.items() if "slots already in use" in reason or "cannot reserve" in reason]
            if not busy or attempt == 3:
                break
            await asyncio.sleep(6)
        elapsed = round(time.monotonic() - started, 2)
        parsed = {
            "title": card.title,
            "archetype": card.archetype,
            "theme": card.theme,
            "components": card.components,
            "dataModel": card.data_model or {},
        }
        try:
            lint = lint_micro_app(card.components, archetype=card.archetype)
            errors = self._validate(parsed, data)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return {"published": False, "error": "invalid components or data_model"}
        # Schema diagnostics can include the entire rejected value. Keep those in the parent.
        report = {
            "published": False,
            "dedup_key": card.dedup_key,
            "components": len(card.components),
            "caps": f"{limits[0]}/{limits[1]}",
            "sections": sum(c.get("component") == "Section" for c in card.components),
            "sources": len(card.data_sources),
            "agent_actions": [a["id"] for a in actions],
            "source_keys": sorted(data),
            "resolve_seconds": elapsed,
            "resolve_attempts": attempt,
            "lint": ["components violate the card grammar"] if lint else [],
            "validate": ["check components, data_model and data_sources bindings"] if errors else [],
            "empty_sources": empty or None,
            "truncated_tails": trimmed or None,
            "erased_sources": erased or None,
            "payload_chars": sum(len(json.dumps(x, default=str)) for x in data.values()),
        }
        if busy:
            return {**report, "error": f"script-slot contention in {len(busy)} source(s) after {attempt} attempts"}
        if erased:
            return {**report, "error": "data_sources exceeded the payload budget and would render blank"}
        if lint or errors:
            return report
        if card.dry_run:
            return {**report, "dry_run": True}

        built = self._build(
            parsed,
            data,
            datetime.now(UTC).isoformat(timespec="seconds"),
            card.data_sources,
            actions,
            intent=card.intent or card.title,
            archetype=card.archetype,
            origin=origin,
            priority=0,
            authored=True,
        )
        if card.update_hint:
            built.app_spec["update_hint"] = card.update_hint[:300]
        payload_bytes = len(json.dumps({"c": built.components, "d": built.data_model}, default=str))
        # A source may have handled cancellation itself. Never start a push after the caller stopped.
        if asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        try:
            sid = await service.push_built(built, dedup_key=card.dedup_key, session_id=session_id, notify=card.notify)
        except PermissionError:
            return {**report, "error": "surface blocked by session or censor"}
        except Exception:
            return {**report, "error": "could not publish app, check dedup_key and payload"}
        return {
            **report,
            "published": True,
            "surface_id": sid,
            "data_model_keys": sorted(built.data_model),
            "payload_bytes": payload_bytes,
        }

    # ------------------------------------------------------------------ refresh

    async def refresh_data(self, app_spec: dict) -> dict:
        """Re-run the app's declared sources ONLY — no LLM. Returns the
        patches for update_data: sourced keys + the new /meta/composedAt.

        An app with NO sources has nothing refresh can honestly do — a
        restamp would advance the header over content that did not move
        (codex P2), so it is refused (422) and compose withholds the
        refresh control from unsourced apps entirely. Mixed apps restamp
        legitimately: the sourced portions were genuinely re-read, and the
        model-supplied sections render amber REGARDLESS of the stamp
        (spec §3.6) — the amber treatment, not the timestamp, is what
        marks that content's age as unknown.
        """
        data_sources = list(app_spec.get("data_sources") or [])
        if not data_sources:
            raise ValueError(
                "this app has no registered data sources — nothing to refresh"
            )
        # No compose round follows a refresh, so it must not be charged for
        # LLM time it will never spend (codex P1).
        source_data = await self._sources.resolve(data_sources, for_compose=False)
        source_data[_META_KEY] = {
            "composedAt": datetime.now(UTC).isoformat(timespec="seconds")
        }
        return source_data

    # ---------------------------------------------------------------- internals

    async def _call_llm(self, user_message: str) -> str | None:
        """One LLM round under the budget cap and per-round timeout.

        Raises ValueError on budget exhaustion (the caller's error — a 422,
        not a fallback). Returns None on timeout/transport failure, which
        the compose loop treats as terminal. NOTE: rounds run inside a tool
        dispatch bounded by NOUS_TOOL_TIMEOUT — keep
        (repairs+1) * a2ui_compose_timeout_seconds under it or the outer
        cancel swallows the real error (prod runs NOUS_TOOL_TIMEOUT=2000).
        """
        async with self._budget_lock:
            now = time.monotonic()
            self._recent_calls = [t for t in self._recent_calls if now - t < 3600.0]
            if len(self._recent_calls) >= self._settings.a2ui_compose_max_per_hour:
                raise ValueError(
                    "compose budget exhausted "
                    f"({self._settings.a2ui_compose_max_per_hour}/hour) — try later"
                )
            self._recent_calls.append(now)
        try:
            return await asyncio.wait_for(
                call_background_llm(
                    self._client,
                    self._model(),
                    "You compose A2UI micro-app surfaces for the Nous companion. "
                    "You emit only valid JSON.",
                    user_message,
                    # A full status app (≤40 components + dataModel) can run
                    # well past 4k output tokens; a truncated response reads
                    # as "not parseable JSON" and burns a repair round on
                    # nothing.
                    # 16k, raised from 8k (2026-08-31): a ledger/briefing app
                    # may legitimately carry 80 components (caps_for), and a
                    # truncated JSON response burns a repair round on a
                    # response the model got RIGHT but could not finish.
                    max_tokens=16000,
                    purpose="a2ui_compose",
                ),
                timeout=float(self._settings.a2ui_compose_timeout_seconds),
            )
        except TimeoutError:
            logger.warning("F092.1 compose LLM round timed out")
            return None

    def _model(self) -> str:
        return self._settings.a2ui_compose_model or self._settings.background_model

    def _build_prompt(
        self, intent: str, archetype: str | None, source_data: dict
    ) -> str:
        if source_data:
            source_desc = _source_description(source_data)
        else:
            source_desc = (
                "(none — any data you show is model-supplied and must be marked "
                "provenance: model)"
            )
        want = f"Preferred archetype: {archetype}.\n" if archetype else ""
        return (
            f"Compose a micro-app for this intent:\n{intent}\n\n"
            + want
            + _ARCHETYPES
            + "\n"
            + _GRAMMAR_RULES
            + "\n"
            + _REPORT_RULES
            + "\n"
            + _THEME_MENU
            + "\n\n"
            + catalog_property_summary()
            + "\n"
            + _COMPONENT_USAGE_BLOCK
            + "\n\nServer-resolved data available at these data-model keys "
            + "(bind with {\"path\": \"/<key>/...\"} — do NOT copy the values "
            + "into dataModel, the server injects them; the [series]/[records] "
            + "tag tells you which sources a chart can bind):\n"
            + source_desc
            + "\n\n"
            + _RESPONSE_SHAPE
        )

    def _validate(self, parsed: dict, source_data: dict) -> list[str]:
        components = parsed.get("components")
        if not isinstance(components, list) or not components:
            return ["components must be a non-empty array"]
        # Reject non-object entries OUTRIGHT (codex P2): the checks below
        # filter them out to survive, but the accepted array is consumed
        # unfiltered downstream — a stray null must be a repair error, not
        # an AttributeError that skips both the repair loop and the fallback.
        bad = sum(1 for c in components if not isinstance(c, dict))
        if bad:
            return [f"components contains {bad} non-object entr{'y' if bad == 1 else 'ies'}"]
        model_supplied = parsed.get("dataModel")
        if model_supplied is not None and not isinstance(model_supplied, dict):
            return ["dataModel must be an object"]

        errors: list[str] = []
        theme = parsed.get("theme")
        # `theme not in _THEMES` would hash the value — a model-emitted dict or
        # list raises TypeError INSIDE _validate, escaping the repair loop and
        # the guaranteed fallback (codex P2). Reject a non-string as invalid.
        if theme is not None and (not isinstance(theme, str) or theme not in _THEMES):
            errors.append(
                f"theme {theme!r} is not one of {sorted(_THEMES)} — pick a listed "
                "theme or omit it for the default"
            )
        # Archetype selects the grammar caps and is fed to lint_micro_app; a
        # non-string one would raise TypeError there (same hash trap as theme).
        archetype = parsed.get("archetype")
        if archetype is not None and not isinstance(archetype, str):
            errors.append("archetype must be a string or omitted")
        for key in model_supplied or {}:
            if key in source_data:
                errors.append(
                    f"dataModel key {key!r} shadows a server-resolved source — "
                    "bind to it instead of supplying values"
                )
            if key == _META_KEY:
                errors.append("dataModel key 'meta' is server-owned")

        by_id = {c.get("id"): c for c in components if isinstance(c, dict)}
        header = by_id.get("header")
        if header is None or header.get("component") != "AppHeader":
            errors.append('the AppHeader must have id "header"')
        elif header.get("composedAt") != {"path": "/meta/composedAt"}:
            errors.append(
                'AppHeader.composedAt must be exactly {"path": "/meta/composedAt"}'
            )
        footer = by_id.get("footer")
        if footer is None or footer.get("component") != "AppFooter":
            errors.append('the AppFooter must have id "footer"')
        for comp in components:
            if isinstance(comp, dict) and comp.get("action") is not None:
                errors.append(
                    f"component {comp.get('id')!r} carries an action — "
                    "micro-app controls live in the AppFooter only"
                )

        errors += lint_micro_app(
            [c for c in components if isinstance(c, dict)],
            archetype=parsed.get("archetype"),
        )

        # --- data-aware rules (F093 §5.1, F094 §5) — need the RESOLVED
        # source data, which is why they live here and not in grammar. ---
        full_model = self._merge_data_model(parsed, source_data, "1970-01-01T00:00:00+00:00")
        comp_dicts = [c for c in components if isinstance(c, dict)]
        bindings = _collect_bindings(comp_dicts)
        errors += _binding_rules(comp_dicts, source_data, full_model, bindings)

        # Full schema + structural pass on a probe build. Composer-level
        # errors above are cheaper to report first, but schema errors must
        # also reach the repair loop verbatim.
        probe = BuiltSurface(
            kind="micro_app",
            origin="chat",
            title=str(parsed.get("title") or "probe"),
            allowed_actions=["app.close"],
            components=[c for c in components if isinstance(c, dict)],
            data_model=self._merge_data_model(parsed, source_data, "1970-01-01T00:00:00+00:00"),
        )
        try:
            probe.validate()
        except SurfaceValidationError as exc:
            errors += [str(e) for e in exc.errors[:5]]
        return errors

    def _merge_data_model(
        self, parsed: dict, source_data: dict, composed_at: str
    ) -> dict:
        """Server authority: sourced keys and /meta always come from the
        server; the model's dataModel fills only the gaps it declared."""
        model = dict(parsed.get("dataModel") or {})
        model.update(source_data)
        model[_META_KEY] = {"composedAt": composed_at}
        return model

    def _with_footer_options(
        self,
        components: list[dict],
        refine_options: list[dict],
        *,
        has_sources: bool,
        agent_actions: list[dict] | None = None,
    ) -> list[dict]:
        """The footer renders what the SERVER validated, not what the model
        drew: refineOptions is overwritten from the cleaned list so the
        buttons and the app_spec allowlist cannot diverge, and the refresh
        control is withheld from apps with no sources — refresh on an
        unsourced app could only restamp content that did not move
        (codex P2). F092.2 agentActions follow the same rule: only {id,
        label} reaches the client (the instruction is server truth), and
        only via this stamp — the compose LLM cannot author them."""
        agent_buttons = [
            {"id": a["id"], "label": a["label"]} for a in (agent_actions or [])
        ]
        out = []
        for comp in components:
            if comp.get("id") == "footer":
                comp = {**comp, "refineOptions": refine_options, "showRefresh": has_sources}
                if agent_buttons:
                    comp["agentActions"] = agent_buttons
                else:
                    # ALWAYS overwrite, never merely add (codex P2): the
                    # catalog schema admits the prop, so the compose LLM can
                    # author phantom buttons whose every tap would fail with
                    # ACTION_NOT_ALLOWED — the server list is the only truth.
                    comp.pop("agentActions", None)
            out.append(comp)
        return out

    def _fallback(
        self,
        intent: str,
        composed_at: str,
        data_sources: list[dict],
        source_data: dict,
        origin: str,
        priority: int,
        agent_actions: list[dict] | None = None,
    ) -> ComposedApp:
        """Grammar-conforming markdown fallback — degraded, never broken.

        F092.2: declared agent actions survive the fallback — the action's
        job is "ask the agent to act on this app", which is exactly what a
        degraded render most needs (a tap can recompose it into a real one).
        Dropping them here would also make a refine-that-falls-back silently
        strip the buttons while app_spec still declares them.
        """
        agent_actions = list(agent_actions or [])
        body = f"Could not compose a structured app for:\n\n**{intent}**"
        if source_data:
            body += "\n\nRaw data:\n```\n" + json.dumps(source_data, default=str)[:3000] + "\n```"
        built = BuiltSurface(
            kind="micro_app",
            origin=origin,
            title=intent[:120],
            priority=min(int(priority), 1),
            allowed_actions=["app.close"] + (["app.act"] if agent_actions else []),
            components=[
                {
                    "id": "root",
                    "component": "Column",
                    "children": ["header", "sec_body", "footer"],
                    "align": "stretch",
                },
                {
                    "id": "header",
                    "component": "AppHeader",
                    "title": intent[:120],
                    "subtitle": "composition fallback",
                    "composedAt": {"path": "/meta/composedAt"},
                    "staleAfterS": float(self._settings.a2ui_app_stale_after_s),
                },
                {"id": "sec_body", "component": "Section", "title": "Content", "child": "body", "provenance": "model"},
                {"id": "body", "component": "Text", "text": body},
                {
                    "id": "footer",
                    "component": "AppFooter",
                    "refineOptions": [],
                    "showRefresh": bool(data_sources),
                    **(
                        {"agentActions": [{"id": a["id"], "label": a["label"]} for a in agent_actions]}
                        if agent_actions
                        else {}
                    ),
                },
            ],
            data_model={_META_KEY: {"composedAt": composed_at}, **source_data},
            expires_in=None,
        )
        app_spec = {
            "intent": intent,
            "archetype": "fallback",
            "composed_at": composed_at,
            "refine_options": [],
            "data_sources": data_sources,
            "provenance": {} if source_data else {"body": "model"},
        }
        if agent_actions:
            app_spec["agent_actions"] = agent_actions
        built.app_spec = app_spec
        return ComposedApp(built=built, app_spec=app_spec, fallback=True, repairs=MAX_REPAIRS)


# F094 charts + F096 MetricCard.trend: the ONE string-path prop each carries
# (a bare string, not a {path:…} DynamicValue). The series-shape rule runs on
# every entry; `_collect_bindings` counts them for the unread-source rule.
_SERIES_PATH_PROPS: dict[str, str] = {
    "Sparkline": "path",
    "LineChart": "path",
    "BarChart": "path",
    "MetricCard": "trend",
}
_CHART_COMPONENTS = frozenset(_SERIES_PATH_PROPS)
# Components that read the default `v` key — a multi-series (`keys`) source
# renders "no data" on them despite valid rows, so it is named at compose.
_SINGLE_VALUE_CONSUMERS = frozenset({"Sparkline", "BarChart", "MetricCard"})
# F096 §7.2 array rule: the DynamicValue prop each list component expects to
# resolve to an array of row OBJECTS. Timeline/KeyValueTable join because they
# are the same class (bound to a series they rendered nothing, silently).
_ARRAY_VALUE_PROPS: dict[str, str] = {
    "DeltaList": "rows",
    "DataTable": "rows",
    "ChipRow": "items",
    "ScoreCard": "items",
    "Timeline": "items",
    "KeyValueTable": "rows",
}
# Data props that may legitimately resolve to NOTHING for an item: a count
# mixed into a grid of trended metrics has no `trend`; a goal with no
# evidence rows has no `items`. Absent/None is a STATE there, not an error.
_OPTIONAL_DATA_PROPS = frozenset({("MetricCard", "trend"), ("ScoreCard", "items")})


def _collect_bindings(components: list[dict]) -> list[str]:
    """Every data-model path any component binds — DynamicValue {path:…}
    anywhere in the component, a chart's string `path` (or a MetricCard's
    `trend`), and a Repeat template's `path`. Used by the unread-source and
    over-capacity rules."""
    paths: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            p = value.get("path")
            if isinstance(p, str):
                paths.append(p)
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    for comp in components:
        walk(comp)
        # A chart's `path` / a MetricCard's `trend` is a plain string prop,
        # not a {path:…} binding.
        prop = _SERIES_PATH_PROPS.get(comp.get("component"))
        if prop is not None and isinstance(comp.get(prop), str):
            paths.append(comp[prop])
    return paths


def _get_path(model: dict, path: str) -> Any:
    """Resolve an absolute JSON-pointer-ish path (/a/b/0) against a model."""
    cur: Any = model
    for seg in path.strip("/").split("/"):
        if seg == "":
            continue
        # RFC 6901 token decoding, ~1 → '/' THEN ~0 → '~' — the renderer's
        # pointer.ts unescapes the same way, so a binding to a key containing
        # '/' or '~' resolves here exactly as it renders (codex P2 on #630).
        seg = seg.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list):
            # Only a non-negative integer token indexes a list, matching the
            # renderer's getPointer (Number(token) on a JS array): Python's
            # `cur[-1]` would validate `/rows/-1/items` against the LAST row
            # while the client resolves undefined (codex P2 on #630).
            if not seg.isdigit():
                return None
            try:
                cur = cur[int(seg)]
            except IndexError:
                return None
        else:
            return None
    return cur


def _is_nonempty(value: Any) -> bool:
    if isinstance(value, dict) and value.get("kind") == "series":
        return bool(value.get("points"))
    if isinstance(value, (list, dict, str)):
        return len(value) > 0
    return value is not None


def _containing_templates(comp_id: str, by_id: dict[str, dict]) -> list[str]:
    """The source paths of every Repeat template whose subtree contains
    ``comp_id``. A Repeat template is a component whose ``children`` is a
    ``{componentId, path}`` dict; its ``componentId`` roots a per-item scope
    (pointer.ts `absolute`). More than one means NESTED scopes — the renderer
    composes each template path against its parent scope, which this static
    resolver does not model, so a nested chart is left to the renderer rather
    than validated against a wrong path (codex P2).

    The subtree walk is the grammar's ``_children_of`` — child, children,
    trigger, content AND tabs[].child. A chart-only walker that followed only
    child/children (F096 review) would leave a KeyValueTable inside a
    ``Modal.content`` inside a Repeat outside its template, resolve its
    relative path from ROOT and false-reject a shape the prompt itself
    recommends. One walker for the grammar and the resolver, so they cannot
    disagree.
    """
    found: list[str] = []
    for comp in by_id.values():
        children = comp.get("children")
        if not (isinstance(children, dict) and isinstance(children.get("path"), str)):
            continue
        root = children.get("componentId")
        if not isinstance(root, str):
            continue
        seen, stack = set(), [root]
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            node = by_id.get(cid)
            if node:
                stack.extend(_children_of(node))
        if comp_id in seen:
            found.append(children["path"])
    return found


def _resolve_path_targets(
    comp: dict, path: str, by_id: dict[str, dict], full_model: dict
) -> list[tuple[str, Any]] | None:
    """The ONE resolver behind every data-aware rule (F096 §7.2): where a
    component's path prop lands, resolved the way the renderer resolves it
    (pointer.ts `absolute`).

    - an absolute ``/path`` → one target from root;
    - a relative path with no enclosing Repeat → one target, ``/path`` from root;
    - inside exactly one Repeat template → one target PER ITEM (validating only
      item 0 let a later heterogeneous item through — codex round 7);
    - nested templates, or a template whose array has no items yet → ``None``
      (left to the renderer — nothing to validate against).
    """
    if path.startswith("/"):
        return [(path, _get_path(full_model, path))]
    templates = _containing_templates(str(comp.get("id", "")), by_id)
    if len(templates) > 1:
        return None
    if not templates:
        return [("/" + path, _get_path(full_model, "/" + path))]
    source_path = templates[0]
    items = _get_path(full_model, source_path)
    if not isinstance(items, list) or not items:
        return None
    # The renderer's repeat expansion skips the truncation marker, so a
    # per-item rule must too — or a required per-item prop reads "resolved
    # to nothing" against an entry that never renders.
    targets = [
        (f"{source_path}/{i}/{path}", _get_path(full_model, f"{source_path}/{i}/{path}"))
        for i in range(len(items))
        if not _is_truncation_marker(items[i])
    ]
    return targets or None


def _is_truncation_marker(value: Any) -> bool:
    """`_bound`'s trailing ``{_truncated: true, omitted: N}`` on a record list
    it could not fit. It is not a record: the renderer skips it and shows the
    omitted count, so validation must not resolve per-item props against it
    or count it as a row (codex P2 on #630)."""
    return isinstance(value, dict) and value.get("_truncated") is True


def _is_per_item(comp: dict, path: str, by_id: dict[str, dict]) -> bool:
    """True when ``path`` is relative AND the component sits inside exactly one
    Repeat template — the only case where "resolves to nothing" is a legal
    per-item state rather than a broken binding."""
    return not path.startswith("/") and len(_containing_templates(str(comp.get("id", "")), by_id)) == 1


def _shape_name(value: Any) -> str:
    if is_series(value):
        return "a series"
    if isinstance(value, list):
        return "an array"
    if value is None:
        return "nothing"
    return type(value).__name__


def _array_rule_errors(
    ctype: str, comp: dict, prop: str, by_id: dict[str, dict], full_model: dict
) -> list[str]:
    """F096 §7.2 array rule for a DynamicValue prop that must be a list of row
    objects (possibly empty). Absent → the caller skipped us; a ``{call}``
    FunctionCall → renderer-owned, skip; a ``{path}`` binding resolving to
    None → error for a required prop, skip for an optional one; anything else
    (resolved or literal) must be a list whose entries are all objects."""
    cid = str(comp.get("id", ""))
    value = comp.get(prop)
    optional = False
    if isinstance(value, dict) and "call" in value:
        return []
    if isinstance(value, dict) and isinstance(value.get("path"), str):
        # "Resolves to nothing is a state" holds PER ITEM under a Repeat (a
        # goal with no evidence rows); an absolute or template-less path that
        # points at nothing is a typo, not a state (review P3).
        optional = (ctype, prop) in _OPTIONAL_DATA_PROPS and _is_per_item(comp, value["path"], by_id)
        targets = _resolve_path_targets(comp, value["path"], by_id, full_model)
        if targets is None:
            return []
    else:
        targets = [(f"{cid}.{prop} (literal)", value)]
    for tpath, resolved in targets:
        if resolved is None:
            if optional:
                continue
            return [
                f"{ctype} {cid!r} binds {tpath} which resolved to nothing — "
                f"{prop} needs an array of rows"
            ]
        if not isinstance(resolved, list) or not all(isinstance(r, dict) for r in resolved):
            return [
                f"{ctype} {cid!r} binds {tpath} which resolved to "
                f"{_shape_name(resolved)}, not an array of rows"
            ]
    return []


def _band_problem(band: Any) -> str | None:
    """The rule that the numbers of a usual-range strip break (F128), or None. The clients draw no strip for the same
    values; ``tests/fixtures/a2ui/range-strip.json`` holds the three to one answer."""
    if not isinstance(band, dict):
        return "must be an object {value, low?, high?, tone?} or null"
    numbers: dict[str, float] = {}
    for name in ("value", "low", "high"):
        if name not in band:
            continue
        number = band[name]
        try:
            finite = type(number) in (int, float) and math.isfinite(number)
        except OverflowError:  # an int past the largest float
            finite = False
        if not finite:
            return f"{name} must be a finite number, not {number!r:.40}"
        numbers[name] = float(number)
    if "value" not in numbers:
        return "needs a value"
    if len(numbers) == 1:
        return "needs low or high"
    if "low" in numbers and "high" in numbers and numbers["low"] > numbers["high"]:
        return "low must not be above high"
    if not math.isfinite(max(numbers.values()) - min(numbers.values())):
        return "has numbers too far apart to draw"
    return None


def _column_rule_errors(comp: dict, by_id: dict[str, dict], full_model: dict) -> list[str]:
    """F096 §7.2 column rule: when DataTable.rows resolves to a non-empty list
    of row objects, every declared column key must appear in at least one row
    — an all-empty column is the F093 §1.1 partial render in a new costume.
    A column's ``range`` field (F128) must appear too, null included, and its
    numbers must make a strip.
    Runs only on rows that would pass the array rule; malformed columns are
    the grammar's to name."""
    cid = str(comp.get("id", ""))
    cols = comp.get("columns")
    rows_value = comp.get("rows")
    if not isinstance(cols, list):
        return []
    if isinstance(rows_value, dict) and isinstance(rows_value.get("path"), str):
        targets = _resolve_path_targets(comp, rows_value["path"], by_id, full_model) or []
    elif isinstance(rows_value, list):
        # A literal rows array is checked the same way (review P2) — the
        # array rule already validates literals, so must this one.
        targets = [(f"{cid}.rows (literal)", rows_value)]
    else:
        return []
    errors: list[str] = []
    for tpath, rows in targets:
        if not isinstance(rows, list):
            continue
        rows = [r for r in rows if not _is_truncation_marker(r)]
        if not rows or not all(isinstance(r, dict) for r in rows):
            continue
        for col in cols:
            key = col.get("key") if isinstance(col, dict) else None
            if isinstance(key, str) and key and not any(key in r for r in rows):
                errors.append(
                    f"DataTable {cid!r} column {key!r} is absent from every row of "
                    f"{tpath} — an empty column is a partial render; fix the key "
                    "or drop the column"
                )
            field = col.get("range") if isinstance(col, dict) else None
            if not isinstance(field, str) or not field:
                continue
            if not any(field in r for r in rows):
                errors.append(
                    f"DataTable {cid!r} range {field!r} is absent from every row of "
                    f"{tpath} — give the rows the field (null where there is no range) "
                    "or drop the range"
                )
            for i, row in enumerate(rows):
                problem = None if row.get(field) is None else _band_problem(row[field])
                if problem:
                    errors.append(f"DataTable {cid!r} row {i} of {tpath}: {field!r} {problem}")
                    break  # one bad row rejects the table — no N duplicates
        if errors:
            break
    return errors


def _chart_shape_errors(ctype: str, comp: dict, path: str, resolved: Any) -> list[str]:
    """Series-shape (rule 2), single-value (2b) and LineChart-arity (3) checks
    for ONE resolved chart target. Returned as a list so a repeat can validate
    every item independently (codex P2)."""
    errs: list[str] = []
    if not (isinstance(resolved, dict) and resolved.get("kind") == "series"):
        shape = (
            "an array"
            if isinstance(resolved, list)
            else "nothing"
            if resolved is None
            else type(resolved).__name__
        )
        errs.append(
            f"{ctype} {comp.get('id')!r} binds {path} which resolved to "
            f"{shape}, not a series — chart paths need a series-shaped source"
        )
        return errs
    # `points` must be an array: {kind:"series", points:{}} passes the kind
    # check but readSeries requires a list and renders "not a series" (codex P2).
    if not isinstance(resolved.get("points"), list):
        errs.append(
            f"{ctype} {comp.get('id')!r} binds {path}: series `points` must be an "
            f"array, got {type(resolved.get('points')).__name__}"
        )
        return errs
    # Sparkline and BarChart both read the default `v` key, so a MULTI-series
    # source (named keys, no `v`) renders "no data" despite valid rows.
    if ctype in _SINGLE_VALUE_CONSUMERS and isinstance(resolved.get("keys"), list):
        errs.append(
            f"{ctype} {comp.get('id')!r} binds {path}, a multi-series source "
            f"(keys {sorted(str(k) for k in resolved['keys'])}) — {ctype} "
            "reads a single-value (v) series; use LineChart or a single-key source"
        )
        return errs
    if ctype == "LineChart":
        specs = comp.get("series") or []
        if not specs:
            errs.append(f"LineChart {comp.get('id')!r} declares no series — name 1–4 keys")
        elif len(specs) > 4:
            errs.append(f"LineChart {comp.get('id')!r} has {len(specs)} series — max 4")
        # Declared keys are authoritative even when points is empty; else fall
        # back to the union across ALL points (a per-point non-finite reading is
        # omitted from that point), never points[0] alone.
        points = resolved.get("points") or []
        declared = resolved.get("keys")
        available = (
            {str(k) for k in declared}
            if isinstance(declared, list)
            else {k for p in points if isinstance(p, dict) for k in p if k != "t"}
        )
        if points or isinstance(declared, list):
            for spec in specs:
                key = spec.get("key") if isinstance(spec, dict) else None
                if isinstance(key, str) and key not in available:
                    errs.append(
                        f"LineChart {comp.get('id')!r} series key {key!r} is absent "
                        f"from the series (keys: {sorted(available)})"
                    )
    return errs


def _binding_rules(
    components: list[dict], source_data: dict, full_model: dict, bindings: list[str]
) -> list[str]:
    errors: list[str] = []

    # (1) Unread-source (F093 §1.1): a source that resolved non-empty must be
    # bound by SOMETHING, or its records are silently dropped and the model
    # inlined strings instead.
    for key, value in source_data.items():
        if not _is_nonempty(value):
            continue
        if not any(b == f"/{key}" or b.startswith(f"/{key}/") for b in bindings):
            errors.append(
                f"source {key!r} resolved data but no component binds /{key} — "
                "bind it (a chart, a repeat template, or a field) instead of "
                "inlining values"
            )

    # (1b) /meta is server-owned and `_merge_data_model` writes ONLY composedAt
    # there, so any other /meta/* binding resolves empty on every compose and
    # refresh — a note bound to /meta/reach would render blank forever (codex
    # P2 on #630). Name it, instead of letting the app ship a silent hole.
    for b in bindings:
        if b.startswith(f"/{_META_KEY}/") and b != f"/{_META_KEY}/composedAt":
            errors.append(
                f"binding {b} targets server-owned /{_META_KEY}, which holds only "
                "composedAt — bind a source field (e.g. /summary/reach) or use a literal"
            )

    by_id = {c["id"]: c for c in components if isinstance(c.get("id"), str)}
    for comp in components:
        ctype = comp.get("component")
        # (2)/(3) Series rules — charts and MetricCard.trend, through the ONE
        # resolver: a root lookup would false-reject a per-item chart (codex
        # round 4), a blanket skip lets `{trend:[]}` through (round 6), and
        # validating only item 0 lets a later heterogeneous item through
        # (round 7). An optional series prop resolving to nothing for an item
        # is the no-trend state (F096 §3.1), not an error.
        prop = _SERIES_PATH_PROPS.get(ctype)
        if prop is not None:
            path = comp.get(prop)
            if isinstance(path, str) and path.strip():  # blank: grammar's job
                targets = _resolve_path_targets(comp, path, by_id, full_model)
                per_item = (ctype, prop) in _OPTIONAL_DATA_PROPS and _is_per_item(comp, path, by_id)
                for tpath, resolved in targets or []:
                    if resolved is None and per_item:
                        continue
                    errs = _chart_shape_errors(ctype, comp, tpath, resolved)
                    if errs:
                        errors.extend(errs)
                        break  # one failing item rejects the chart — no N duplicates
        # (2c) Array rule + (2d) column rule (F096 §7.2).
        aprop = _ARRAY_VALUE_PROPS.get(ctype)
        if aprop is not None and aprop in comp:
            errors.extend(_array_rule_errors(ctype, comp, aprop, by_id, full_model))
        if ctype == "DataTable":
            errors.extend(_column_rule_errors(comp, by_id, full_model))

    # (4) Over-capacity / under-render (F093 §5.1 / AC7): a record-LIST source
    # bound only by FIXED indices that cover fewer than all records renders a
    # partial source as if complete. A repeat template (binds /key with no
    # index) covers all records, so it exempts the key.
    for key, value in source_data.items():
        if not isinstance(value, list) or not value:
            continue
        n = len(value)
        template_bound = any(b == f"/{key}" for b in bindings)
        if template_bound:
            continue
        prefix = f"/{key}/"
        prefix_bound = any(b.startswith(prefix) for b in bindings)
        indices = set()
        for b in bindings:
            if b.startswith(prefix):
                seg = b[len(prefix) :].split("/", 1)[0]
                if seg.isdigit():
                    indices.add(int(seg))
        # Coverage is the count of DISTINCT IN-RANGE bound indices — not max+1,
        # not the raw count, and not merely "some index binding exists". Binding
        # /key/11 of 12 has max+1 == n; n-1 real indices plus /key/999 has raw
        # count == n; binding only /key/foo (non-numeric) or /key/999 has ZERO
        # valid indices — all leave real records unrendered (codex P2). Only
        # indices inside range(n) render a record; a prefix binding with none
        # valid renders NOTHING, which is under-render at its worst.
        covered = {i for i in indices if i < n}
        if prefix_bound and len(covered) < n:
            errors.append(
                f"source {key!r} resolved {n} records but only {len(covered)} "
                "are bound by fixed index — use a repeat template so all render, "
                "never a partial slice of a complete source"
            )

    return errors


def _parse_json_object(raw: str) -> dict | None:
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


# Issue #620 gap 1 — verbs the micro-app grammar cannot perform under ANY
# model response. A refine option is not a dispatched action: `app_refine`
# appends the option's LABEL to the intent and re-composes against the SAME
# stored data_sources, so a button promising a file or a message is
# unsatisfiable by construction. F092.1 makes invented DATA visible (amber
# provenance); there was no equivalent for invented CAPABILITY, so a fake
# button was pixel-identical to a real one and surfaced a raw ValueError on
# press. Rejecting at compose is consistent with an unknown theme being a hard
# error rather than a silent default.
# Matched as COMMAND PHRASES, never bare substrings (codex P2). Containment
# alone reads "Group by sender" as send, "Email volume by week" as email, and
# "Compare attachment types" as attach — all legitimate analytical labels for
# mail/file dashboards. Rejecting those is worse than the bug being fixed:
# repeated false matches burn the repair loop and force a markdown fallback.
# So: imperative verbs only where they can ONLY be imperative — anchored at
# the start of the label, or in a phrase that has no noun reading.
_REFINE_COMMAND_RE = re.compile(
    # Imperative only where it can ONLY be imperative: anchored at the START of
    # the label, or inside a phrase with no noun reading ("email me", "save to").
    # So "Group by sender", "Email volume by week" and "Compare attachment
    # types" all pass — those are analytical labels for mail/file dashboards,
    # and rejecting them would burn the repair loop into a markdown fallback.
    # A label OPENING with the verb is still rejected even when a noun reading
    # exists ("Export trends by month"): leading-imperative is the strongest
    # signal available, and a rephrase costs one repair round while an
    # undeliverable button costs the user a raw ValueError.
    # NOTE: export/download/print/upload deliberately live in
    # _LEADING_ACTION_RE instead, so the analytical exemption applies to them
    # too — "Print volume by department" and "Download counts by file type" are
    # metrics, while "Export raw data" and "Print this" still fail (codex P2).
    # A leading messaging/scheduling verb followed by a determiner, possessive
    # or cadence word is imperative — "Email the report", "Notify the team",
    # "Schedule monthly digest". Followed by a measurement noun it is a noun
    # modifier and passes: "Email volume by week", "Send rate by hour".
    r"^\s*(?:e-?mail|send|notify|remind|text|share|schedule|deliver|post)\s+"
    r"(?:me|us|it|them|the|a|an|this|that|these|those|my|our|all|everyone|team|"
    r"daily|weekly|monthly|quarterly|nightly|hourly)\b"
    # A delivery target, but only when the verb OPENS the label — i.e. it is an
    # imperative clause: "Send report to Alice", "Email summary to ops". Not
    # anywhere, which matched "Compare email volume to last month" from `email`
    # through `to l` and rejected a perfectly good comparison (codex P2).
    r"|^\s*(?:e-?mail|send|deliver|post)\b[^,;]*\bto\s+\w"
    # The ONLY unanchored branch, and safe because the pronoun object makes it
    # imperative in every reading: "notify me", "send us". A bare noun after
    # the same verb ("send rate", "email volume") is analysis and passes.
    r"|\b(?:e-?mail|send|notify|remind|text)\s+(?:me|us|it|them)\b"
    # Everything below is START-ANCHORED. Four review rounds each found the
    # same defect in a different token — "Group by sender", "Email volume by
    # week", "Compare market share with last month", "Compare subscribe vs
    # purchase" — so the rule is now categorical rather than per-word: a verb
    # only counts as a command when it OPENS the label. Mid-label it is a noun
    # naming a metric or an event, and rejecting those burns the repair loop
    # into a markdown fallback, losing the whole app to save one button.
    r"|^\s*schedule\s+(?:a|an|the|this|daily|weekly|monthly|quarterly)\b"
    r"|^\s*save\s+(?:to|as)\b"
    r"|^\s*(?:export|download)\s+as\b"
    r"|^\s*share\s+(?:via|with|to)\b"
    r"|^\s*subscribe\s+(?:to|me|us)\b"
    # File-generation imperatives — "Generate CSV", "Create a PDF", "Open in
    # Excel". No component emits a file, so these are as undeliverable as
    # export; pressing one just recomposes the same data (codex P2).
    r"|^\s*(?:generate|create|produce|make|open|render|build)\b[^,;]{0,24}"
    r"\b(?:csv|pdf|xlsx?|excel|spreadsheet|zip|docx?)\b"
    # Calendar/reminder imperatives — "Add to calendar", "Set a reminder",
    # "Create calendar event", "Book a slot". None open with a delivery verb,
    # and `create` only matched the file branch (codex P2). A micro-app has no
    # component that writes a calendar any more than it has one that emails.
    r"|^\s*(?:add|create|make|set|book|schedule)\b[^,;]{0,24}"
    r"\b(?:calendar|reminder|event|invite|meeting|appointment|slot)\b",
    re.IGNORECASE,
)


# A delivery/scheduling verb OPENING the label, with any object at all —
# "Email report", "Notify stakeholders", "Remind Alice", "Schedule digest".
# Enumerating the objects that may follow could never keep up (codex P2), so
# the default for a leading action verb is INVERTED: it is a command unless
# the label reads analytically.
_LEADING_ACTION_RE = re.compile(
    r"^\s*(?:e-?mail|send|notify|remind|text|share|schedule|deliver|post|subscribe"
    r"|export|download|print|upload"
    # MUTATION verbs (codex P2). A micro-app is read-only by construction —
    # the grammar bans every input component — so "Archive completed tasks",
    # "Delete old records", "Approve request" and "Mark all as read" are as
    # undeliverable as an export. The analytical exemption still applies:
    # "Approval rate by reviewer" and "Delete volume per day" are metrics.
    r"|archive|delete|remove|approve|reject|dismiss|resolve|close|acknowledge"
    r"|mark|assign|rename|edit|update|merge|cancel|retry|restart|snooze|mute"
    r"|clear|purge|reset)\b",
    re.IGNORECASE,
)

# ...and this is what "reads analytically" means. These markers are what a
# metric label has and an imperative does not: a grouping ("by week"), a
# comparison ("vs"), or a measurement noun. "Email volume by week" and "Send
# rate by hour" survive; "Email report" does not.
_ANALYTICAL_RE = re.compile(
    # "by" groups — unless it introduces a DEADLINE ("Schedule review by
    # Monday"), which is a command, not a grouping (codex P2).
    r"\bby\b(?!\s+(?:mon|tues?|wed|thur?s?|fri|sat|sun|tomorrow|today|tonight|"
    r"eod|eow|noon|midnight|next|end\b|\d))"
    r"|\b(?:per|vs\.?|versus|between|across|over)\b"
    # Measurement nouns only. Deliberately NOT summary/overview/report/digest:
    # those are things you would EMAIL, so listing them as analytical exempted
    # "Email summary" and "Send overview" — the exemption was swallowing the
    # very commands it sits behind (codex P2).
    r"|\b(?:trend|trends|rate|rates|volume|count|counts|total|totals|share of|"
    r"ratio|average|median|mean|percentile|growth|distribution|breakdown|"
    r"histogram|funnel|leaderboard|activity|latency|throughput|adherence|"
    r"conversion|split|mix|cohort|heatmap)\b",
    re.IGNORECASE,
)


def _refine_capability_errors(raw: Any) -> list[str]:
    """Repair errors for refine options promising capabilities that do not
    exist. Checked on the RAW model output, before _clean_refine_options
    quietly normalizes it."""
    errors: list[str] = []
    if not isinstance(raw, list):
        return errors
    for opt in raw[:4]:
        if not isinstance(opt, dict):
            continue
        label = str(opt.get("label") or "").strip()
        match = _REFINE_COMMAND_RE.search(label)
        if match is None:
            leading = _LEADING_ACTION_RE.match(label)
            if leading and not _ANALYTICAL_RE.search(label):
                match = leading
        if match:
            errors.append(
                f"refine option {label!r} promises {match.group(0).strip()!r}, which no "
                "micro-app component can do — refine RE-RENDERS the existing data "
                "sources, it cannot export, send or schedule anything. Offer a "
                "different view of the same data instead."
            )
    return errors


def _clean_refine_options(raw: Any) -> list[dict]:
    """Normalize the model's refine options, dropping any the system cannot
    deliver.

    A capability failure DROPS the option rather than failing validation
    (issue #620). Eight review rounds established that no lexical rule
    separates "Print volume by department" (a metric) from "Schedule report
    distribution across teams" (a command) — they are the same shape, and the
    distinction is semantic. So the classifier is treated as what it is: a
    heuristic. Wiring a heuristic into `_validate` made every misjudgement
    cost the WHOLE APP, because repeated rejections exhaust the repair loop
    into the markdown fallback. Dropping instead bounds the blast radius to
    one button: a false positive loses an option nobody may have wanted, a
    false negative leaves today's behaviour. The prompt, which now states that
    refine re-renders existing sources, is what actually prevents these at
    source; this is the backstop.
    """
    if not isinstance(raw, list):
        return []
    out = []
    for opt in raw[:4]:
        if not isinstance(opt, dict):
            continue
        oid = str(opt.get("id") or "").strip()
        label = str(opt.get("label") or "").strip()
        if not (oid and label):
            continue
        undeliverable = _refine_capability_errors([opt])
        if undeliverable:
            logger.info("F092.1 dropped refine option: %s", undeliverable[0])
            continue
        out.append({"id": oid[:60], "label": label[:80]})
    return out


# Per-SOURCE cap on the prompt's data sample. A single 4000-char cap over the
# whole block (pre-F096) cut the LAST sources mid-JSON once an app declared
# 5-7 of them — a report is the first archetype that does — so the model
# guessed those shapes. 800 chars each keeps every source visible; the
# structure is what matters, `_sample` already drops the bulk.
_SOURCE_SAMPLE_CHARS = 800


def _source_tag(value: Any) -> str:
    """The [kind] marker the model binds against (F094 §5, F096 §8.1): a
    top-level series is chartable; a record list whose records carry a series
    is chartable PER ITEM through a repeat template, and the tag names the
    key so the model does not have to find it in a truncated sample."""
    if is_series(value):
        return "series — chartable"
    if isinstance(value, list):
        first = next((r for r in value if isinstance(r, dict)), None)
        if first is not None:
            keys = sorted(k for k, v in first.items() if is_series(v))
            if keys:
                return f"records; each carries a series at: {', '.join(keys)}"
    return "records"


def _source_description(source_data: dict) -> str:
    parts = []
    for key, value in source_data.items():
        sample = json.dumps(_sample(value), default=str, ensure_ascii=False)
        if len(sample) > _SOURCE_SAMPLE_CHARS:
            sample = sample[:_SOURCE_SAMPLE_CHARS] + " …(truncated)"
        parts.append(f'"{key}" [{_source_tag(value)}]: {sample}')
    return "{\n" + ",\n".join(parts) + "\n}"


def _sample(value: Any) -> Any:
    """First items / truncated shape so the prompt shows structure, not bulk."""
    if isinstance(value, list):
        return value[:2] + ([f"... {len(value) - 2} more"] if len(value) > 2 else [])
    if isinstance(value, dict):
        return {k: _sample(v) for k, v in list(value.items())[:8]}
    if isinstance(value, str) and len(value) > 200:
        return value[:200] + "…"
    return value


__all__ = ["SurfaceComposer", "ComposedApp", "UnknownSourceError"]
