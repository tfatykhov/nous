"""Owner-managed HTTP operations and write-only credentials for sandbox members."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from nous.security.credential_cipher import KeyFile, SecretUnavailable
from nous.security.secrets import scan_secrets
from nous.storage.models import SandboxService, SandboxServiceClaim, SandboxServiceKey, Subtask

SLOT = "{{input}}"
_SENSITIVE = {
    "authorization",
    "apikey",
    "password",
    "passwd",
    "secret",
    "clientsecret",
    "accesstoken",
    "refreshtoken",
    "cookie",
    "token",
    "credentials",
    "headers",
    "privatekey",
}
_INDIRECT = {
    "url",
    "uri",
    "href",
    "endpoint",
    "callback",
    "webhook",
    "proxy",
    "redirect",
    "host",
    "hostname",
    "path",
    "script",
    "code",
    "command",
    "method",
    "filename",
    "destination",
}
_HEADER = re.compile(r"(?:Authorization|(?:X-)?[A-Za-z0-9-]{1,48}(?:Key|Token|Secret)|Api-Key)", re.I)


class ServiceConflict(Exception):
    """The operation changed since the owner reviewed it."""


class ServiceCredentialUnavailable(Exception):
    """The descriptor or the host-side key cannot be used."""


class ServiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,19}$")
    url: str = Field(max_length=2048)
    auth_header: str = Field(max_length=64)
    request_template: dict[str, Any]
    response_path: str = Field(default="", max_length=255)
    extension: str = Field(pattern=r"^[a-z0-9]{1,10}$")
    mime_type: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$")
    max_bytes: int = Field(ge=1, le=10 * 1024 * 1024)
    timeout_seconds: int = Field(ge=1, le=120)
    enabled: bool = False

    @field_validator("url")
    @classmethod
    def _fixed_url(cls, value: str) -> str:
        try:
            u = urlsplit(value)
            port = u.port
        except ValueError:
            raise ValueError("use a valid public HTTPS address") from None
        if (
            not value.startswith("https://")
            or not u.hostname
            or u.username is not None
            or u.password is not None
            or any(ch in value for ch in "\\?#{}")
            or not value.isascii()
            or re.search(r"[\x00-\x20\x7f]", value)
            or scan_secrets(value)
            or port == 0
        ):
            raise ValueError("use a fixed public HTTPS URL without credentials, query or fragment")
        try:
            address = ipaddress.ip_address(u.hostname)
        except ValueError:
            labels = u.hostname.split(".")
            if (
                len(labels) < 2
                or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels)
                or labels[-1].lower() in {"internal", "local", "localhost"}
            ):
                raise ValueError("use a public service hostname") from None
        else:
            if not address.is_global or address.is_multicast:
                raise ValueError("use a public service address")
        return value

    @field_validator("auth_header")
    @classmethod
    def _auth_header(cls, value: str) -> str:
        if not _HEADER.fullmatch(value) or value.lower().startswith(("proxy-", "x-nous-", "x-forwarded-")):
            raise ValueError("use Authorization or a header naming an API key, token or secret")
        return value

    @field_validator("response_path")
    @classmethod
    def _response_path(cls, value: str) -> str:
        if value and (
            len(value.split(".")) > 16
            or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*|0|[1-9][0-9]{0,5}", part) for part in value.split("."))
        ):
            raise ValueError("use dot-separated JSON fields or numeric indices")
        return value

    @field_validator("request_template")
    @classmethod
    def _template(cls, value: dict[str, Any]) -> dict[str, Any]:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) > 16384 or "\0" in encoded or scan_secrets(encoded):
            raise ValueError("use a JSON template of up to 16 KiB without secrets")
        slots = 0

        def visit(node: Any, depth: int, indirect: bool) -> None:
            nonlocal slots
            if depth > 16:
                raise ValueError("template nesting exceeds 16 levels")
            if isinstance(node, dict):
                for key, item in node.items():
                    compact = re.sub(r"[^a-z0-9]", "", key.lower())
                    if not key or SLOT in key or "\0" in key or compact in _SENSITIVE:
                        raise ValueError("template keys cannot name credentials or contain placeholders")
                    visit(item, depth + 1, indirect or any(compact.endswith(word) for word in _INDIRECT))
            elif isinstance(node, list):
                for item in node:
                    visit(item, depth + 1, indirect)
            elif isinstance(node, str):
                if "\0" in node:
                    raise ValueError("template cannot contain NUL")
                if SLOT in node:
                    if node != SLOT or indirect:
                        raise ValueError("place {{input}} in a whole text value outside transport or code fields")
                    slots += 1

        visit(value, 0, False)
        if slots != 1:
            raise ValueError("use exactly one {{input}} in a text value")
        return value


def _contains_key(config: ServiceConfig, value: str) -> bool:
    visible = config.model_dump_json()
    # Also protect the token portion of a standard Authorization header.
    tokens = [value]
    scheme, _, token = value.partition(" ")
    if scheme.lower() in {"bearer", "basic"} and token:
        tokens.append(token)
    return any(json.dumps(t, ensure_ascii=False)[1:-1] in visible for t in tokens)


class ServiceDescriptor(ServiceConfig):
    id: uuid.UUID
    revision: str
    has_key: bool


class ServiceCredentialStore:
    def __init__(self, database: Any, settings: Any):
        self._db = database
        self.agent_id = settings.agent_id
        self._keys = KeyFile(settings.mcp_client_key_file)

    def _query(self, name: str):
        return select(SandboxService).where(SandboxService.agent_id == self.agent_id, SandboxService.name == name)

    @staticmethod
    def _descriptor(row: SandboxService, has_key: bool) -> ServiceDescriptor:
        data = [str(row.id), str(row.version), row.name, row.definition, has_key]
        revision = hashlib.sha256(json.dumps(data, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
        return ServiceDescriptor(**row.definition, name=row.name, id=row.id, revision=revision, has_key=has_key)

    def _aad(self, row: SandboxService) -> tuple[str, str, str, str]:
        return (self.agent_id, str(row.id), row.definition["url"], "sandbox-service:" + row.definition["auth_header"])

    async def list_all(self) -> list[ServiceDescriptor]:
        async with self._db.session() as s:
            rows = (
                await s.execute(
                    select(SandboxService, SandboxServiceKey.service_id)
                    .outerjoin(SandboxServiceKey)
                    .where(SandboxService.agent_id == self.agent_id)
                    .order_by(SandboxService.name)
                )
            ).all()
            return [self._descriptor(row, key is not None) for row, key in rows]

    async def list_active(self) -> list[ServiceDescriptor]:
        box = self._keys.box()
        if box is None:
            return []
        async with self._db.session() as s:
            rows = await s.scalars(
                select(SandboxService).join(SandboxServiceKey)
                .where(SandboxService.agent_id == self.agent_id, SandboxServiceKey.key_id == box.key_id)
                .order_by(SandboxService.name)
            )
            return [self._descriptor(row, True) for row in rows if row.definition.get("enabled")]

    def can_store_keys(self) -> bool:
        return self._keys.box() is not None

    async def get_current(self, name: str) -> ServiceDescriptor | None:
        async with self._db.session() as s:
            row = await s.scalar(self._query(name).join(SandboxServiceKey))
            return self._descriptor(row, True) if row and row.definition.get("enabled") else None

    async def open_key(self, descriptor: ServiceDescriptor) -> str:
        box = self._keys.box()
        if box is not None:
            async with self._db.session() as s:
                result = (
                    await s.execute(self._query(descriptor.name).add_columns(SandboxServiceKey).join(SandboxServiceKey))
                ).first()
                if result is not None:
                    row, key = result
                    if descriptor.enabled and self._descriptor(row, True) == descriptor:
                        try:
                            return box.open(self._aad(row), key.key_id, key.nonce, key.ciphertext).decode("ascii")
                        except (SecretUnavailable, UnicodeError):
                            pass
        raise ServiceCredentialUnavailable("the service credential is unavailable")

    async def claim_call(self, run_id: uuid.UUID, descriptor: ServiceDescriptor) -> bool:
        async with self._db.session() as s:
            row = await s.scalar(
                self._query(descriptor.name).join(SandboxServiceKey).with_for_update(of=SandboxService)
            )
            if row is None or not descriptor.enabled or self._descriptor(row, True) != descriptor:
                return False
            run = await s.scalar(
                select(Subtask.id)
                .where(Subtask.id == run_id, Subtask.agent_id == self.agent_id, Subtask.status == "running")
                .with_for_update()
            )
            if run is None:
                return False
            claim = insert(SandboxServiceClaim).values(agent_id=self.agent_id, run_id=run_id, name=descriptor.name)
            got = await s.scalar(claim.on_conflict_do_nothing().returning(SandboxServiceClaim.run_id))
            await s.commit()
            return got is not None

    async def _locked(self, s, name: str, expected: str | None):
        row = await s.scalar(self._query(name).with_for_update())
        key = await s.get(SandboxServiceKey, row.id) if row is not None else None
        actual = self._descriptor(row, key is not None).revision if row is not None else None
        if actual != expected:
            raise ServiceConflict("the service changed; reload and review the current definition")
        return row, key

    async def save(self, config: ServiceConfig, expected: str | None) -> ServiceDescriptor:
        async with self._db.session() as s:
            row, key = await self._locked(s, config.name, expected)
            definition = config.model_dump(exclude={"name"})
            if row is None:
                row = SandboxService(agent_id=self.agent_id, id=uuid.uuid4(), name=config.name)
                s.add(row)
            elif key and row.definition != definition:
                # A saved key must never be copied into a subsequently edited, readable definition.
                box = self._keys.box()
                if box is None:
                    raise ServiceCredentialUnavailable("remove the unavailable key before editing the service")
                try:
                    value = box.open(self._aad(row), key.key_id, key.nonce, key.ciphertext).decode("ascii")
                except (SecretUnavailable, UnicodeError):
                    raise ServiceCredentialUnavailable("remove the unreadable key before editing the service") from None
                if _contains_key(config, value):
                    raise ValueError("the key cannot appear in the service definition")
                if (row.definition["url"], row.definition["auth_header"]) != (config.url, config.auth_header):
                    await s.delete(key)
                    key = None
            if row.definition != definition:
                row.definition, row.version = definition, uuid.uuid4()
            desc = self._descriptor(row, key is not None)
            try:
                await s.commit()
            except IntegrityError:
                raise ServiceConflict("the service changed; reload and review the current definition") from None
            return desc

    async def set_key(self, name: str, value: str | None, expected: str) -> ServiceDescriptor:
        if value is not None and (
            not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e][\x20-\x7e]{6,4094}[\x21-\x7e]", value)
        ):
            raise ValueError("enter a header value of 8 to 4096 printable ASCII characters")
        async with self._db.session() as s:
            row, key = await self._locked(s, name, expected)
            if row is None:
                raise ServiceConflict("the service does not exist")
            if value is None:
                if key:
                    await s.delete(key)
            else:
                box = self._keys.box()
                if box is None:
                    raise ServiceCredentialUnavailable("configure the host credential encryption key first")
                if _contains_key(self._descriptor(row, key is not None), value):
                    raise ValueError("the key cannot appear in the service definition")
                if key is None:
                    key = SandboxServiceKey(service_id=row.id)
                    s.add(key)
                key.key_id, key.nonce, key.ciphertext = box.seal(self._aad(row), value.encode("ascii"))
            row.version = uuid.uuid4()
            desc = self._descriptor(row, value is not None)
            await s.commit()
            return desc

    async def remove(self, name: str, expected: str) -> None:
        async with self._db.session() as s:
            row, _ = await self._locked(s, name, expected)
            if row is None:
                raise ServiceConflict("the service does not exist")
            await s.delete(row)  # The credential is removed by its cascading foreign key.
            await s.commit()
