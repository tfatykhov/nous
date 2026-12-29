"""F092: typed builder DSL for A2UI surfaces.

Thin helpers that accumulate the flat component list; the enforcement is
``BuiltSurface.build()`` running the schema + structural validators, so a
builder that emits invalid A2UI fails its unit test, not production.

Surface ids and nonces are minted by the SurfaceService at persist time —
builders describe content only. Component helpers return plain dicts; only
properties actually used by the v1 builders are modeled.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from .validator import (
    NOUS_CORE_CATALOG_ID,
    validate_envelope,
    validate_structure,
)


class SurfaceValidationError(ValueError):
    """Raised when a builder emits an invalid surface."""

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__(f"invalid A2UI surface: {errors[:3]}")


if TYPE_CHECKING:
    from .pages import PageContent


@dataclass
class BuiltSurface:
    """Everything a surface is, minus the identity the service mints."""

    kind: str
    origin: str
    title: str
    catalog_id: str = NOUS_CORE_CATALOG_ID
    priority: int = 0
    allowed_actions: list[str] = field(default_factory=list)
    components: list[dict] = field(default_factory=list)
    data_model: dict = field(default_factory=dict)
    trace_id: str | None = None
    expires_in: timedelta | None = None
    # F092.1: server-authoritative micro-app spec (refine options, data
    # sources, provenance, compose metadata). Persisted to the surface row;
    # never shipped to the client.
    app_spec: dict | None = None
    page: PageContent | None = field(default=None, repr=False)
    replaces_approval: str | None = None  # delivery only, never part of the page

    def validate(self) -> None:
        """Schema + structural validation; raises SurfaceValidationError."""
        probe = {
            "version": "v1.0",
            "createSurface": {
                "surfaceId": "nous:probe:probe:000000",
                "catalogId": self.catalog_id,
                "components": self.components,
                "dataModel": self.data_model,
            },
        }
        errors = validate_envelope(probe)
        errors += validate_structure(self.components, self.allowed_actions)
        frames = [c for c in self.components if c.get("component") == "PageFrame"]
        if self.kind == "page":
            if (
                len(frames) != 1 or len(self.components) != 1
                or self.allowed_actions != ["app.close"] or self.priority not in (0, 1)
            ):
                errors.append({"message": "A page requires one PageFrame, app.close and priority 0 or 1"})
            elif not errors:
                from .pages import PageError, validate_links

                try:
                    validate_links(frames[0]["links"])
                except PageError as exc:
                    errors.append({"message": str(exc)})
        elif frames:
            errors.append({"message": "Only a page can have a PageFrame"})
        if errors:
            raise SurfaceValidationError(errors)


class Surface:
    """Accumulator used by builders: ``s = Surface(...); s.data(...); s.add(...)``."""

    def __init__(
        self,
        *,
        kind: str,
        origin: str,
        title: str,
        catalog_id: str = NOUS_CORE_CATALOG_ID,
        priority: int = 0,
        allowed_actions: list[str] | None = None,
        trace_id: str | None = None,
        expires_in: timedelta | None = None,
    ):
        self._built = BuiltSurface(
            kind=kind,
            origin=origin,
            title=title,
            catalog_id=catalog_id,
            priority=priority,
            allowed_actions=list(allowed_actions or []),
            trace_id=trace_id,
            expires_in=expires_in,
        )

    def data(self, model: dict) -> Surface:
        self._built.data_model = model
        return self

    def add(self, *components: dict) -> Surface:
        self._built.components.extend(components)
        return self

    def build(self) -> BuiltSurface:
        self._built.validate()
        return self._built


def _clean(props: dict) -> dict:
    return {k: v for k, v in props.items() if v is not None}


def event(name: str, context: dict | None = None) -> dict:
    return {"event": _clean({"name": name, "context": context or {}})}


def local_time(value: Any, pattern: str) -> dict:
    """A text with a time, which each client writes in its reader's own zone (the catalog's ``formatDate``). ``value``
    is an ISO time or a binding to one; the words of ``pattern`` stand in single quotes, so they cannot hold one.
    A client shows nothing for a value it cannot read: put words that must stay in a Text of their own."""
    return {"call": "formatDate", "args": {"value": value, "format": pattern}}


def Text(id: str, text: Any, *, variant: str | None = None) -> dict:
    return _clean({"id": id, "component": "Text", "text": text, "variant": variant})


def Column(id: str, *, children: Any, justify: str | None = None, align: str | None = None) -> dict:
    return _clean({"id": id, "component": "Column", "children": children, "justify": justify, "align": align})


def Row(id: str, *, children: Any, justify: str | None = None, align: str | None = None) -> dict:
    return _clean({"id": id, "component": "Row", "children": children, "justify": justify, "align": align})


def List_(id: str, *, children: Any, direction: str | None = None) -> dict:
    return _clean({"id": id, "component": "List", "children": children, "direction": direction})


def Card(id: str, *, child: str) -> dict:
    return {"id": id, "component": "Card", "child": child}


def Divider(id: str, *, axis: str | None = None) -> dict:
    return _clean({"id": id, "component": "Divider", "axis": axis})


def Button(id: str, *, child: str, action: dict, variant: str | None = None) -> dict:
    # variant must be a LITERAL enum string: the basic catalog does not accept
    # a data binding here (the F092 spec's Appendix A example does, and is
    # invalid against the catalog it cites — builders know their options at
    # build time, so per-option buttons carry literal variants instead).
    return _clean({"id": id, "component": "Button", "child": child, "action": action, "variant": variant})


def TextField(id: str, *, label: Any, value: Any = None, variant: str | None = None) -> dict:
    return _clean({"id": id, "component": "TextField", "label": label, "value": value, "variant": variant})


def CheckBox(id: str, *, label: Any, value: Any) -> dict:
    return {"id": id, "component": "CheckBox", "label": label, "value": value}


def ApprovalPanel(
    id: str,
    *,
    title: Any,
    summary: Any = None,
    risk: Any = None,
    recommendation: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "ApprovalPanel",
            "title": title,
            "summary": summary,
            "risk": risk,
            "recommendation": recommendation,
        }
    )


def ActionReviewCard(
    id: str,
    *,
    title: Any,
    did: Any,
    why: Any = None,
    cost: Any = None,
    compensation: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "ActionReviewCard",
            "title": title,
            "did": did,
            "why": why,
            "cost": cost,
            "compensation": compensation,
        }
    )


def StatTile(id: str, *, label: Any, value: Any, delta: Any = None, intent: str | None = None) -> dict:
    return _clean(
        {
            "id": id,
            "component": "StatTile",
            "label": label,
            "value": value,
            "delta": delta,
            "intent": intent,
        }
    )


def KeyValueTable(id: str, *, rows: Any) -> dict:
    return {"id": id, "component": "KeyValueTable", "rows": rows}


def DecisionCard(
    id: str,
    *,
    decisionId: Any,
    description: Any,
    confidence: Any = None,
    stakes: Any = None,
    category: Any = None,
    outcome: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "DecisionCard",
            "decisionId": decisionId,
            "description": description,
            "confidence": confidence,
            "stakes": stakes,
            "category": category,
            "outcome": outcome,
        }
    )


def ConfidenceMeter(id: str, *, value: Any) -> dict:
    return {"id": id, "component": "ConfidenceMeter", "value": value}


def MemoryGraph(id: str, *, nodes: Any, edges: Any, focusNodeId: Any = None) -> dict:
    return _clean(
        {"id": id, "component": "MemoryGraph", "nodes": nodes, "edges": edges, "focusNodeId": focusNodeId}
    )


def DagGraph(id: str, *, nodes: Any, edges: Any) -> dict:
    return _clean({"id": id, "component": "DagGraph", "nodes": nodes, "edges": edges})


# --- F092.1 micro-app components ------------------------------------------


def AppHeader(
    id: str,
    *,
    title: Any,
    # A binding ({"path": "/meta/composedAt"}), not a literal — app.refresh
    # patches the data model only, and a literal stamp would keep saying
    # "2h ago" over fresh data (rev-ui #1).
    composedAt: Any,
    subtitle: Any = None,
    staleAfterS: float | None = None,
    note: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "AppHeader",
            "title": title,
            "subtitle": subtitle,
            "composedAt": composedAt,
            "staleAfterS": staleAfterS,
            "note": note,
        }
    )


def AppFooter(id: str, *, refineOptions: Any = None, showRefresh: bool = True) -> dict:
    return _clean(
        {
            "id": id,
            "component": "AppFooter",
            "refineOptions": refineOptions,
            "showRefresh": showRefresh,
        }
    )


def Section(
    id: str,
    *,
    title: str,
    child: str,
    provenance: str | None = None,
    layout: str | None = None,
    caption: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "Section",
            "title": title,
            "child": child,
            "provenance": provenance,
            "layout": layout,
            "caption": caption,
        }
    )


def StatRow(id: str, *, children: list[str]) -> dict:
    return {"id": id, "component": "StatRow", "children": children}


def Timeline(id: str, *, items: Any) -> dict:
    return {"id": id, "component": "Timeline", "items": items}


# --- F094 chart primitives (binding-mandatory; renderer-owned SVG) --------


def Sparkline(
    id: str,
    *,
    path: str,
    label: str | None = None,
    tone: str | None = None,
    trendline: bool | None = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "Sparkline",
            "path": path,
            "label": label,
            "tone": tone,
            "trendline": trendline,
        }
    )


# --- F096 report vocabulary (tone ∈ neutral|ok|warn|crit; values preformatted) --


def MetricCard(
    id: str,
    *,
    label: Any,
    value: Any,
    unit: Any = None,
    delta: Any = None,
    tone: str | None = None,
    caption: Any = None,
    trend: str | None = None,
    trendline: bool | None = None,
    footnote: Any = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "MetricCard",
            "label": label,
            "value": value,
            "unit": unit,
            "delta": delta,
            "tone": tone,
            "caption": caption,
            "trend": trend,
            "trendline": trendline,
            "footnote": footnote,
        }
    )


def ScoreCard(
    id: str,
    *,
    title: Any,
    status: Any,
    tone: str | None = None,
    value: Any = None,
    unit: Any = None,
    caption: Any = None,
    items: Any = None,
    note: Any = None,
    format: str | None = None,
) -> dict:
    """``format`` ("figure" | "prose") overrides the renderer's per-row
    figure/prose inference for the whole card; omit to let it infer."""
    return _clean(
        {
            "id": id,
            "component": "ScoreCard",
            "title": title,
            "status": status,
            "tone": tone,
            "value": value,
            "unit": unit,
            "caption": caption,
            "items": items,
            "note": note,
            "format": format,
        }
    )


def DeltaList(id: str, *, rows: Any, empty_text: str | None = None) -> dict:
    return _clean({"id": id, "component": "DeltaList", "rows": rows, "emptyText": empty_text})


def DataTable(id: str, *, columns: list[dict], rows: Any, empty_text: str | None = None) -> dict:
    return _clean(
        {
            "id": id,
            "component": "DataTable",
            "columns": columns,
            "rows": rows,
            "emptyText": empty_text,
        }
    )


def ChipRow(id: str, *, items: Any) -> dict:
    return {"id": id, "component": "ChipRow", "items": items}


def LineChart(
    id: str,
    *,
    path: str,
    series: list[dict],
    label: str | None = None,
    xLabel: str | None = None,
    yLabel: str | None = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "LineChart",
            "path": path,
            "series": series,
            "label": label,
            "xLabel": xLabel,
            "yLabel": yLabel,
        }
    )


def BarChart(
    id: str,
    *,
    path: str,
    label: str | None = None,
    orientation: str | None = None,
    tone: str | None = None,
) -> dict:
    return _clean(
        {
            "id": id,
            "component": "BarChart",
            "path": path,
            "label": label,
            "orientation": orientation,
            "tone": tone,
        }
    )
