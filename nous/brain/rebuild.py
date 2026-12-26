"""Change an agent's search model without taking retrieval offline."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager, suppress

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from nous.brain.embeddings import EmbeddingUnavailableError
from nous.brain.search_models import (
    Choice,
    Compatible,
    LiveEmbeddings,
    SearchModel,
    SearchSeed,
    credentials,
    probe,
    server_key,
)
from nous.brain.vector_slot import slot
from nous.llm.directory import Conflict

# Constant identifiers only. Build from the same source columns as ordinary writes.
SOURCES = {
    "brain.decisions": "description, context, pattern",
    "heart.episodes": "title, summary, outcome, lessons_learned",
    "heart.episode_chunks": "content",
    "heart.facts": "content",
    "heart.procedures": "name, description, core_patterns, goals, core_tools, core_concepts, implementation_notes",
    "heart.censors": "trigger_pattern, reason, action_instruction",
}

# The owner confirms these for one generation only.
LIMITS = {
    "fact_native_cosine_threshold": "Fact duplicates",
    "fact_dedup_threshold": "Extracted duplicates",
    "fact_supersession_threshold": "Replace a fact",
    "contradiction_similarity_threshold": "Contradictions",
    "procedure_dedupe_threshold": "Procedure duplicates",
    "admission_threshold": "Admission score",
    "auto_link_threshold": "Decision links",
    "cross_type_threshold": "Links between types",
    "cross_type_same_threshold": "Links within a type",
    "graph_threshold_chunk_fact": "Passage and fact links",
    "graph_threshold_chunk_chunk_intra": "Passages in one episode",
    "graph_threshold_chunk_chunk_cross": "Passages across episodes",
    "graph_threshold_chunk_fact_cross": "Passages and facts across episodes",
    "happened_before_relatedness_threshold": "Related events",
    "comention_min_cosine": "Shared mentions",
    "cooccurrence_min_cosine": "Shared episodes",
    "graph_threshold_fact_fact": "Fact links",
    "graph_threshold_fact_decision": "Fact and decision links",
    "graph_threshold_fact_episode": "Fact and episode links",
    "graph_threshold_decision_decision": "Decision pairs",
    "graph_threshold_episode_episode": "Episode pairs",
    "graph_threshold_procedure_any": "Procedure links",
    "procedure_similarity_threshold": "Lesson clusters",
    "procedure_episode_similarity": "Episode clusters",
    "censor": "Censor match",
    "prototype": "Reminder match",
    "decision": "Decision duplicates",
}


def source(table, row, settings):
    if table == "brain.decisions":
        from nous.brain.brain import _decision_embed_text

        return _decision_embed_text(*row)
    if table == "heart.procedures":
        from nous.heart.procedures import _build_embed_text

        return _build_embed_text(*row, evidence=settings.procedure_embed_evidence)
    if table == "heart.censors":
        from nous.heart.censors import _censor_embed_text

        return _censor_embed_text(*row, settings.censor_embed_text_mode)
    if table == "heart.episodes":
        title, summary, outcome, lessons = row
        return f"{title or ''} {summary or ''} {outcome or ''} {' '.join(lessons or [])}".strip()
    return row[0] or ""


RETRY_DELAYS = (1, 3, 9)


@asynccontextmanager
async def control(session, lock):
    """Bound both the in-process settings lock and database lock waits."""
    try:
        await asyncio.wait_for(lock.acquire(), timeout=1)
        try:
            await session.execute(text("SET LOCAL lock_timeout = '1s'"))
            yield
        finally:
            lock.release()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "55P03":
            raise
        raise Conflict("Search is busy. Try again in a moment.") from None
    except TimeoutError:
        raise Conflict("Search is busy. Try again in a moment.") from None


async def state(s, agent, *, exclusive=False):
    lock = " FOR UPDATE" if exclusive else ""
    return (
        await s.execute(text("SELECT * FROM nous_system.embedding_state WHERE agent_id=:a" + lock), {"a": agent})
    ).one()


def built_condition(generation, returning):
    if not returning:
        return "embedding_built IS NOT DISTINCT FROM :g"
    column = "embedding_b" if generation % 2 else "embedding"
    return f"(embedding_built IS NOT DISTINCT FROM :g OR (embedding_built IS NOT NULL AND {column} IS NOT NULL))"


async def counts(s, agent, generation, returning=False):
    ready = built_condition(generation, returning)
    query = " UNION ALL ".join(
        f"SELECT count(*), count(*) FILTER (WHERE {ready}) FROM {table} WHERE agent_id=:a" for table in SOURCES
    )
    rows = (await s.execute(text(query), {"a": agent, "g": generation})).all()
    return sum(r[0] for r in rows), sum(r[1] for r in rows)


async def build_indexes(db):
    # CREATE INDEX CONCURRENTLY must run outside a transaction. A cancelled build
    # may leave an invalid index, which IF NOT EXISTS alone would silently keep.
    async with db.engine.connect() as conn:
        await conn.execution_options(isolation_level="AUTOCOMMIT")
        for table in SOURCES:
            schema, name = table.split(".")
            indexes = [(f"idx_{name}_embedding_b", "embedding_b IS NOT NULL")]
            if name == "facts":
                indexes.append(
                    (
                        "idx_facts_exemplar_embedding_b",
                        "source = 'exemplar_extractor' AND active AND embedding_b IS NOT NULL",
                    )
                )
            for index, predicate in indexes:
                valid = await conn.scalar(
                    text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"),
                    {"name": schema + "." + index},
                )
                if valid:
                    continue
                if valid is False:
                    await conn.execute(text(f"DROP INDEX CONCURRENTLY {schema}.{index}"))
                await conn.execute(
                    text(
                        f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} ON {table} "
                        f"USING hnsw (embedding_b vector_cosine_ops) WHERE {predicate}"
                    )
                )


class Rebuild:
    def __init__(self, directory):
        self.directory = directory
        self.db = directory.db
        self.agent = directory.agent
        self.settings = directory.settings
        self.live = LiveEmbeddings(directory)
        self.task = None
        self.script = False
        from nous.autonomy.registry import SETTINGS

        # General Settings owns its registered cutoffs wherever that editor is on.
        self.managed = (
            {s.key for s in SETTINGS if s.key in LIMITS} if self.settings.autonomy_settings_enabled else set()
        )
        self.defaults = self.settings.model_dump(include=set(LIMITS))
        self.defaults.update(censor=0.70, prototype=0.75, decision=0.85)

    def publish(self, row):
        self.live.publish(row)
        self.live.since = row.switched_at
        if row.generation:
            for key, value in (row.thresholds or self.defaults).items():
                if key in LIMITS and key not in self.managed and key in type(self.settings).model_fields:
                    setattr(self.settings, key, value)

    async def load(self, *, resume=True):
        self.directory.search_seed = seed = SearchSeed()
        self.script = not resume
        self.directory.search = self
        async with self.db.session() as s:
            if not resume:
                row = (
                    await s.execute(
                        text("SELECT * FROM nous_system.embedding_state WHERE agent_id=:a"), {"a": self.agent}
                    )
                ).first()
                if row:
                    self.publish(row)
                return self.live
            await s.execute(
                text("""INSERT INTO nous_system.embedding_state(agent_id)
                VALUES (:a) ON CONFLICT DO NOTHING"""),
                {"a": self.agent},
            )
            if self.live.legacy:
                # Record the original model once, even if the key is later removed.
                original = {"legacy": self.live.legacy.model, "dimensions": self.live.legacy.dimensions}
                await s.execute(
                    text("""UPDATE nous_system.embedding_state SET active=CAST(:model AS jsonb)
                    WHERE agent_id=:a AND generation=0 AND active IS NULL"""),
                    {"a": self.agent, "model": json.dumps(original)},
                )
            row = await state(s, self.agent)
            await s.commit()
        self.publish(row)
        if seed.url and seed.model and not row.generation and not row.pending:
            async with self.db.session() as s:
                total, _ = await counts(s, self.agent, 1)
            if not total:
                try:
                    choice = Choice(
                        server="@environment",
                        model=seed.model,
                        limit=seed.limit,
                        query_prefix=seed.query_prefix,
                        document_prefix=seed.document_prefix,
                    )
                    spec = await probe(choice, self.directory)
                    await self.start(spec, initial=True)
                except Exception:
                    # No implicit fallback to a paid endpoint on a failed local seed.
                    self.live.documents = self.live.questions = None
                    self.live.unavailable = True
        elif row.pending or row.generation % 2:
            self.resume()
        return self.live

    async def validate_servers(self, profile):
        async with self.db.session() as s:
            row = await state(s, self.agent)
        for spec in (row.active, row.pending):
            if spec and "server" in spec and spec["server"] != "@environment":
                server = profile.server(spec["server"])
                if not server or not server.enabled or server.address != spec["address"]:
                    raise Conflict("Keep both search servers enabled at their saved addresses until the switch.")

    async def summary(self):
        async with self.db.session() as s:
            row = await state(s, self.agent)
            previous = (row.previous or {}).get("model")
            total, built = await counts(s, self.agent, row.generation + 1, bool(previous))
        seed = self.directory.search_seed
        return dict(
            generation=row.generation,
            active=row.active if row.active and "server" in row.active else None,
            pending=row.pending,
            attempt=row.started_at.isoformat() if row.pending else None,
            back=previous,
            resend=total - built if previous else 0,
            previous=row.previous is not None,
            since=row.switched_at.isoformat() if row.switched_at else None,
            total=total,
            built=built if row.pending else 0,
            error=row.failure,
            textOnly=not self.live or self.live.unavailable,
            watching=self.live.current.watching,
            labels=LIMITS,
            managed=sorted(self.managed),
            limits=self.defaults | (row.thresholds or {}) | self.settings.model_dump(include=self.managed),
            environment=bool(seed.url and seed.model),
        )

    async def preview(self, choice):
        spec = await probe(choice, self.directory)
        total = over = 0
        async with self.db.session() as s:
            for table, columns in SOURCES.items():
                rows = await s.stream(text(f"SELECT {columns} FROM {table} WHERE agent_id=:a"), {"a": self.agent})
                async for row in rows:
                    total += 1
                    value = source(table, row, self.settings)
                    over += len((spec.document_prefix + value).encode()) > spec.byte_limit
        return dict(spec=spec.model_dump(), total=total, over=over)

    async def start(self, spec, *, initial=False):
        async with self.db.session() as s, control(s, self.directory.lock):
            row = await state(s, self.agent, exclusive=True)
            if row.pending or row.previous is not None:
                raise Conflict("Finish the change and remove the previous vectors first.")
            server, _ = server_key(self.directory, spec.server)
            if server.address != spec.address:
                raise Conflict("The server changed. Check the model again.")
            if row.active == spec.model_dump():
                raise Conflict("This model is already in use.")
            total, _ = await counts(s, self.agent, row.generation + 1)
            if total and initial:
                raise Conflict("Changing stored vectors needs confirmation.")
            if total:
                query = """UPDATE nous_system.embedding_state SET pending=CAST(:spec AS jsonb),
                    started_at=clock_timestamp(), failure=NULL WHERE agent_id=:a"""
            else:
                query = """UPDATE nous_system.embedding_state SET active=CAST(:spec AS jsonb),
                    generation=generation+1, switched_at=now(), thresholds=NULL, failure=NULL WHERE agent_id=:a"""
            await s.execute(text(query), {"a": self.agent, "spec": spec.model_dump_json()})
            row = await state(s, self.agent)
            await s.commit()
            self.publish(row)
        if self.task and not self.task.done():
            # An empty first install may still be building the second index set.
            self.task.add_done_callback(lambda task: None if task.cancelled() else self.resume())
        else:
            self.resume()

    async def stop(self, attempt):
        async with self.db.session() as s, control(s, self.directory.lock):
            row = await state(s, self.agent, exclusive=True)
            if not row.pending or row.started_at.isoformat() != attempt:
                raise Conflict("The change already ended. Refresh search.")
            # An interrupted return still owns the retained column. Restore
            # its validity marks. A new rebuild must start with no marks.
            for table in SOURCES:
                await s.execute(
                    text(f"""UPDATE {table} SET embedding_built=:mark
                    WHERE agent_id=:a AND embedding_built=:g"""),
                    {"a": self.agent, "g": row.generation + 1, "mark": row.generation if row.previous else None},
                )
            await s.execute(
                text("""UPDATE nous_system.embedding_state SET pending=NULL, failure=NULL,
                started_at=NULL WHERE agent_id=:a"""),
                {"a": self.agent},
            )
            await s.commit()
            await self.close()
            self.task = None

    async def go_back(self, generation):
        async with self.db.session() as s, control(s, self.directory.lock):
            row = await state(s, self.agent, exclusive=True)
            model = (row.previous or {}).get("model")
            if row.generation != generation or row.pending or not model:
                raise Conflict("The previous model is no longer available. Refresh search.")
            if "legacy" in model:
                if not self.live.legacy or self.directory.stays_home("embedding"):
                    raise Conflict("The previous OpenAI model needs its key and permission to send text.")
            else:
                credentials(self.directory, SearchModel.model_validate(model))
            await s.execute(
                text("""UPDATE nous_system.embedding_state SET pending=previous->'model',
                started_at=clock_timestamp(), failure=NULL WHERE agent_id=:a"""),
                {"a": self.agent},
            )
            await s.commit()
        self.resume()

    def resume(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name="search-rebuild")

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    async def batch(self, table, provider, generation, attempt=None, returning=False):
        # Capture the row version with the text, release the connection before HTTP.
        async with self.db.session() as s:
            rows = (
                await s.execute(
                    text(f"""SELECT id, xmin::text, {SOURCES[table]} FROM {table}
                WHERE agent_id=:a AND NOT {built_condition(generation, returning)} ORDER BY id LIMIT 64"""),
                    {"a": self.agent, "g": generation},
                )
            ).all()
        if not rows:
            return False
        inputs = [source(table, r[2:], self.settings) for r in rows]
        for delay in (*RETRY_DELAYS, None):
            try:
                vectors = iter(await provider.embed_batch([v for v in inputs if v.strip()]))
                break
            except (EmbeddingUnavailableError, TimeoutError):
                if delay is None:
                    raise
                await asyncio.sleep(delay)
        updates = []
        for row, value in zip(rows, inputs, strict=True):
            vec = json.dumps(next(vectors)) if value.strip() else None
            updates.append(dict(id=row.id, version=row[1], a=self.agent, g=generation, vec=vec))
        async with self.db.session() as s:
            target = await slot(s, self.agent, building=True)
            if target.generation != generation or (attempt and (await state(s, self.agent)).started_at != attempt):
                raise Conflict("Search change superseded.")
            await s.execute(
                text(
                    target.sql(f"""UPDATE {table} SET @vector=CAST(:vec AS vector), embedding_built=:g
                WHERE agent_id=:a AND id=:id AND xmin::text=:version""")
                ),
                updates,
            )
            await s.commit()
        return True

    async def repair(self, interrupted=lambda: False):
        """Fill the other three tables while sleep is still running."""
        if not self.live:
            return
        tables = ["heart.procedures", "heart.censors", "heart.episode_chunks"]
        while tables and not interrupted():
            table = tables.pop(0)
            async with self.db.session() as s:
                live = await slot(s, self.agent)
                rows = (
                    await s.execute(
                        live.statement(f"""
                    SELECT id, xmin::text, {SOURCES[table]} FROM {table}
                    WHERE agent_id=:a AND @vector IS NULL ORDER BY id LIMIT 20
                """),
                        {"a": self.agent},
                    )
                ).all()
            if not rows:
                continue
            inputs = [source(table, r[2:], self.settings) for r in rows]
            vectors = await self.live.embed_batch(inputs)
            async with self.db.session() as s:
                target = await slot(s, self.agent, *vectors, write=True)
                await s.execute(
                    text(
                        target.sql(f"""UPDATE {table} SET @vector=CAST(:v AS vector)
                    WHERE agent_id=:a AND id=:id AND xmin::text=:version AND @vector IS NULL""")
                    ),
                    [
                        dict(a=self.agent, id=row.id, version=row[1], v=json.dumps(vector))
                        for row, vector in zip(rows, vectors, strict=True)
                    ],
                )
                await s.commit()
            if len(rows) == 20:
                tables.append(table)

    async def switch(self, generation, attempt):
        # Existing vector transactions hold FOR SHARE. Never queue behind a long chat.
        async with self.db.session() as s:
            await s.execute(text("SET LOCAL lock_timeout = '100ms'"))
            row = await state(s, self.agent, exclusive=True)
            if row.generation + 1 != generation or row.started_at != attempt or not row.pending:
                return True
            total, built = await counts(s, self.agent, generation, bool(row.previous))
            if total != built:
                return False
            await s.execute(
                text("""UPDATE nous_system.embedding_state SET generation=:g,
                previous=jsonb_build_object('model', active, 'limits',
                    CASE WHEN generation=0 THEN '{}'::jsonb ELSE thresholds END),
                active=pending, pending=NULL, failure=NULL, started_at=NULL,
                thresholds=NULLIF(previous->'limits','null'::jsonb), switched_at=now() WHERE agent_id=:a"""),
                {"g": generation, "a": self.agent},
            )
            row = await state(s, self.agent)
            await s.commit()
            self.publish(row)
            return True

    async def run(self):
        attempt = None
        try:
            async with self.db.session() as s:
                row = await state(s, self.agent)
            attempt = row.started_at
            if row.failure:
                async with self.db.session() as s:
                    await s.execute(
                        text("UPDATE nous_system.embedding_state SET failure=NULL WHERE agent_id=:a"), {"a": self.agent}
                    )
                    await s.commit()
            if not row.pending:
                if row.generation % 2:
                    await build_indexes(self.db)
                return
            generation = row.generation + 1
            if "legacy" in row.pending:
                provider = self.live.legacy
                if not provider:
                    raise Conflict("The original model needs its key.")
                provider.model = row.pending["legacy"]
                provider.dimensions = row.pending["dimensions"]
            else:
                provider = Compatible(SearchModel.model_validate(row.pending), self.directory)
            provider.set_recorder(self.live._recorder)
            indexed = False
            while True:
                for table in SOURCES:
                    while await self.batch(table, provider, generation, attempt, bool(row.previous)):
                        await asyncio.sleep(0)
                if not indexed and generation % 2:
                    await build_indexes(self.db)
                    indexed = True
                try:
                    if await self.switch(generation, attempt):
                        return
                except DBAPIError as exc:
                    if getattr(exc.orig, "sqlstate", None) != "55P03":
                        raise
                await asyncio.sleep(0.25)
        except Exception:
            async with self.db.session() as s:
                await s.execute(
                    text("""UPDATE nous_system.embedding_state
                    SET failure='Rebuild paused. Check the server and disk space, then retry.'
                    WHERE agent_id=:a AND started_at IS NOT DISTINCT FROM :attempt"""),
                    {"a": self.agent, "attempt": attempt},
                )
                await s.commit()

    async def confirm(self, generation, limits):
        if set(limits) != set(LIMITS) or not all(type(v) in (float, int) and 0 <= v <= 1 for v in limits.values()):
            raise Conflict("Enter a value from 0 to 1 for each threshold.")
        managed = self.settings.model_dump(include=self.managed)
        if any(limits[k] != v for k, v in managed.items()):
            raise Conflict("Thresholds changed in Settings. Refresh search before confirming.")
        limits = {k: v for k, v in limits.items() if k not in self.managed}
        async with self.db.session() as s, control(s, self.directory.lock):
            row = await state(s, self.agent, exclusive=True)
            if not generation or row.generation != generation or row.pending:
                raise Conflict("The active model changed.")
            await s.execute(
                text("""UPDATE nous_system.embedding_state SET thresholds=CAST(:limits AS jsonb)
                WHERE agent_id=:a"""),
                {"a": self.agent, "limits": json.dumps(limits)},
            )
            row = await state(s, self.agent)
            await s.commit()
            self.publish(row)

    async def remove_previous(self, generation):
        # The previous marker prevents another rebuild until deletion finishes.
        # Use short shared transactions so chat and ordinary writes continue.
        for table in SOURCES:
            while True:
                async with self.db.session() as s, control(s, self.directory.lock):
                    live = await slot(s, self.agent, write=True)
                    row = await state(s, self.agent)
                    if live.generation != generation or row.previous is None or row.pending:
                        raise Conflict("The previous model changed.")
                    column = "embedding" if generation % 2 else "embedding_b"
                    result = await s.execute(
                        text(f"""
                        UPDATE {table} SET {column}=NULL
                        WHERE id IN (SELECT id FROM {table} WHERE agent_id=:a AND {column} IS NOT NULL LIMIT 512)
                    """),
                        {"a": self.agent},
                    )
                    await s.commit()
                    if not result.rowcount:
                        break
        async with self.db.session() as s, control(s, self.directory.lock):
            row = await state(s, self.agent, exclusive=True)
            if row.pending or row.generation != generation:
                raise Conflict("The previous model changed.")
            await s.execute(
                text("UPDATE nous_system.embedding_state SET previous=NULL WHERE agent_id=:a AND generation=:g"),
                {"a": self.agent, "g": generation},
            )
            await s.commit()


async def load_for_script(db, settings, agent_id):
    """A maintenance process reads the saved choice, never seeds or starts a rebuild."""
    from nous.llm.directory import Directory

    local = settings.model_copy(update={"agent_id": agent_id})
    if local.autonomy_settings_enabled:
        from nous.autonomy.store import apply_stored_settings

        # Use the same validated cutoffs as the running server without replacing CLI overrides.
        stored = await apply_stored_settings(db, agent_id, local.model_copy())
        for key in stored.keys() & LIMITS.keys():
            setattr(local, key, stored[key])
    directory = Directory(local, db)
    await directory.load(seed_environment=False)
    return await Rebuild(directory).load(resume=False)
