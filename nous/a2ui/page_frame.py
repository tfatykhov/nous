"""F130 phase 0. Build the shell and page for local isolation tests.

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
from pathlib import Path

RUNTIME = Path(__file__).with_name("page_runtime.js").read_text(encoding="utf-8")

_COMMON = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def script_hash(script: str) -> str:
    """The CSP source of one inline script. A browser hashes it with its line ends as ``\\n``."""
    script = script.replace("\r\n", "\n").replace("\r", "\n")
    return f"'sha256-{base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()}'"


# A statement before the directive prologue would silently switch classic scripts to sloppy mode.
_STRICT = re.compile(r"""(?:[\s\ufeff]|//[^\r\n\u2028\u2029]*|/\*.*?\*/)*+(['"])use strict\1""", re.DOTALL)


def guard_script(script: str) -> str:
    """Prefix a classic or module script before hashing and serving it. Never apply to a data block."""
    strict = '"use strict";\n' if _STRICT.match(script) else ""
    return strict + 'if (globalThis.__nousPageReady !== true) throw new Error("Page isolation unavailable");\n' + script


# Scan the original source, including comments, scripts and data. Browser preprocessing can
# create elements where another HTML parser sees text. Never exempt a parsed subtree.
BLOCKED_TAGS = "link|iframe|frame|frameset|fencedframe|portal|object|embed|applet|meta|base"
_FLAGS = re.ASCII | re.IGNORECASE
_TAG = re.compile(rf"<(/?)({BLOCKED_TAGS}|script)(?![a-z0-9_-])", _FLAGS)
_META = re.compile(
    r"""<meta\s+(?:charset=(?:"utf-8"|'utf-8'|utf-8)|"""
    r"""name=(?:"viewport"|'viewport')\s+content=(?:"[^"<>&]*"|'[^'<>&]*'))\s*/?>""",
    _FLAGS,
)
_ATTRIBUTE = re.compile(
    r"""[ \t\r\n\f]+([a-z_:][a-z0-9_:.-]*)(?:[ \t\r\n\f]*=[ \t\r\n\f]*"""
    r"""(?:"([^"<>]*)"|'([^'<>]*)'|([^ \t\r\n\f"'<>=]+)))?""",
    _FLAGS,
)
_SCRIPT_END = re.compile(r"[ \t\r\n\f]*>")


def _allowed_script(html: str, pos: int) -> bool:
    """Accept simple start tags only. Do not guess what a browser makes of ambiguous attributes."""
    typed = False
    while attribute := _ATTRIBUTE.match(html, pos):
        name, double, single, bare = attribute.groups()
        if name.lower() == "type":
            if typed or (double or single or bare or "").lower() not in {
                "",
                "text/javascript",
                "application/javascript",
                "module",
                "application/json",
            }:
                return False
            typed = True
        pos = attribute.end()
    return bool(_SCRIPT_END.match(html, pos))


def embedded_json(data: object) -> str:
    """JSON for a data script. Even a literal closing script tag stays data."""
    return json.dumps(data, allow_nan=False).replace("<", r"\u003c")


def page_document(html: str) -> str:
    """The page as it is served. The runtime stands before everything the page has written."""
    for match in _TAG.finditer(html):
        closing, name = match.groups()
        tag = name.lower()
        if tag == "meta" and _META.match(html, match.start()):
            continue
        if tag == "script" and (closing or _allowed_script(html, match.end())):
            continue
        line = 1 + html[: match.start()].replace("\r\n", "\n").replace("\r", "\n").count("\n")
        hint = {
            "script": "Use a classic script, a module or application/json.",
            "meta": "Only UTF-8 charset and viewport settings are allowed.",
        }.get(tag, "Remove the element.")
        raise ValueError(
            f"Disallowed {tag} tag on line {line}. {hint} "
            r"Write \x3clink in script text, \u003c in JSON or a < base for a comparison."
        )
    return f"<!doctype html><script>{RUNTIME}</script>{html}"


def page_headers(script_hashes: Iterable[str]) -> dict[str, str]:
    """The page's response headers. ``script_hashes``: the page's own scripts, as found when it was published."""
    scripts = " ".join([script_hash(RUNTIME), *script_hashes])
    return {
        **_COMMON,
        "Content-Security-Policy": (
            f"sandbox allow-scripts; default-src 'none'; script-src {scripts} 'wasm-unsafe-eval'; "
            "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; "
            "connect-src 'none'; frame-src 'none'; worker-src blob:; object-src 'none'; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'self'; "
            "require-trusted-types-for 'script'; trusted-types default"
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
