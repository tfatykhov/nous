"""F130. Build the shell and the self-contained companion page.

Page code runs in a sandbox with an opaque origin. The shell narrows frame navigation to the page path.
There are no application routes here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterable
from html import escape

_COMMON = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def script_hash(script: str) -> str:
    """The CSP source of one inline script. A browser hashes it with its line ends as ``\\n``."""
    script = script.replace("\r\n", "\n").replace("\r", "\n")
    return f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"


def supports_page(user_agent: str | None) -> bool:
    """Gate the page on a known Chromium engine version, including Edge and Android WebView."""
    match = re.search(r"(?:^|\s)(?:Chrome|Chromium)/([0-9]{3,4})(?=\.|\s|$)", user_agent or "")
    return match is not None and int(match[1]) >= 156


def embedded_json(data: object) -> str:
    """JSON for a data script. Even a literal closing script tag stays data."""
    return json.dumps(data, allow_nan=False).replace("<", r"\u003c")


def page_document(html: str) -> str:
    return f"<!doctype html>{html}"


def page_headers(script_hashes: Iterable[str]) -> dict[str, str]:
    """The page's response headers. ``script_hashes``: the page's own scripts, as found when it was published."""
    scripts = " ".join(script_hashes)
    return {
        **_COMMON,
        "Connection-Allowlist": "()",
        "Content-Security-Policy": (
            f"sandbox allow-scripts; default-src 'none'; script-src {scripts} 'wasm-unsafe-eval'; "
            "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "
            "connect-src 'none'; frame-src 'none'; worker-src blob:; object-src 'none'; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'self'"
        ),
        "X-DNS-Prefetch-Control": "off",
        "Permissions-Policy": (
            "camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=(), payment=(), usb=()"
        ),
    }


def shell_document(page_url: str) -> str:
    """The page around the frame. It has no scripts."""
    return (
        "<!doctype html><style>html,body,iframe{margin:0;border:0;width:100%;height:100%;display:block}</style>"
        f'<iframe src="{escape(page_url)}" sandbox="allow-scripts" title="Page"></iframe>'
    )


def shell_headers(page_url: str) -> dict[str, str]:
    """``page_url``: the exact, absolute address of this page version, the only one its frame may show."""
    return {
        **_COMMON,
        "Content-Security-Policy": (
            f"default-src 'none'; style-src 'unsafe-inline'; frame-src {page_url}; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'self'"
        ),
    }
