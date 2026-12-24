"""Web tools for the Nous agent: web_search and web_fetch.

Gives the agent web access capabilities, gated by cognitive frames.
Uses a separate httpx client (NOT AgentRunner's — that has API credentials).
"""

from __future__ import annotations

import html as html_module
import logging
import re
import time
from typing import TYPE_CHECKING, Any

import httpx

from nous.api.injection_screen import screen_tool_result
from nous.api.safe_fetch import FetchRefused, _is_url_safe, fetch_checked  # noqa: F401
from nous.api.tools import ToolDispatcher, _tool_error
from nous.config import Settings

if TYPE_CHECKING:
    from nous.api.search_router import SearchRouter
    from nous.events import EventBus

logger = logging.getLogger(__name__)

# web_fetch's hard ceiling on max_chars, whatever the caller or the setting asks for.
_WEB_FETCH_CEILING_CHARS = 200_000

# Rate limit state (in-memory, resets on restart)
_rate_limit: dict[str, Any] = {"date": "", "count": 0}


def _mcp_response(text: str) -> dict[str, Any]:
    """Build MCP-format response."""
    return {"content": [{"type": "text", "text": text}]}


def _check_rate_limit(settings: Settings) -> str | None:
    """Check and increment daily rate limit.

    Returns error message if limit exceeded, None if OK.
    """
    today = time.strftime("%Y-%m-%d")

    if _rate_limit["date"] != today:
        _rate_limit["date"] = today
        _rate_limit["count"] = 0

    limit = settings.web_search_daily_limit
    current = _rate_limit["count"]

    if current >= limit:
        return f"Daily web search limit reached ({limit}). Resets tomorrow."

    _rate_limit["count"] = current + 1

    if current >= int(limit * 0.8):
        logger.warning("Web search rate limit at %d/%d (%.0f%%)", current + 1, limit, (current + 1) / limit * 100)

    return None


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------


async def _web_search(
    query: str,
    count: int = 5,
    freshness: str | None = None,
    *,
    _settings: Settings,
    _http: httpx.AsyncClient,
    _router: SearchRouter | None = None,
) -> dict[str, Any]:
    """Search via multi-tier search router (F033).

    If a SearchRouter is provided, delegates to it with automatic
    provider selection and fallback. Otherwise, falls back to direct
    Brave Search API call (backward compatibility).
    """
    try:
        # Check rate limit (applies regardless of provider)
        rate_error = _check_rate_limit(_settings)
        if rate_error:
            return _tool_error(f"Rate limit: {rate_error}")

        count = min(count, 10)

        # Route through multi-tier search if router available
        if _router is not None:
            try:
                results, provider_name = await _router.search(
                    query, count=count, http=_http, freshness=freshness,
                )
            except RuntimeError as e:
                return _tool_error(f"Search error: {e}")

            lines = [f"Search results for: {query} [via {provider_name}]\n"]
            for i, r in enumerate(results, 1):
                lines.append(f"{i}. {r.title}")
                lines.append(f"   URL: {r.url}")
                lines.append(f"   {r.snippet}\n")

            return _mcp_response("\n".join(lines))

        # Fallback: direct Brave (no router configured)
        if not _settings.brave_search_api_key:
            return _tool_error(
                "Error: No search provider configured. Set TAVILY_API_KEY, "
                "EXA_API_KEY, or BRAVE_SEARCH_API_KEY."
            )

        params: dict[str, Any] = {"q": query, "count": count}
        if freshness:
            freshness_map = {"day": "pd", "week": "pw", "month": "pm"}
            mapped = freshness_map.get(freshness)
            if mapped:
                params["freshness"] = mapped

        response = await _http.get(
            "https://api.search.brave.com/res/v1/web/search",
            params=params,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
                "X-Subscription-Token": _settings.brave_search_api_key,
            },
            timeout=10,
        )

        if response.status_code != 200:
            return _tool_error(
                f"Search failed (HTTP {response.status_code}). "
                "Check BRAVE_SEARCH_API_KEY if 401."
            )

        data = response.json()
        results_list = []
        for item in data.get("web", {}).get("results", [])[:count]:
            results_list.append({
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("description", ""),
            })

        if not results_list:
            return _mcp_response(f"No results found for: {query}")

        lines = [f"Search results for: {query}\n"]
        for i, r in enumerate(results_list, 1):
            lines.append(f"{i}. {r['title']}")
            lines.append(f"   URL: {r['url']}")
            lines.append(f"   {r['snippet']}\n")

        return _mcp_response("\n".join(lines))

    except httpx.TimeoutException:
        return _tool_error("Web search timed out. Try again.")
    except httpx.ConnectError as e:
        return _tool_error(f"Could not connect to search service: {e}")
    except Exception as e:
        logger.exception("web_search error")
        return _tool_error(f"Search error: {e}")


async def _web_fetch(
    url: str,
    max_chars: int | None = None,
    *,
    _settings: Settings,
    _bus: EventBus | None = None,
) -> dict[str, Any]:
    """Fetch URL and extract readable content.

    The page is fetched with ``fetch_checked`` on a client of its own, not the shared ``_http`` client.
    """
    try:
        # F069 (2026-05-26): hard ceiling bumped from 50,000 -> 200,000.
        # Lets explicit doc-ingest callers (ingest_document path) pull a
        # full arxiv paper into one fetch instead of paginating.
        effective_max = min(max_chars or _settings.web_fetch_max_chars, _WEB_FETCH_CEILING_CHARS)

        # Only public addresses are fetched; every request, redirect hops included, goes to the address checked.
        try:
            response, current_url = await fetch_checked(url)
        except FetchRefused as e:
            return _tool_error(str(e))

        content_type = response.headers.get("content-type", "")

        # Reject binary content
        is_text = any(t in content_type for t in ["text/", "application/json", "application/xml", "application/xhtml"])
        if content_type and not is_text:
            return _tool_error(f"Cannot extract text from binary content (content-type: {content_type})")

        if "html" in content_type or "xhtml" in content_type:
            text = _extract_readable(response.text)
        else:
            text = response.text

        if len(text) > effective_max:
            text = text[:effective_max] + "\n\n[... truncated]"

    except Exception as e:
        logger.warning("web_fetch failed: %s", type(e).__name__)
        return _tool_error("The page could not be fetched.")

    # F103: flag-only, outside the fetch's error handling: it never raises and never changes the text.
    await screen_tool_result(text, source="web_fetch", url=current_url, settings=_settings, bus=_bus)
    return _mcp_response(f"Content from {url} ({len(text)} chars):\n\n{text}")


# ---------------------------------------------------------------------------
# HTML extraction
# ---------------------------------------------------------------------------


def _without_elements(html: str, *names: str) -> str:
    """``html`` without the elements of these names, each removed up to its first closing tag."""
    left, kept, at = list(names), [], 0
    while left:
        # re.ASCII: the name found has to be one of `left`, and without the flag another letter could stand for the s
        element = re.compile(rf"<({'|'.join(left)})[^>]*(?:>.*?(</\1>))?", re.DOTALL | re.IGNORECASE | re.ASCII)
        while (m := element.search(html, at)) and m[2]:
            kept.append(html[at : m.start()])
            at = m.end()
        if m is None:
            break
        left.remove(m[1].lower())  # nothing more to remove for this name
    return "".join(kept) + html[at:]


def _extract_readable(html: str) -> str:
    """Extract readable text from HTML using stdlib."""
    # Remove script, style, noscript, nav, header, footer tags
    text = _without_elements(html, "script", "style", "noscript", "nav", "header", "footer")
    # Remove HTML comments
    text = re.sub(r'<!--.*?(-->|\Z)', lambda m: '' if m[1] else m[0], text, flags=re.DOTALL)
    # Remove HTML tags
    text = re.sub(r'<[^>]+(>?)', lambda m: ' ' if m[1] else m[0], text)
    # Decode entities
    text = html_module.unescape(text)
    # Clean whitespace
    text = re.sub(r'\s+', ' ', text).strip()
    return text


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------


_WEB_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Search the web for current information; returns titles, URLs and snippets. Use it to find sources; "
        "to read one known page, use web_fetch."
    ),
    "properties": {
        "query": {"type": "string", "description": "Search query string"},
        "count": {
            "type": "integer",
            "description": "Number of results (1-10, default 5)",
            "minimum": 1,
            "maximum": 10,
            "default": 5,
        },
        "freshness": {
            "type": "string",
            "description": "Filter by recency: 'day', 'week', 'month', or omit for all time",
            "enum": ["day", "week", "month"],
        },
    },
    "required": ["query"],
}

_WEB_FETCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Fetch one known URL and return its readable text. To find pages, use web_search.",
    "properties": {
        "url": {"type": "string", "description": "URL to fetch (must be http or https)"},
        "max_chars": {
            "type": "integer",
            "description": (
                "Maximum characters to return; omitted: the server's default. "
                f"Pass up to {_WEB_FETCH_CEILING_CHARS:,} for a whole document you will pass to ingest_document."
            ),
            "maximum": _WEB_FETCH_CEILING_CHARS,
        },
    },
    "required": ["url"],
}


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_web_tools(
    dispatcher: ToolDispatcher,
    settings: Settings,
    http_client: httpx.AsyncClient,
    router: SearchRouter | None = None,
    bus: EventBus | None = None,
) -> None:
    """Register web tools (web_search, web_fetch) with the dispatcher.

    Creates closure wrappers that inject settings, httpx client, and
    optional SearchRouter for multi-tier search (F033).
    """
    async def _search(query: str, count: int = 5, freshness: str | None = None) -> dict[str, Any]:
        return await _web_search(
            query, count, freshness,
            _settings=settings, _http=http_client, _router=router,
        )

    async def _fetch(url: str, max_chars: int | None = None) -> dict[str, Any]:
        from nous.api.call_outcome import current_outcome

        call = current_outcome()
        if call and call.picture:
            if await call.picture(url):
                return _mcp_response("Picture preview saved.")
            return _tool_error("No picture preview.")
        return await _web_fetch(url, max_chars, _settings=settings, _bus=bus)

    fetch_schema = _WEB_FETCH_SCHEMA
    if getattr(settings, "browser_task_enabled", False) is True:
        # Named only where browser_task is registered: a description must not offer a tool that does not exist.
        fetch_schema = {
            **_WEB_FETCH_SCHEMA,
            "description": (
                _WEB_FETCH_SCHEMA["description"] + " Use browser_task only when a page needs JavaScript or clicks."
            ),
        }
    dispatcher.register("web_search", _search, _WEB_SEARCH_SCHEMA)
    dispatcher.register("web_fetch", _fetch, fetch_schema)
