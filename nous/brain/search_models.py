"""Probe compatible embedding endpoints and serve one immutable model at a time."""

from __future__ import annotations

import asyncio
import math
import time

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict
from sqlalchemy import text

from nous.brain.embeddings import _FAIL_FAST_WINDOW_S, EmbeddingProvider, EmbeddingUnavailableError
from nous.brain.vector_slot import Slot, Vector
from nous.llm import openai_compat as compat
from nous.llm import provider_log
from nous.llm.directory import Conflict, Seed
from nous.llm.jobs import Entry, Model, Server


class SearchSeed(Seed):
    model_config = SettingsConfigDict(env_prefix="NOUS_EMBEDDING_SERVER_")
    name: str = "search"
    limit: int = 512
    query_prefix: str = ""
    document_prefix: str = ""


class Choice(Entry):
    server: str
    model: str
    limit: int = Field(ge=8, le=16000)
    query_prefix: str = Field("", max_length=256)
    document_prefix: str = Field("", max_length=256)

    @model_validator(mode="after")
    def valid(self):
        if len(Model(server=self.server, name=self.model).id) > 100:
            raise ValueError("Model name too long.")
        if max(len(s.encode()) for s in (self.query_prefix, self.document_prefix)) + 4 > self.byte_limit:
            raise ValueError("Leave room for the text after the prefix.")
        return self

    @property
    def byte_limit(self):
        return self.limit * 3

    def prepare(self, text, query=False):
        prefix = self.query_prefix if query else self.document_prefix
        return (prefix + text).encode()[: self.byte_limit].decode(errors="ignore")


class SearchModel(Choice):
    address: str
    width: int = Field(ge=1, le=1536)
    shorten: bool

    @property
    def id(self):
        return self.server + "/" + self.model


def unpack(body, count, width=None):
    items = body.get("data")
    if not isinstance(items, list) or len(items) != count:
        raise Conflict("The server did not return one vector per text.")
    vectors = {}
    for item in items:
        if not isinstance(item, dict):
            raise Conflict("Invalid embedding response.")
        i, vec = item.get("index"), item.get("embedding")
        if type(i) is not int or not 0 <= i < count or i in vectors:
            raise Conflict("The vector order is unclear.")
        if not isinstance(vec, list) or not vec or (width is not None and len(vec) != width):
            raise Conflict("The server returned inconsistent vector sizes.")
        if not all(type(x) in (int, float) and -1e18 < x < 1e18 and math.isfinite(x) for x in vec) or not any(
            abs(x) >= 1e-18 for x in vec
        ):
            raise Conflict("The server returned an unusable vector.")
        width = len(vec)
        vectors[i] = vec
    return [vectors[i] for i in range(count)]


async def probe(choice, directory):
    label = f"Embedding test {provider_log.name(choice.server)}/{provider_log.name(choice.model)}"
    with provider_log.warn_on_failure(label):
        return await _probe(choice, directory)


async def _probe(choice, directory):
    server, key = server_key(directory, choice.server)
    inputs = [choice.prepare("A blue circle"), choice.prepare("Where is the red triangle?", query=True)]
    data = {"model": choice.model, "input": inputs}
    async with asyncio.timeout(30):
        body = await compat.request(server.address, key, "/embeddings", data)
        width = len(unpack(body, 2)[0])
        shorten = width > 1536
        if shorten:
            latest, key = server_key(directory, choice.server)
            if latest.address != server.address:
                raise Conflict("The search address changed.")
            body = await compat.request(server.address, key, "/embeddings", dict(data, dimensions=1536))
            width = len(unpack(body, 2)[0])
            if width != 1536:
                raise Conflict("This model cannot shorten its vectors to 1536 numbers.")
    return SearchModel(**choice.model_dump(), address=server.address, width=width, shorten=shorten)


class Compatible(EmbeddingProvider):
    """Reuse the bounded batcher, float cache, fast-fail gate and request accounting."""

    _batch_items = 64

    def __init__(self, spec, directory, query=False):
        self.spec, self.directory, self.query = spec, directory, query
        super().__init__("", spec.id, spec.width, directory.settings.embedding_cache_size)

    def _open_client(self, api_key):
        # guarded_client pins the resolved address for each request.
        return None

    async def close(self):
        pass

    def _prepare(self, text):
        return self.spec.prepare(text, self.query)

    def _cache_key(self, text):
        # A fresh LRU per immutable model and kind, also on restart or switch.
        return super()._cache_key(f"{self.spec.address}:{self.query}:{text}")

    async def _vectors(self, inputs):
        spec = self.spec
        data = {"model": spec.model, "input": inputs}
        if spec.shorten:
            data["dimensions"] = 1536
        await check_script_revision(self.directory)
        server, key = credentials(self.directory, spec)
        try:
            with provider_log.warn_on_failure("Embedding " + provider_log.name(spec.id)):
                body = await compat.request(server.address, key, "/embeddings", data)
                tokens = (body.get("usage") or {}).get("total_tokens")
                return unpack(body, len(inputs), spec.width), tokens if type(tokens) is int else None
        except compat.InputTooLong:
            # Isolate the offending text. Keep its prefix and at least one character.
            if len(inputs) > 1:
                mid = len(inputs) // 2
                a, first = await self._vectors(inputs[:mid])
                b, second = await self._vectors(inputs[mid:])
                return a + b, None if first is None or second is None else first + second
            prefix = spec.query_prefix if self.query else spec.document_prefix
            content = inputs[0][len(prefix) :]
            if len(content) < 2:
                raise
            return await self._vectors([prefix + content[: len(content) // 2]])

    async def _send(self, payload, *, batch):
        inputs = payload["input"]
        if isinstance(inputs, str):
            inputs = [inputs]
        try:
            async with asyncio.timeout(30 if batch else 10):
                vectors, tokens = await self._vectors(inputs)
        except Exception:
            if not batch:
                self._unavailable_until = time.monotonic() + _FAIL_FAST_WINDOW_S
            raise EmbeddingUnavailableError("Search server unavailable or vector size changed.") from None
        self._unavailable_until = None
        data = [{"index": i, "embedding": v + [0.0] * (1536 - len(v))} for i, v in enumerate(vectors)]
        return {"data": data, "usage": {"total_tokens": tokens}}


async def check_script_revision(directory):
    # Maintenance processes do not see the dashboard's in-memory updates.
    # Stop sending if their snapshot of the policy or credentials is stale.
    if directory.search and directory.search.script:
        async with directory.db.session() as session:
            revision = await session.scalar(
                text("SELECT revision FROM nous_system.model_providers WHERE agent_id=:a"), {"a": directory.agent}
            )
        if directory.invalid or (revision or 0) != directory.revision:
            raise EmbeddingUnavailableError("Model settings changed. Restart this maintenance run.")


def server_key(directory, name):
    if name == "@environment":
        seed = directory.search_seed
        server = Server(name="search", address=seed.url)
    else:
        server = directory.profile.server(name)
        if not server or not server.enabled:
            raise Conflict("Choose a saved, enabled server.")
    if directory.stays_home("embedding") and not compat.home(server.address):
        raise Conflict("Choose a home server for embeddings.")
    return server, seed.key.get_secret_value() if name == "@environment" else directory.key(server)


def credentials(directory, spec):
    server, key = server_key(directory, spec.server)
    if server.address != spec.address:
        raise Conflict("The search address changed.")
    return server, key


class LiveEmbeddings:
    """A stable handle for managers and jobs constructed at startup."""

    separate_queries = True

    def __init__(self, directory):
        self.directory = directory
        self.agent = directory.agent
        self.settings = directory.settings
        self.current = Slot(self.agent, 0, None)
        self.documents = self.questions = self.legacy = self._recorder = None
        self.unavailable = False
        self.since = None
        if self.settings.openai_api_key:
            self.legacy = EmbeddingProvider(
                self.settings.openai_api_key,
                self.settings.embedding_model,
                self.settings.embedding_dimensions,
                self.settings.embedding_cache_size,
            )
            # The original OpenAI client can retry within a single call.
            self.legacy._client.event_hooks["request"].append(self._check_legacy)
            self.documents = self.questions = self.legacy

    async def _check_legacy(self, request):
        await check_script_revision(self.directory)
        if self.directory.stays_home("embedding"):
            raise EmbeddingUnavailableError("Embeddings must stay on the home network.")

    def backfill_error(self):
        """A repeatable fact import requires working duplicate detection."""
        if not self.documents:
            return "Choose an embedding model or set OPENAI_API_KEY before backfilling."
        if self.current.watching:
            return "Confirm the search thresholds before backfilling."
        if self.documents is self.legacy:
            if self.directory.stays_home("embedding"):
                return "Choose a home embedding server before backfilling."
        else:
            try:
                credentials(self.directory, self.documents.spec)
            except Exception:
                return "Check the embedding server and its key before backfilling."
        return None

    def publish(self, row):
        active = row.active
        if active and "legacy" in active and self.legacy:
            # A changed legacy environment variable cannot silently mix vector spaces.
            self.legacy.model = active["legacy"]
            self.legacy.dimensions = active["dimensions"]
        if row.generation != self.current.generation and active:
            if "legacy" in active:
                self.documents = self.questions = self.legacy
            else:
                spec = SearchModel.model_validate(active)
                self.documents = Compatible(spec, self.directory)
                self.questions = Compatible(spec, self.directory, query=True)
            self.set_recorder(self._recorder)
            self.unavailable = False
        self.current = Slot(self.agent, row.generation, row.thresholds)

    def __bool__(self):
        return self.documents is not None

    @property
    def model(self):
        return self.documents.model if self.documents else None

    @property
    def cache_stats(self):
        return self.documents.cache_stats if self.documents else {}

    def set_recorder(self, recorder):
        self._recorder = recorder
        for provider in (self.documents, self.questions):
            if provider is not None:
                provider.set_recorder(recorder)

    async def _call(self, value, batch, query, fail_fast):
        current = self.current
        provider = self.questions if query else self.documents
        if provider is None:
            raise EmbeddingUnavailableError("No search model configured.")
        try:
            result = await (provider.embed_batch if batch else provider.embed)(value, fail_fast=fail_fast)
        except Exception:
            if current is self.current:
                self.unavailable = True
            raise
        # Writers carry the original stamp to the locked store. Only there
        # can they retry without racing the next switch.
        if current.generation != self.current.generation:
            if query:
                raise EmbeddingUnavailableError("Search model changed.")
        else:
            self.unavailable = False
        if batch:
            return [Vector(v, self.agent, current.generation) for v in result]
        return Vector(result, self.agent, current.generation)

    async def embed(self, text, *, fail_fast=False, query=False):
        return await self._call(text, False, query, fail_fast)

    async def embed_batch(self, texts, *, fail_fast=False, query=False):
        return await self._call(texts, True, query, fail_fast)

    async def close(self):
        if self.legacy is not None:
            await self.legacy.close()
