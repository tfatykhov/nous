"""Bounded IMAP reads shared by the main process and its heartbeat. No message sequence numbers."""

from __future__ import annotations

import imaplib
import re
import ssl
from contextlib import contextmanager, suppress
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser

MAX_BYTES = 25 * 1024 * 1024
FOLDERS = {"inbox": None, "spam": rb"\junk", "all": rb"\all"}
NUMBER = re.compile(r"[1-9][0-9]{0,9}")
HEADERS = "DATE FROM SUBJECT MESSAGE-ID AUTHENTICATION-RESULTS"


class MailError(Exception):
    """Only fixed messages from here may reach the caller."""


class _BoundedIMAP(imaplib.IMAP4_SSL):
    # imaplib reads a literal of the size the server announces, even for a partial FETCH.
    remaining = MAX_BYTES + 256 * 1024

    def read(self, size):
        if size < 0 or size > self.remaining:
            raise MailError("Mail download exceeds the 25 MB limit.")
        self.remaining -= size
        return super().read(size)


@contextmanager
def mailbox(settings, folder="inbox", *, readonly=True):
    if not settings.email_user or not settings.email_password:
        raise MailError("No mailbox login is configured.")
    if folder not in FOLDERS:
        raise MailError("Choose inbox, spam or all.")
    mail = _BoundedIMAP(settings.heartbeat_email_imap_host, timeout=10, ssl_context=ssl.create_default_context())
    try:
        try:
            mail.login(settings.email_user, settings.email_password)
        except imaplib.IMAP4.error:
            raise MailError("Mailbox login failed. Check the mailbox settings.") from None
        name = "INBOX"
        if flag := FOLDERS[folder]:
            status, lines = mail.list()
            name = None
            for line in lines if status == "OK" else ():
                if not isinstance(line, bytes):
                    continue
                match = re.fullmatch(rb'\(([^)]*)\) (?:NIL|"[^"]*") ("(?:[^"\\\r\n]|\\.)*"|[^ "\r\n]+)', line)
                if match and flag in match[1].lower().split():
                    name = match[2]
                    break
            if name is None:
                raise MailError("This server did not identify that special folder.")
        if mail.select(name, readonly=readonly)[0] != "OK":
            raise MailError("Cannot open that folder.")
        validity = mail.response("UIDVALIDITY")[1][0].decode("ascii")
        if not NUMBER.fullmatch(validity):
            raise MailError("Mailbox identity unavailable.")
        yield mail, validity
    finally:
        with suppress(Exception):
            mail.logout()


def uid(mail, command, *args):
    status, data = mail.uid(command, *args)
    if status != "OK":
        raise MailError("Mailbox request failed.")
    return data


def newest(mail, criteria, limit):
    result = uid(mail, "SEARCH", *criteria)
    ids = (result[0] or b"").decode("ascii").split()
    if any(not NUMBER.fullmatch(mid) for mid in ids):
        raise MailError("Invalid mailbox response.")
    return sorted(ids, key=int, reverse=True)[:limit]


def headers(mail, mid, *, structure=False):
    parts = "FLAGS BODYSTRUCTURE " if structure else ""
    rows = uid(mail, "FETCH", mid, f"(RFC822.SIZE {parts}BODY.PEEK[HEADER.FIELDS ({HEADERS})]<0.65536>)")
    head, raw = next(row for row in rows if isinstance(row, tuple))
    if len(raw) >= 65536:
        raise MailError("Message headers are too long to verify.")
    meta = b" ".join([head, *(r for r in rows if isinstance(r, bytes))])
    size = int(re.search(rb"\bRFC822\.SIZE (\d+)", meta, re.I)[1])
    return BytesParser(policy=policy.default).parsebytes(raw, headersonly=True), size, meta


def message(mail, mid, size):
    if size > MAX_BYTES:
        raise MailError("This message exceeds the 25 MB limit.")
    rows = uid(mail, "FETCH", mid, f"(BODY.PEEK[]<0.{size}>)")
    raw = next(row[1] for row in rows if isinstance(row, tuple))
    if len(raw) != size:
        raise MailError("Could not read the whole message.")
    return BytesParser(policy=policy.default).parsebytes(raw)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.bits = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self.hidden += 1
        if tag == "a" and not self.hidden:
            href = dict(attrs).get("href") or ""
            if href.lower().startswith(("https://", "http://")):
                self.bits.append(f" {href} ")
        if tag in ("p", "br", "div", "tr", "li"):
            self.bits.append("\n")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "tr", "li"):
            self.bits.append("\n")
        if tag in ("style", "script", "head") and self.hidden:
            self.hidden -= 1

    def handle_data(self, text):
        if not self.hidden:
            self.bits.append(text)


def text_of(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content(errors="replace")
    except (LookupError, UnicodeError, TypeError):
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = "".join(parser.bits)
    return text.strip()


def attachment_names(meta: bytes) -> list[str]:
    """The NAME and FILENAME parameters of IMAP BODYSTRUCTURE, without downloading attachments."""
    names = []
    for match in re.finditer(rb'"(?:FILE)?NAME" +"((?:[^"\\]|\\.)*)"', meta, re.I):
        value = match[1].decode("utf-8", "replace")
        header = EmailMessage()
        header["Content-Disposition"] = f'attachment; filename="{value}"'
        name = header.get_filename()
        if name and name not in names:
            names.append(name)
    return names
