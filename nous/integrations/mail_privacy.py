"""Receiving-side checks and privacy rules. An authenticated sender still has no authority."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from urllib.parse import unquote, urlsplit

from nous.security.secrets import SECRET_PATTERNS

logger = logging.getLogger(__name__)


def account_key(settings):
    account = settings.heartbeat_email_imap_host + "\n" + settings.email_user
    return hashlib.sha256(account.encode()).hexdigest()


def mail_source(account, folder, mid, number=1):
    return f"mail-source:{account}:{folder}:{mid}#{number}"


def shorten(text: str, limit: int) -> str:
    """Keep complete sentences when possible, otherwise end at a word boundary."""
    text = text.strip()
    if len(text) <= limit:
        return text
    ends = [m.end() for m in re.finditer(r'[.!?…。！？]["”’\x27)\]]*(?=\s|$)', text[: limit + 1]) if m.end() <= limit]
    if ends:
        return text[: ends[-1]]
    for i in range(limit - 1, -1, -1):
        if text[i].isspace():
            return text[:i].rstrip() + "…"
    return "…"


def chat_summary(sources, answer):
    if len(sources) == 1:
        key, (sender, date, message_id) = next(iter(sources.items()))
        return f"An email from {sender} of {date} says {answer}", ["email", key, "message-id:" + message_id]
    return "The emails discussed in chat say " + answer, ["email", *("message-id:" + v[2] for v in sources.values())]


def addresses(settings):
    from nous.api.email_tools import effective_allowlist

    # A send may use its last good list. An automatic read needs proof the file was readable this time.
    cache = {}
    try:
        allowed = effective_allowlist(settings, cache)
        if not settings.email_allowlist_file or "mtime" in cache:
            return allowed
    except (OSError, ValueError):
        pass
    logger.warning("Cannot read the mail allowlist. No senders are known.")
    return set()


def _clauses(raw):
    # Split on real separators only. An unfinished quote or comment invalidates the whole field.
    quoted = escaped = False
    depth = 0
    plain = []
    for char in re.sub(r"\r?\n[ \t]+", " ", raw):
        if escaped:
            escaped = False
        elif char == "\\" and (depth or quoted):
            escaped = True
        elif depth:
            depth += (char == "(") - (char == ")")
        elif char == '"':
            quoted = not quoted
            if quoted:
                plain.append('""')
        elif not quoted:
            if char == "(":
                depth = 1
                plain.append(" ")
            elif char in ")\r\n\0\\":
                return []
            else:
                plain.append(char)
    if depth or quoted or escaped:
        return []
    return [part.strip().lower() for part in "".join(plain).split(";")]


def known_sender(head, host, allowed):
    if host.lower() != "imap.gmail.com" or not allowed:
        return None
    try:
        fields = head.get_all("From", [])
        if len(fields) != 1 or fields[0].defects or len(fields[0].addresses) != 1:
            return None
        address = fields[0].addresses[0]
        sender = address.addr_spec.lower()
        if sender not in allowed or not address.domain or any(g.display_name for g in fields[0].groups):
            return None
        raw = next(value for name, value in head.raw_items() if name.lower() == "authentication-results")
        clauses = _clauses(raw)
        if not clauses or clauses[0] != "mx.google.com":
            return None
        results = [c for c in clauses[1:] if re.match(r"dmarc\b", c)]
        if len(results) != 1:
            return None
        match = re.fullmatch(r"dmarc\s*=\s*pass\s+header\.from\s*=\s*([a-z0-9.-]+)", results[0])
        return sender if match and match[1] == address.domain.lower() else None
    except (StopIteration, ValueError, IndexError, AttributeError):
        return None


def mail_date(head):
    date = getattr(head.get("Date"), "datetime", None)
    return date.isoformat(sep=" ", timespec="seconds") if date else "unknown date"


def message_id(head):
    fields = head.get_all("Message-ID", [])
    if len(fields) != 1 or fields[0].defects:
        return ""
    value = str(fields[0])
    return value if len(value) <= 512 and re.fullmatch(r"<[^<>\s@]+@[^<>\s@]+>", value) else ""


_LINK = re.compile(r"""(?i)\b(?:https?://|www\.)[^\s<>"']+""")
_SENSITIVE_URL = re.compile(r"(?i)(?:log[-_]?in|sign[-_]?in|reset|verify|token|magic|auth(?!or)|password|otp)")
_SIGN_IN = re.compile(
    r"(?i)\b(?:reset(?:ting)? (?:your |the )?password|password reset|"
    r"(?:verify|confirm)(?:ing)? (?:your |the )?(?:e-?mail|address|account)|"
    r"(?:email|address|account) (?:verification|confirmation)|"
    r"(?:one[ -]?time|log[ -]?in|sign[ -]?in|magic|authentication|security|verification) (?:link|code|password)|"
    r"passcode|otp|2fa|mfa)\b"
)
_PASSWORD = re.compile(r"(?i)(\bpassword\s*(?:is\b|[:=])\s*+)(?!\[password hidden\])(?:[^\r\n.!?]|[.!?](?!\s|$))+")
_ACCOUNT = re.compile(
    r"(?i)\b(?P<kind>account|routing|iban)\b(?:\s+(?:number|no\.?|id))?(?:\s+is)?[\s:#=-]*"
    r"(?P<number>(?:[a-z]{2}\d{2}(?-i:(?:[ -]?[A-Z0-9]{4}){2,7}(?:[ -]?[A-Z0-9]{1,3})?)|(?:\d[ -]?){4,33}\d))\b"
)
_CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?![ -]?\d)")
_CODE = r"(?:\d{3}[ -]\d{3}|(?=[a-z0-9-]{0,11}\d)[a-z0-9-]{4,12})"
_LABEL = r"(?:code|otp|pin|passcode|2fa|mfa|verification|one[ -]?time)"
_AFTER = re.compile(rf"(?i)\b{_LABEL}\b(?:\s+is)?[\s:#=]*\b(?P<value>{_CODE})\b")
_BEFORE = re.compile(
    rf"(?i)\b(?P<value>{_CODE})\b[ \t]+(?:is\s+)?(?:your\s+)?"
    rf"(?:(?:sign[ -]?in|login|security|authentication)\s+)?{_LABEL}\b"
)
_BUSINESS = re.compile(r"(?i)\b(?:booking|confirmation|reservation|hotel|postal|zip|tracking|order|promo)\s+$")
_HIDDEN_CODE = "[sign-in code hidden]"


def _mask_card(match):
    number = re.sub("[ -]", "", match[0])
    digits = list(map(int, number))
    # Luhn doubles every other digit starting to the left of the check digit.
    total = sum(digits[::-2]) + sum(n * 2 if n < 5 else n * 2 - 9 for n in digits[-2::-2])
    return match[0] if total % 10 else f"[card number hidden, ends {number[-4:]}]"


def _mask_account(match):
    kind = match["kind"].lower()
    label = "IBAN" if kind == "iban" else kind + " number"
    end = re.sub("[ -]", "", match["number"])[-4:]
    return match[0][: match.start("number") - match.start()] + f"[{label} hidden, ends {end}]"


def screened(text: str, *, subject: str = "") -> str:
    """Screen values before the model and again before recording a summary."""
    text = text.replace("\x00", "")
    login = any(
        _SIGN_IN.search(value)
        or any(
            not _BUSINESS.search(value[max(0, match.start() - 32) : match.start()])
            for pattern in (_AFTER, _BEFORE)
            for match in pattern.finditer(value)
        )
        for value in (subject, text)
    )

    def link(match):
        address = match[0].rstrip(".,;:!?)")
        if login or _SENSITIVE_URL.search(unquote(address)):
            return "[sign-in link hidden]" + match[0][len(address) :]
        return match[0]

    def code(match):
        if not login and _BUSINESS.search(match.string[max(0, match.start() - 32) : match.start()]):
            return match[0]
        start = match.start("value") - match.start()
        return match[0][:start] + _HIDDEN_CODE + match[0][start + len(match["value"]) :]

    text = _LINK.sub(link, text)
    text = _PASSWORD.sub(r"\1[password hidden]", text)
    text = _ACCOUNT.sub(_mask_account, text)
    text = _CARD.sub(_mask_card, text)
    text = _AFTER.sub(code, text)
    text = _BEFORE.sub(code, text)
    if login:
        text = re.sub(r"(?m)^[ \t]*(?:\d{4,8}|\d{3}[ -]\d{3})[ \t]*\r?$", _HIDDEN_CODE, text)
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[credential hidden]", text)
    return text


def lookup_url(value: object) -> str | None:
    """Compare whole addresses without resolving them. Fetch and display still apply their own checks."""
    if not isinstance(value, str):
        return None
    address = value.strip()
    if not address.isprintable() or " " in address or "\\" in address:
        return None
    try:
        parts = urlsplit(address)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username is not None:
            return None
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        if parts.port is not None and parts.port != (443 if parts.scheme == "https" else 80):
            host += f":{parts.port}"
        return parts._replace(netloc=host, path=parts.path or "/").geturl()
    except ValueError:
        return None


_JSON_ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


def decode_mail_text(text: str) -> str:
    """Service results may contain JSON inside a plain text wrapper. Decode one layer before screening."""
    return _JSON_ESCAPE.sub(lambda match: json.loads(f'"{match[0]}"'), text)


def _addresses(text: str):
    """Keep invalid matches too, so checking tool arguments can refuse an incomplete URL."""
    for match in _LINK.finditer(text):
        address = match[0].rstrip(".,;:!")
        if address.endswith(")") and address.count(")") > address.count("("):
            address = address[:-1]
        yield lookup_url(address)


def lookup_links(text: str) -> set[str]:
    return {address for address in _addresses(text) if address is not None}


def known_service_links(args: dict, known: set[str]) -> bool:
    """Check nested JSON values. A URL field must contain one complete known address or be empty."""
    pending = [args]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower().endswith(("url", "uri")):
                    if item is None or (isinstance(item, str) and not item.strip()):
                        continue
                    if lookup_url(item) not in known:
                        return False
                else:
                    pending.append(item)
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and any(address not in known for address in _addresses(value)):
            return False
    return True
