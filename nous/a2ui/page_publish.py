"""Publish verified companion pages. The model never supplies a card id or approval."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from nous.storage.models import A2uiSurface

from . import page_checks
from .builders.approval import approval_gate
from .dsl import BuiltSurface
from .page_data import SOURCES, declarations, query_data
from .pages import PageClosed, PageContent, PageError, read_version, validate_links

log = logging.getLogger(__name__)

DESCRIPTION = (
    "Use text for plain information. Questions, approvals and actions always need a card. "
    "For tables, numbers or simple charts use a micro app. When unsure use a card. "
    "Use publish_page only for a free layout, drawing, animation, simulation or WebAssembly. "
    "Write a complete inline HTML document in the workspace. Put heavy work in a worker. "
    "Call nous.onData(callback) for the model and nous.ready() within ten seconds. "
    "Declare data_sources (source, key, params) for live updates. Use refresh_seconds=0 for manual only. "
    "Declare up to five queries with id, source, fixed params, inputs and a valid example. "
    "Inputs have type choice (values), number (integer min/max), date (optional min/max) or "
    "text (max_length up to 200 for facts_search.q only). Scripts need describes and take choices as inputs. "
    "Call nous.ready() before awaiting nous.query(id, inputs). Show useful fallback content on failure. "
    "With can_ask=true, call nous.ask(text) only after a press. Name the question on the button, "
    "show that Nous is answering, show the answer as text and offer a useful fallback on failure. "
    "On refused, give a short hint to press again. Approvals and changes stay on cards. "
    "Use nous.openLink(id) for declared HTTPS links. No network, external files, onclick or eval. "
    "Give a reason for a new page. Reuse dedup_key to update it or restore a saved version. "
    "Size the page by its content, not by 100vh. "
    "For a chat page, Use a card instead sends a suggested message if chat is allowed. Do not wait for it."
)


class Publish(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    file_path: str | None = None
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=2000)
    reason: str = Field(default="", max_length=500, description="One sentence explaining what cards cannot show.")
    data_sources: list[dict] = Field(default_factory=list)
    queries: list[dict] = Field(default_factory=list, max_length=5)
    can_ask: bool = False
    refresh_seconds: int | None = None
    data_model: dict = Field(default_factory=dict)
    links: list[dict] = Field(default_factory=list, max_length=10, description="Each has an id, label and HTTPS url.")
    dedup_key: str | None = Field(default=None, min_length=1, max_length=200)
    dry_run: bool = False
    restore_version: int | None = Field(default=None, ge=1, le=2147483647)


def text_values(value):
    """Displayed strings, without object keys, identifiers or numbers."""
    if isinstance(value, dict):
        for key, child in sorted(value.items()):
            if not re.search(r"(?:^|[_-])(?:uu)?ids?$|(?:Id|ID|Uuid|UUID)s?$", key):
                yield from text_values(child)
    elif isinstance(value, list):
        for child in value:
            yield from text_values(child)
    elif isinstance(value, str) and value.strip():
        if re.fullmatch(r"\d{4}-\d\d-\d\d(?:[T ][\d:.+Z-]+)?|\d\d?:\d\d(?::\d\d)?", value.strip()):
            return
        if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?|[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}", value.strip(), re.I):
            yield value.strip()


async def check_text(service, source, visible, data):
    model = {k: v for k, v in data["model"].items() if k != "meta"}
    prose = " ".join([*visible, *text_values(model)])
    if len(prose) > 48_000:
        raise PageError("The page has too much text data. Keep page text and data together within 48,000 characters.")
    all_text = "\n".join([prose, source, json.dumps(data, ensure_ascii=False, allow_nan=False)])
    if not service._heart or await service._heart.censors.page_blocked(all_text, prose):
        raise PageError("Page blocked by a stop rule or the checks are unavailable.")


async def check_document(service, html, document, details, *, patterns_only=False):
    visible = [
        details["title"],
        details["summary"],
        *(v for link in details["links"] for v in link.values()),
        *details.get("reads", []),
        *document.visible,
    ]
    data = {key: details.get(key) for key in ("model", "sources", "reason", "queries")}
    if patterns_only:
        raw = "\n".join([*visible, html, json.dumps(data, ensure_ascii=False, allow_nan=False)])
        if not service._heart or await service._heart.censors.page_blocked(raw, ""):
            raise PageError("Page blocked by a stop rule or the checks are unavailable.")
        return
    await check_text(service, html, visible, data)


async def check_refresh(service, surface, patches):
    frame = surface.components[0]
    row = await read_version(service, surface.surface_id, frame["version"])
    if not row or not service._settings.a2ui_page_cards_enabled:
        raise PageError("This page is no longer available.")
    document = await asyncio.to_thread(page_checks.Document().parse, row.html)
    await check_document(
        service,
        row.html,
        document,
        {
            "title": surface.title,
            "summary": frame["summary"],
            "links": frame["links"],
            "model": surface.data_model | patches,
            "sources": surface.app_spec["data_sources"],
            "queries": surface.app_spec.get("queries", []),
            "reads": frame.get("reads", []),
            "reason": surface.app_spec.get("reason", ""),
        },
    )


async def resolve_data(service, declarations):
    values = await service.page_sources.resolve(declarations, for_compose=False, page=True) if declarations else {}
    values["meta"] = {"composedAt": datetime.now(UTC).isoformat(timespec="seconds"), "live": bool(declarations)}
    return values


def card(content, details):
    return BuiltSurface(
        kind="page",
        origin=details["origin"],
        title=details["title"],
        priority=1,
        allowed_actions=["app.close"],
        components=[
            {
                "id": "root",
                "component": "PageFrame",
                "version": content.version,
                "summary": details["summary"],
                "minHeight": 320,
                "asks": details.get("asks", False),
                "refreshSeconds": details.get("interval", 0),
                "queries": [q["id"] for q in details.get("queries", [])],
                "reads": details.get("reads", []),
                "links": details["links"],
            }
        ],
        data_model=details["model"],
        app_spec={
            "data_sources": details["sources"],
            "reason": details["reason"],
            "queries": details.get("queries", []),
            "grants": details.get("grants", []),
        },
        page=content,
    )


async def choose_page(service, surface, option):
    if option == "card":
        return "Noted. Nous will not open this page."
    if option != "open" or not service._settings.a2ui_page_cards_enabled:
        raise PageError("Pages are unavailable.")
    details = surface.app_spec["page_request"]
    row = await read_version(service, surface.surface_id, 1, kind="approval_gate")
    if row is None and details.get("previous"):
        raise PageClosed("This page was closed.")
    if row is None or row.size_bytes > service._settings.a2ui_page_max_bytes:
        raise PageError("This page is no longer available.")
    # Approval can arrive after the owner has changed the stop rules.
    document = await asyncio.to_thread(page_checks.Document().parse, row.html)
    await check_document(service, row.html, document, details)
    content = PageContent(row.html, details.get("version", 1), row.script_hashes, details.get("previous"))
    built = card(content, details)
    built.replaces_approval = surface.surface_id
    sid = await service.push_built(built, dedup_key=details["key"], reserved_key_ok=True, session_id=surface.session_id)
    log.info("publish_page id=%s version=%s hash=%s result=approved", sid, content.version, row.sha256)
    return "Opened page"


def prune_reviews(root: Path):
    """Only expire our finished trials, never a user's folder or a trial still running."""
    finished = []
    for folder in root.iterdir():
        if not re.fullmatch("[0-9a-f]{32}", folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        marker = folder / ".nous-page-review"
        if marker.is_file() and not marker.is_symlink():
            finished.append((marker.stat().st_mtime_ns, folder))
    for _, folder in sorted(finished, reverse=True)[20:]:
        for name in ("390.png", "1254.png", ".nous-page-review"):
            (folder / name).unlink(missing_ok=True)
        if not any(folder.iterdir()):
            folder.rmdir()


def approval_summary(reads, summary, reason):
    def compact(text):
        return re.sub(r"\n(?:[^\S\n]*\n)+", "\n\n", "\n".join(text.splitlines()))

    sections = []
    if reads:
        sections.append("This page can read:\n" + "\n".join(reads))
    sections.extend([compact(summary), "Why a page: " + compact(reason)])
    return "\n\n".join(sections)


async def publish(service, request: Publish, *, origin: str, session_id=None, suggested_step=False):
    settings = service._settings
    if not settings.a2ui_page_cards_enabled:
        raise PageError("Pages are disabled.")
    validate_links(request.links)
    key = "page:" + (request.dedup_key or uuid.uuid4().hex)
    ask_key = "page-ask:" + key.removeprefix("page:")
    async with service._db.session() as session:
        pending = await session.scalar(
            select(A2uiSurface.surface_id).where(
                A2uiSurface.agent_id == settings.agent_id,
                A2uiSurface.dedup_key == ask_key,
                A2uiSurface.kind == "approval_gate",
                A2uiSurface.status == "live",
            )
        )
        if pending:
            raise PageError("This page is waiting for approval.")
        old = await session.scalar(
            select(A2uiSurface).where(
                A2uiSurface.agent_id == settings.agent_id,
                A2uiSurface.dedup_key == key,
                A2uiSurface.kind == "page",
                A2uiSurface.status == "live",
            )
        )
    if suggested_step:
        spec = old.app_spec if old and old.app_spec else {}
        if request.data_sources or request.queries or spec.get("data_sources") or spec.get("queries"):
            raise PageError("A pressed step cannot add or replace a page with live reads.")
    if old is None and not request.reason:
        raise PageError("Explain in one sentence what ordinary cards cannot show.")
    if bool(request.file_path) == bool(request.restore_version):
        raise PageError("Give either file_path or restore_version.")
    if request.restore_version:
        row = await read_version(service, old.surface_id, request.restore_version) if old else None
        if row is None or row.size_bytes > settings.a2ui_page_max_bytes:
            raise PageError("Choose a saved version of the open page using its dedup_key.")
        html = row.html
    else:
        html = await asyncio.to_thread(
            page_checks.read_html, settings.workspace_dir, request.file_path, settings.a2ui_page_max_bytes
        )
    document = await asyncio.to_thread(page_checks.Document().parse, html)
    version = old.components[0]["version"] + 1 if old else 1
    previous = old.surface_id if old else None
    content = PageContent(html, version, document.hashes, previous)
    scope = declarations(request.data_sources, request.queries, request.refresh_seconds)
    model = request.data_model.copy()
    reason = request.reason or (old.app_spec or {}).get("reason", "")
    details = dict(
        title=request.title,
        summary=request.summary,
        origin=origin,
        links=request.links,
        reason=reason,
        model=model,
        key=key,
        sources=request.data_sources,
        asks=request.can_ask,
        queries=request.queries,
        previous=previous,
        version=version,
        **scope,
    )
    examples = {}
    if request.data_sources or request.queries:
        await check_document(service, html, document, details, patterns_only=True)
    model.update(await resolve_data(service, request.data_sources))
    await check_document(service, html, document, details)
    for query in request.queries:
        result = await query_data(service, query, query["example"])
        await check_text(service, "", [], {"model": {"result": result}})
        examples[query["id"]] = result
    built = card(content, details)
    built.validate()
    workspace = Path(settings.workspace_dir).resolve()
    review = workspace / ".page-review" / uuid.uuid4().hex
    if not review.resolve().is_relative_to(workspace):
        raise PageError("Keep the page review directory inside the workspace.")
    review.mkdir(parents=True, mode=0o700)
    try:
        await page_checks.trial(
            content,
            model,
            document.modules,
            review,
            **({"examples": examples} if examples else {}),
            **({"asks": True} if request.can_ask else {}),
        )
    finally:
        try:
            (review / ".nous-page-review").touch()
            await asyncio.to_thread(prune_reviews, review.parent)
        except OSError:
            log.warning("Could not prune page review pictures")
    result = {"version": version, "sha256": content.digest, "review": str(review.relative_to(workspace))}
    if request.dry_run:
        return dict(result, status="dry_run")
    if not request.dedup_key:
        result["dedup_key"] = key.removeprefix("page:")
    granted = (old.app_spec or {}).get("grants", []) if old else []
    added = set(scope["grants"]).difference(granted)
    if added or (old is None and settings.a2ui_page_cards_ask_first):
        built = approval_gate(
            {
                "title": request.title,
                "summary": approval_summary(scope["reads"], request.summary, reason),
                "owner_draft": True,
                "recommend_first": False,
                "options": [
                    {"id": "open", "label": "Allow" if added else "Open page"},
                    {"id": "card", "label": "Keep the current page" if old else "Use a card instead"},
                ],
            }
        )
        built.app_spec = {"page_request": details}
        built.page = PageContent(html, 1, document.hashes)
        key = ask_key
    sid = await service.push_built(built, dedup_key=key, reserved_key_ok=True, session_id=session_id)
    return dict(result, status="published" if built.kind == "page" else "awaiting_approval", surface_id=sid)


def register_page_tool(dispatcher, service, autonomy):
    from nous.api.tools import _tool_error

    settings = service._settings

    async def publish_page(*, _is_background=False, _session_id=None, _suggested_step=False, **kwargs):
        try:
            request = Publish.model_validate(kwargs)
            if (request.data_sources or request.queries) and not dispatcher.is_registered("compose_surface"):
                raise PageError("Page reads require compose_surface in this turn.")
            async with asyncio.timeout(settings.a2ui_page_publish_timeout_seconds):
                result = await publish(
                    service,
                    request,
                    origin="agent" if _is_background else "chat",
                    session_id=_session_id,
                    suggested_step=_suggested_step,
                )
        except ValidationError:
            return _tool_error("Check the page fields, title and summary.")
        except PageError as exc:
            log.info("publish_page refused")
            return _tool_error(str(exc))
        except TimeoutError:
            return _tool_error("Page publication timed out. Check the card before retrying.")
        except Exception as exc:
            log.warning("publish_page failed (%s)", type(exc).__name__)
            return _tool_error(
                "Could not complete page checks or save this version. Check the sources and page status."
            )
        log.info(
            "publish_page id=%s version=%s hash=%s result=%s",
            result.get("surface_id"),
            result["version"],
            result["sha256"],
            result["status"],
        )
        return {"content": [{"type": "text", "text": json.dumps(result)}]}

    def apply(settings, old, enabled):
        if not enabled:
            dispatcher.unregister("publish_page")
            return
        schema = Publish.model_json_schema()
        schema["description"] = DESCRIPTION
        schema["properties"]["data_sources"]["items"] = {
            "type": "object",
            "required": ["source", "key"],
            "properties": {
                "key": {"type": "string"},
                "source": {"type": "string", "enum": sorted(SOURCES)},
                "params": {"type": "object"},
                "describes": {"type": "string", "maxLength": 80},
            },
        }
        props = schema["properties"]["data_sources"]["items"]["properties"].copy()
        del props["key"]
        schema["properties"]["queries"]["items"] = {
            "type": "object",
            "required": ["id", "source", "example"],
            "properties": {
                **props,
                "id": {"type": "string"},
                "inputs": {"type": "object"},
                "example": {"type": "object"},
            },
        }
        dispatcher.register("publish_page", publish_page, schema)

    if settings.a2ui_page_cards_enabled:
        apply(settings, None, True)
    if autonomy is not None:
        autonomy.on_apply("a2ui_page_cards_enabled", apply)
