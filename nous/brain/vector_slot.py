"""One generation for every vector read or write in an agent's transaction."""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import case, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from nous.brain.embeddings import EmbeddingUnavailableError

_MATCH = """coalesce((SELECT generation FROM nous_system.embedding_state
    WHERE agent_id=:_vector_agent), 0)=:_generation"""


class Vector(list):
    """Keep generation information until the database boundary."""

    def __init__(self, values, agent, generation):
        super().__init__(values)
        self.agent = agent
        self.generation = generation


@dataclass(frozen=True)
class Slot:
    agent: str
    generation: int
    thresholds: dict | None
    guarded: bool = field(default=False, compare=False)

    @property
    def column(self):
        return "embedding_b" if self.generation % 2 else "embedding"

    @property
    def watching(self):
        return self.generation > 0 and self.thresholds is None

    def cutoff(self, name, default):
        return (self.thresholds or {}).get(name, default)

    def orm(self, model):
        column = getattr(model, self.column)
        if self.guarded:
            return case((text(_MATCH).bindparams(_vector_agent=self.agent, _generation=self.generation), column))
        return column

    def value(self, row):
        values = getattr(row, self.column)
        return None if values is None else Vector(values, self.agent, self.generation)

    def check(self, vector):
        if vector is None:
            return
        # Old callers without a stamp can only supply original OpenAI vectors.
        if getattr(vector, "generation", 0) != self.generation or getattr(vector, "agent", self.agent) != self.agent:
            raise EmbeddingUnavailableError("Search model changed. Retry with a fresh embedding.")

    def values(self, vector):
        self.check(vector)
        return {self.column: vector}

    def stamped(self, vector):
        """For disposable hints with the generation on each row instead of two live columns."""
        self.check(vector)
        return {"embedding": vector, "generation": self.generation}

    async def refresh(self, vector, provider, document):
        """After acquiring the writer lock, retry a stale document once."""
        try:
            self.check(vector)
            return vector
        except EmbeddingUnavailableError:
            pass
        try:
            replacement = await provider.embed(document)
            self.check(replacement)
            return replacement
        except Exception:
            # Text is the record. Sleep repairs a missing vector later.
            return None

    async def chunks(self, vectors, provider, documents):
        try:
            for vector in vectors:
                self.check(vector)
            return vectors
        except EmbeddingUnavailableError:
            pass
        try:
            replacement = await provider.embed_batch(documents)
            if len(replacement) == len(documents):
                for vector in replacement:
                    self.check(vector)
                return replacement
        except Exception:
            pass
        return [None] * len(documents)

    async def assign(self, row, vector, provider):
        try:
            self.check(vector)
        except EmbeddingUnavailableError:
            from nous.brain.rebuild import SOURCES, source

            table = row.__table__.fullname
            fields = tuple(getattr(row, name) for name in SOURCES[table].split(", "))
            vector = await self.refresh(vector, provider, source(table, fields, provider.settings))
        setattr(row, self.column, vector)

    def statement(self, query):
        """Read the chosen column and validate its generation in ONE statement snapshot.

        A late search after a switch gets no vector hits, leaving the keyword leg.
        The uncorrelated check runs once, outside the ordered index scan.
        """
        sql = self.sql(query)
        if not self.guarded:
            return text(sql)
        return text(f"""SELECT * FROM ({sql}) AS vector_hits
            WHERE {_MATCH}""").bindparams(_vector_agent=self.agent, _generation=self.generation)

    def sql(self, query):
        """Only a constant identifier goes into SQL. Values stay bound."""
        return query.replace("@vector", self.column)


async def slot(session, agent, *vectors, write=False, building=False) -> Slot:
    live, thresholds = 0, None
    guarded = False
    if issubclass(type(session), AsyncConnection):
        # Reports run in one repeatable-read snapshot and cannot acquire a row lock.
        row = (
            await session.execute(
                text("""SELECT generation, thresholds
            FROM nous_system.embedding_state WHERE agent_id=:agent"""),
                {"agent": agent},
            )
        ).first()
        if row:
            live, thresholds = row
    elif issubclass(type(session), AsyncSession) and session.get_bind().dialect.name == "postgresql":
        params = {"agent": agent}
        guarded = not (write or building)
        lock = "" if guarded else " FOR SHARE"
        lookup = text(
            """SELECT generation, thresholds, pending IS NOT NULL AS building
            FROM nous_system.embedding_state WHERE agent_id=:agent"""
            + lock
        )
        row = (await session.execute(lookup, params)).first()
        # A read must not wait on another transaction's first uncommitted
        # insert. No visible state means the original generation for this read.
        if row is None and write:
            await session.execute(
                text("""INSERT INTO nous_system.embedding_state(agent_id) VALUES(:agent)
                ON CONFLICT DO NOTHING"""),
                params,
            )
            row = (await session.execute(lookup, params)).one()
        if building and (row is None or not row.building):
            raise EmbeddingUnavailableError("No search change in progress.")
        if row is not None:
            live, thresholds = row.generation, row.thresholds
    result = Slot(agent, live + int(building), thresholds, guarded)
    for vector in vectors:
        result.check(vector)
    if (write or building) and result.generation:
        await session.execute(
            text("SELECT set_config('nous.embedding_write', :stamp, true)"),
            {"stamp": f"{agent}/{live}/{result.column}"},
        )
    return result


async def query_slot(session, agent, vector) -> Slot | None:
    """A stale query can still use keywords. Storage always uses strict slot checks."""
    if vector is None:
        return None
    try:
        return await slot(session, agent, vector)
    except EmbeddingUnavailableError:
        return None


def current(provider):
    """Only a live provider changes generation. Fixed embedders keep their old cutoffs."""
    value = getattr(provider, "current", None)
    return value if isinstance(value, Slot) else Slot("", 0, None)
