"""Owner-managed HTTP operations and write-only credentials for sandbox members."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from nous.box.protocol import relay_http_method
from nous.integrations.command_keys import CommandKeys
from nous.security.credential_cipher import KeyFile, SecretUnavailable
from nous.security.secrets import scan_secrets
from nous.storage.models import (
    ProviderJob,
    SandboxRelayClaim,
    SandboxService,
    SandboxServiceClaim,
    SandboxServiceKey,
    Subtask,
)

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


def method_granted(methods: list[str], method: object) -> bool:
    return relay_http_method(method) and ("*" in methods or method in methods)


class JobConfig(BaseModel):
    """Owner-defined mapping of one asynchronous provider operation."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    launch_path: str | None = Field(default=None, max_length=1024)
    id_path: str
    poll_path: str = Field(max_length=1024)
    done_path: str
    done_value: bool | str = True
    error_path: str = "error"
    result_path: str

    @field_validator("id_path", "done_path", "error_path", "result_path")
    @classmethod
    def _selector(cls, value: str) -> str:
        if len(value) > 255 or not re.fullmatch(
            r"(?:[A-Za-z_][\w-]*|[0-9]{1,6})(?:\.(?:[A-Za-z_][\w-]*|[0-9]{1,6})){0,15}", value, re.ASCII
        ):
            raise ValueError("use a dot-separated JSON field or index")
        return value

    @model_validator(mode="after")
    def _template(self):
        if self.poll_path.count("{id}") != 1 or not re.fullmatch(
            r"(?:/[A-Za-z0-9._:~-]+)*/\{id\}(?:/[A-Za-z0-9._:~-]+)*", self.poll_path
        ):
            raise ValueError("use a fixed poll path containing one {id} path component")
        if any(part in {".", ".."} for part in self.poll_path.split("/")) or self.poll_path.startswith("/_nous/"):
            raise ValueError("invalid poll path")
        if isinstance(self.done_value, str) and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.done_value):
            raise ValueError("use a boolean or a short completion status")
        return self


class ServiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,19}$")
    url: str = Field(max_length=2048)
    auth_header: str = Field(max_length=64)
    mode: Literal["file", "relay", "file_and_relay"] = "file"
    relay_key_env: str = Field(default="", max_length=64)
    relay_base_env: str = Field(default="", max_length=64)
    relay_allow_get: bool = False
    relay_methods: list[str] = Field(default_factory=list, max_length=32)
    job: JobConfig | None = None
    relay_paths: list[str] = Field(default_factory=list, max_length=32)
    request_template: dict[str, Any] | None = None
    response_path: str = Field(default="", max_length=255)
    extension: str | None = Field(default=None, pattern=r"^[a-z0-9]{1,10}$")
    mime_type: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$")
    max_bytes: int = Field(ge=1, le=10 * 1024 * 1024)
    timeout_seconds: int = Field(ge=1, le=120)
    enabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _relay_limits(cls, data):
        if isinstance(data, dict) and data.get("mode") == "relay":
            return {"max_bytes": 1048576, "timeout_seconds": 60, **data}
        return data

    @model_validator(mode="after")
    def _check_mode(self):
        if self.relay_methods != ["*"] and (
            len(set(self.relay_methods)) != len(self.relay_methods)
            or not all(map(relay_http_method, self.relay_methods))
        ):
            raise ValueError("select distinct uppercase HTTP methods or *")
        if self.relay_methods and (self.relay_allow_get or self.relay_paths):
            raise ValueError("choose HTTP method grants or the legacy GET and exact POST grants")
        if self.job:
            launch = self.job.launch_path
            if self.relay_methods:
                if not method_granted(self.relay_methods, "GET"):
                    raise ValueError("a managed job requires GET for polling")
                if launch is not None:
                    raise ValueError("method-based relays supply the launch path with each job")
            elif not self.relay_allow_get or launch not in self.relay_paths or "?" in launch:
                raise ValueError("a managed job requires relay GET and an exact approved JSON POST path")
        if self.job and self.mode == "file_and_relay" and urlsplit(self.url).path == self.job.launch_path:
            raise ValueError("the file service must use a different target from the managed job")
        file_fields = (self.request_template, self.extension, self.mime_type)
        if self.mode == "relay":
            if any(item is not None for item in file_fields) or self.response_path:
                raise ValueError("relay-only credentials do not have file settings")
            if urlsplit(self.url).path not in ("", "/"):
                raise ValueError("use an HTTPS origin for a relay-only credential")
        elif any(item is None for item in file_fields):
            raise ValueError("complete the request and output settings for a file service")
        if self.mode == "file":
            if (
                self.relay_methods
                or self.relay_allow_get
                or self.relay_paths
                or self.relay_base_env
                or self.relay_key_env
            ):
                raise ValueError("choose a relay mode to enable relay settings")
            return self
        if self.auth_header.lower() not in {"authorization", "x-api-key", "x-goog-api-key"}:
            raise ValueError("unsupported relay credential header")
        for name, suffix in ((self.relay_key_env, "API_KEY|TOKEN|SECRET"), (self.relay_base_env, "BASE_URL|API_BASE")):
            if not re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:" + suffix + ")", name) or name.split("_", 1)[0] in {
                "LD",
                "DYLD",
                "PATH",
                "GIT",
                "SSH",
                "PYTHON",
                "NODE",
                "NPM",
                "BASH",
                "ENV",
                "HTTP",
                "HTTPS",
                "ALL",
                "NO",
                "AWS",
                "KUBERNETES",
                "DOCKER",
                "NOUS",
                "CI",
                "SSL",
            }:
                raise ValueError("use a provider-specific key and base URL environment variable")
        if not self.relay_methods and not self.relay_paths and not self.relay_allow_get:
            raise ValueError("provide a relay POST target or enable GET requests")
        if len(set(self.relay_paths)) != len(self.relay_paths):
            raise ValueError("provide distinct exact relay POST targets")
        for target in self.relay_paths:
            if (
                len(target) > 1024
                or target.startswith("/_nous/")
                or not re.fullmatch(r"(?:/[A-Za-z0-9_.:~-]+)+(?:\?alt=sse)?", target)
                or any(part in {".", ".."} for part in target.partition("?")[0].split("/"))
                or scan_secrets(target)
            ):
                raise ValueError("use exact absolute POST paths, optionally ending in ?alt=sse")
        return self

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
    def _template(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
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
        self.commands = CommandKeys(database, self.agent_id, self._keys)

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
        return await self._list_enabled({"file", "file_and_relay"})

    async def list_relay_credentials(self) -> list[ServiceDescriptor]:
        return await self._list_enabled({"relay", "file_and_relay"})

    async def _list_enabled(self, modes: set[str]) -> list[ServiceDescriptor]:
        box = self._keys.box()
        if box is None:
            return []
        async with self._db.session() as s:
            rows = await s.scalars(
                select(SandboxService)
                .join(SandboxServiceKey)
                .where(SandboxService.agent_id == self.agent_id, SandboxServiceKey.key_id == box.key_id)
                .order_by(SandboxService.name)
            )
            return [
                self._descriptor(row, True)
                for row in rows
                if row.definition.get("enabled") and row.definition.get("mode", "file") in modes
            ]

    def can_store_keys(self) -> bool:
        return self._keys.box() is not None

    async def get_current(self, name: str) -> ServiceDescriptor | None:
        return await self._current(name, {"file", "file_and_relay"})

    async def get_relay_current(self, name: str) -> ServiceDescriptor | None:
        return await self._current(name, {"relay", "file_and_relay"})

    async def _current(self, name: str, modes: set[str]) -> ServiceDescriptor | None:
        async with self._db.session() as s:
            row = await s.scalar(self._query(name).join(SandboxServiceKey))
            if row and row.definition.get("enabled") and row.definition.get("mode", "file") in modes:
                return self._descriptor(row, True)
            return None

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
        return await self._claim(run_id, descriptor, relay=False)

    async def owns_provider_id(self, service: str, identifier: str) -> bool:
        async with self._db.session() as session:
            return bool(
                await session.scalar(
                    select(ProviderJob.id)
                    .where(
                        ProviderJob.agent_id == self.agent_id,
                        ProviderJob.service == service,
                        ProviderJob.provider_id == identifier,
                    )
                    .limit(1)
                )
            )

    async def claim_relay_call(self, run_id: uuid.UUID, descriptor: ServiceDescriptor) -> bool:
        return await self._claim(run_id, descriptor, relay=True)

    async def _claim(self, run_id: uuid.UUID, descriptor: ServiceDescriptor, *, relay: bool) -> bool:
        modes = {"relay", "file_and_relay"} if relay else {"file", "file_and_relay"}
        if descriptor.mode not in modes:
            return False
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
            identity = dict(agent_id=self.agent_id, run_id=run_id, name=descriptor.name)
            if relay:
                claim = (
                    insert(SandboxRelayClaim)
                    .values(**identity, calls=1)
                    .on_conflict_do_update(
                        index_elements=["agent_id", "run_id", "name"],
                        set_={"calls": SandboxRelayClaim.calls + 1},
                        where=SandboxRelayClaim.calls < 32,
                    )
                    .returning(SandboxRelayClaim.run_id)
                )
            else:
                claim = (
                    insert(SandboxServiceClaim)
                    .values(**identity)
                    .on_conflict_do_nothing()
                    .returning(SandboxServiceClaim.run_id)
                )
            got = await s.scalar(claim)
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
            if not config.relay_methods:
                definition.pop("relay_methods")
            if config.job is None:
                definition.pop("job")
            if not config.relay_allow_get:
                definition.pop("relay_allow_get")  # Keep pre-GET definitions and their revision stable.
            if config.mode == "file":
                # Preserve the original representation and revision on a no-op save of a legacy service.
                for field in ("mode", "relay_paths", "relay_key_env", "relay_base_env"):
                    definition.pop(field)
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
