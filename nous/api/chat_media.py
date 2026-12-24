"""Web media for the owner to open. Check the address without DNS or a download."""

from urllib.parse import urlsplit

import idna

from nous.api import safe_fetch

SCHEMA = {
    "name": "show_web_media",
    "description": (
        "Show what the owner should see or watch. Use only an HTTPS address from a search or page in this "
        "conversation, never a guess. Use send_file for workspace files. Up to six per reply."
    ),
    "input_schema": {
        "type": "object",
        "required": ["kind", "url", "title"],
        "properties": {
            "kind": {"type": "string", "enum": ["picture", "video"]},
            "url": {"type": "string", "maxLength": 2048},
            "title": {"type": "string", "maxLength": 200},
        },
    },
}


def _site(url: str) -> str:
    if not isinstance(url, str) or len(url) > 2048 or not url.isprintable() or " " in url or "\\" in url:
        raise ValueError
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.scheme != "https" or not host or parsed.username is not None or parsed.port == 0 or "%" in host:
        raise ValueError
    if ":" not in host:
        # Apply browser domain mappings before checking unusual numeric and localhost spellings.
        host = idna.encode(host, uts46=True).decode("ascii").rstrip(".")
        if "." not in host or ("." + host).endswith((".localhost", ".local", ".lan", ".home.arpa", ".internal")):
            raise ValueError
    ip = safe_fetch._parse_ip_host(host)
    if ip is not None:
        if not safe_fetch.is_public_address(ip):
            raise ValueError
        return str(ip)
    return host


def normalize(data: dict) -> dict:
    kind, url, title = data.get("kind"), data.get("url"), data.get("title")
    if kind not in ("picture", "video"):
        raise ValueError("Choose picture or video.")
    if not isinstance(title, str) or not title.strip() or len(title) > 200 or not title.isprintable():
        raise ValueError("Give a one-line title of up to 200 characters.")
    try:
        site = _site(url)
    except ValueError:
        raise ValueError("Use a public HTTPS address of up to 2048 characters without credentials.") from None
    return {"type": "web_media", "kind": kind, "url": url, "title": title.strip(), "site": site}


def lines(part: dict) -> str:
    return part["title"] + "\n" + part["url"]
