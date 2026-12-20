"""F112 PR 2c: the MCP client's stored credentials, encrypted (``nous_system.mcp_server_secrets``).

AES-256-GCM (``cryptography``) with the key in ``NOUS_MCP_CLIENT_KEY_FILE``: a file holding 32 random bytes, base64
on one line, kept on the host outside the repository and away from the database's backups. The encryption protects
the database, its dumps and its backups, not the running process: code running in this process (the agent's own
included) can read the key file.

A row's plaintext is canonical JSON: ``{"v":1,"headers":{name: value}}`` for a ``headers`` row, or the token record of
``OAuthRecord`` for an ``oauth`` row (PR 2d). Its associated data is recomputed at every
open and never stored: it names the agent, the server's name, the URL the row was sealed for and the row's kind, so a
row whose server was renamed or moved, or whose kind changed, cannot be opened. That is a backstop: the registry
deletes a server's secret when its URL changes (``McpRegistry._upsert_server``).

No rotation: a row sealed with another key is reported as "stored with another key", and the owner enters it again.
Nothing here logs a value, a key or a plaintext, and no exception carries one.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import datetime
from typing import Any

# Compatibility exports for existing credential and judge settings callers.
from nous.security.credential_cipher import (  # noqa: F401
    KEY_BYTES,
    AadFields,
    KeyFile,
    SecretBox,
    SecretUnavailable,
    aad_fields,
    key_id_of,
)

# Why a stored secret cannot be used (the plan's skip reason is "credentials unavailable: <this>").
NO_KEY = "no key file"
OTHER_KEY = "stored with another key"
UNREADABLE = "cannot be decrypted"

@dataclass(frozen=True)
class SealedSecret:
    """A credential sealed for one server, ready to be stored as a new row."""

    kind: str
    key_id: str
    nonce: bytes = field(repr=False)
    ciphertext: bytes = field(repr=False)
    header_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class StoredSecret:
    """One ``nous_system.mcp_server_secrets`` row, still sealed. ``id`` is the credential's version: the owner's set or
    replace makes a new row (a new id), a token refresh (PR 2d) updates the row in place (the same id)."""

    id: uuid.UUID
    kind: str
    key_id: str
    nonce: bytes = field(repr=False)
    ciphertext: bytes = field(repr=False)
    header_names: tuple[str, ...]
    updated_at: datetime | None


def headers_plaintext(headers: Mapping[str, str]) -> bytes:
    """The canonical plaintext of a header map."""
    return json.dumps({"v": 1, "headers": dict(headers)}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _headers_of(plaintext: bytes) -> dict[str, str]:
    try:
        record = json.loads(plaintext)
    except ValueError:
        raise SecretUnavailable() from None
    headers = record.get("headers") if isinstance(record, dict) and record.get("v") == 1 else None
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise SecretUnavailable()
    return headers


def seal_headers(box: SecretBox, fields: AadFields, headers: Mapping[str, str]) -> SealedSecret:
    """``headers`` sealed for the row ``fields`` describe (its kind must be ``headers``)."""
    key_id, nonce, ciphertext = box.seal(fields, headers_plaintext(headers))
    return SealedSecret(fields[3], key_id, nonce, ciphertext, tuple(headers))


def open_headers(
    box: SecretBox | None, fields: AadFields, secret: StoredSecret
) -> tuple[dict[str, str] | None, str | None]:
    """``(headers, None)``, or ``(None, reason)``: ``NO_KEY``, ``OTHER_KEY`` or ``UNREADABLE`` (a row whose name, URL
    or kind is not the one it was sealed for, a damaged row, or a row that does not hold headers)."""
    opened, problem = open_credential(box, fields, secret)
    return (opened, None) if isinstance(opened, dict) else (None, problem or UNREADABLE)


@dataclass(frozen=True)
class OAuthRecord:
    """The plaintext of an ``oauth`` row (PR 2d): the provider's issuer and token endpoint, the client Nous uses there
    and how it authenticates at the token endpoint (``none``, ``client_secret_post`` or ``client_secret_basic``), the
    resource and scope the tokens are for, and the tokens. ``expires_at``: unix seconds, None when the provider gave no
    lifetime; ``lifetime``: the seconds the provider gave it (the refresh margin is at most half of it).
    ``client_document``: the client id is the address of Nous's client ID metadata document (not a registered client,
    nor one the owner typed). The secret fields stay out of ``repr``."""

    issuer: str
    token_endpoint: str
    client_id: str
    client_secret: str | None = field(repr=False)
    token_auth_method: str
    resource: str
    scope: str | None
    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    expires_at: int | None
    lifetime: int | None = None
    client_document: bool = False
    loopback_port: int | None = None  # the port registered for manual paste-back, absent for HTTPS

    def values(self) -> list[str]:
        """The record's secret values: what a result or a listing must not repeat."""
        return [value for value in (self.access_token, self.refresh_token, self.client_secret) if value]


_OAUTH_TEXT = ("issuer", "token_endpoint", "client_id", "token_auth_method", "resource", "access_token")
_OAUTH_OPTIONAL_TEXT = ("client_secret", "scope", "refresh_token")


def oauth_plaintext(record: OAuthRecord) -> bytes:
    """Omit unused options so existing HTTPS records remain readable on older builds."""
    plain = {"v": 1, **asdict(record)}
    if not record.client_document:
        del plain["client_document"]
    if record.loopback_port is None:
        del plain["loopback_port"]
    return json.dumps(plain, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _oauth_of(plaintext: bytes) -> OAuthRecord:
    try:
        record: Any = json.loads(plaintext)
    except ValueError:
        raise SecretUnavailable() from None
    names = {f.name for f in dataclass_fields(OAuthRecord)}
    if isinstance(record, dict):
        record.setdefault("lifetime", None)  # a record sealed before the field existed
        record.setdefault("client_document", False)  # written only when true
        record.setdefault("loopback_port", None)  # older clients used the dashboard callback
    if not isinstance(record, dict) or record.pop("v", None) != 1 or set(record) != names:
        raise SecretUnavailable()
    port = record["loopback_port"]
    if port is not None and (type(port) is not int or not 49152 <= port <= 65535 or record["client_document"]):
        raise SecretUnavailable()
    if (
        not isinstance(record["client_document"], bool)
        or not all(isinstance(record[key], str) for key in _OAUTH_TEXT)
        or not all(record[key] is None or isinstance(record[key], str) for key in _OAUTH_OPTIONAL_TEXT)
        or not all(
            record[key] is None or (isinstance(record[key], int) and not isinstance(record[key], bool))
            for key in ("expires_at", "lifetime")
        )
    ):
        raise SecretUnavailable()
    return OAuthRecord(**record)


def seal_oauth(box: SecretBox, fields: AadFields, record: OAuthRecord) -> SealedSecret:
    """``record`` sealed for the row ``fields`` describe (its kind must be ``oauth``); no header names."""
    key_id, nonce, ciphertext = box.seal(fields, oauth_plaintext(record))
    return SealedSecret(fields[3], key_id, nonce, ciphertext, ())


def open_credential(
    box: SecretBox | None, fields: AadFields, secret: StoredSecret
) -> tuple[dict[str, str] | OAuthRecord | None, str | None]:
    """``(headers or token record, None)`` by the row's kind, or ``(None, reason)`` as ``open_headers`` gives it."""
    if box is None:
        return None, NO_KEY
    if secret.key_id != box.key_id:
        return None, OTHER_KEY
    try:
        plaintext = box.open(fields, secret.key_id, secret.nonce, secret.ciphertext)
        return (_oauth_of(plaintext) if secret.kind == "oauth" else _headers_of(plaintext)), None
    except SecretUnavailable:
        return None, UNREADABLE
