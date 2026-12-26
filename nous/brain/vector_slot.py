"""One generation for every vector read or write in an agent's transaction."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from nous.brain.embeddings import EmbeddingUnavailableError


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

    @property
    def column(self):
        return "embedding_b" if self.generation % 2 else "embedding"

    @property
    def watching(self):
        return self.generation > 0 and self.thresholds is None

    def cutoff(self, name, default):
        return (self.thresholds or {}).get(name, default)

    def orm(self, model):
        return getattr(model, self.column)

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

    def assign(self, row, vector):
        self.check(vector)
        setattr(row, self.column, vector)

    def sql(self, query):
        """Only a constant identifier goes into SQL. Values stay bound."""
        return query.replace("@vector", self.column)


async def slot(session, agent, *vectors, write=False, building=False) -> Slot:
    live, thresholds = 0, None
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
        lookup = text("""SELECT generation, thresholds, pending IS NOT NULL AS building
            FROM nous_system.embedding_state WHERE agent_id=:agent FOR SHARE""")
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
    result = Slot(agent, live + int(building), thresholds)
    for vector in vectors:
        result.check(vector)
    if (write or building) and result.generation:
        await session.execute(
            text("SELECT set_config('nous.embedding_write', :stamp, true)"),
            {"stamp": f"{agent}/{live}/{result.column}"},
        )
    return result


def current(provider):
    """Only a live provider changes generation. Fixed embedders keep their old cutoffs."""
    value = getattr(provider, "current", None)
    return value if isinstance(value, Slot) else Slot("", 0, None)
