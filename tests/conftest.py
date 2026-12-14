"""Test fixtures using real Postgres via docker-compose, or SQLite in-memory for offline runs.

Set NOUS_TEST_DB=postgres to use a live PostgreSQL database.
The default (sqlite) runs with an in-memory SQLite backend; tests that
require Postgres-specific features are skipped automatically.
"""

import asyncio
import hashlib
import os
import random

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from nous.config import Settings
from nous.storage.database import Database
from nous.storage.models import Guardrail

# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------

USE_POSTGRES: bool = os.environ.get("NOUS_TEST_DB", "sqlite") == "postgres"

# ---------------------------------------------------------------------------
# Integration test gating
# ---------------------------------------------------------------------------


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add --integration flag to run tests that require a live PostgreSQL database."""
    parser.addoption(
        "--integration",
        action="store_true",
        default=False,
        help="run integration tests that require a live PostgreSQL database",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip @pytest.mark.integration tests unless --integration flag is passed."""
    if config.getoption("--integration"):
        return
    skip_integration = pytest.mark.skip(reason="requires --integration flag (live PostgreSQL)")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip_integration)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Skip tests marked postgres_only when running without a real Postgres connection."""
    if "postgres_only" in item.keywords and not USE_POSTGRES:
        pytest.skip("requires NOUS_TEST_DB=postgres (real PostgreSQL connection)")

# ---------------------------------------------------------------------------
# Mock embedding provider (P1-4 fix: PRNG-seeded, L2-normalized vectors)
# ---------------------------------------------------------------------------


class MockEmbeddingProvider:
    """Returns deterministic, L2-normalized embeddings seeded from text hash.

    Uses PRNG seeded from SHA-256 hash of the input text to produce
    genuinely different 1536-dim vectors for different inputs. Unlike
    the naive hash-cycling approach, cosine similarity between unrelated
    texts is near zero while identical texts produce identical vectors.
    """

    async def embed(self, text: str, fail_fast: bool = False) -> list[float]:
        h = hashlib.sha256(text.encode()).hexdigest()
        rng = random.Random(h)
        vec = [rng.gauss(0, 1) for _ in range(1536)]
        norm = sum(x * x for x in vec) ** 0.5
        return [x / norm for x in vec]

    async def embed_near(self, text: str, noise: float = 0.05) -> list[float]:
        """Generate embedding similar to embed(text) but with controlled noise.

        Produces vectors with cosine similarity ~(1 - noise) to the base embedding.
        Used for testing near-duplicate detection and similarity thresholds.
        """
        base = await self.embed(text)
        rng = random.Random(f"{text}_near_{noise}")
        noisy = [v + rng.gauss(0, noise) for v in base]
        norm = sum(x * x for x in noisy) ** 0.5
        return [x / norm for x in noisy]

    async def embed_batch(self, texts: list[str], fail_fast: bool = False) -> list[list[float]]:
        return [await self.embed(t) for t in texts]

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_undo_journal():
    """The undo journal is process-wide: a test that runs create_components
    installs one under the real workspace_dir. Start and end every test without it."""
    from nous import undo_journal

    undo_journal.set_journal(None)
    yield
    undo_journal.set_journal(None)


@pytest.fixture(autouse=True)
def _no_shared_settings():
    """The shared Settings is process-wide: a test that runs create_components registers its own. Start and end every
    test without one, so the search resolvers read the env as each test sets it."""
    from nous.config import register_shared_settings

    register_shared_settings(None)
    yield
    register_shared_settings(None)


@pytest.fixture(autouse=True)
def _no_tool_guard():
    """F115: the tool guard is process-wide. Start and end every test without one."""
    from nous.autonomy import tool_guard

    tool_guard.install(None)
    yield
    tool_guard.install(None)


@pytest.fixture(autouse=True)
def _no_outside_judge():
    """F118: the running outside judge is process-wide. Start and end every test without one."""
    from nous import judge

    judge.set_current(None)
    yield
    judge.set_current(None)


@pytest.fixture(autouse=True)
def _no_registered_secrets():
    """F118: the values registered with the redaction are process-wide. End every test with none, so a value one test
    registered never masks text in another."""
    yield
    from nous.cognitive import ledger_store

    with ledger_store._registered_lock:
        ledger_store._registered_counts.clear()
        ledger_store._publish_registered()


# ---------------------------------------------------------------------------
# Database fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(scope="session")
async def db():
    """Session-scoped database connection pool.

    Uses a real PostgreSQL connection when ``NOUS_TEST_DB=postgres``,
    or an in-memory SQLite database otherwise. Tests that require
    Postgres-specific features must be marked ``@pytest.mark.integration``
    or ``@pytest.mark.postgres_only``.
    """
    if USE_POSTGRES:
        settings = Settings()
        database = Database(settings)
        await database.connect()
        yield database
        await database.disconnect()
    else:
        from sqlite_compat import TestDatabase, create_test_engine, create_tables

        engine = await create_test_engine()
        await create_tables(engine)
        database = TestDatabase(engine)
        await database.connect()
        yield database
        await database.disconnect()


@pytest.fixture(scope="session")
def settings() -> Settings:
    """Session-scoped settings instance."""
    return Settings()


@pytest_asyncio.fixture
async def session(db):
    """Function-scoped session with transaction rollback isolation.

    Tests can use the session freely — the entire transaction is rolled
    back after each test via the outer connection transaction.
    """
    async with db.engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        yield session
        await session.close()
        await trans.rollback()


# ---------------------------------------------------------------------------
# Brain fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_embeddings() -> MockEmbeddingProvider:
    """Mock embedding provider for tests needing deterministic vectors."""
    return MockEmbeddingProvider()


@pytest_asyncio.fixture
async def heart(db, mock_embeddings):
    """Heart instance with mock embeddings for testing."""
    from nous.config import Settings
    from nous.heart import Heart

    settings = Settings()
    h = Heart(db, settings, embedding_provider=mock_embeddings)
    yield h
    await h.close()


@pytest_asyncio.fixture
async def heart_with_admission(db, mock_embeddings):
    """Heart with active admission control (LLM disabled, heuristic only)."""
    from nous.heart import Heart
    from nous.heart.admission import AdmissionConfig, AdmissionController

    config = AdmissionConfig(shadow_mode=False, utility_llm_enabled=False)
    controller = AdmissionController(config=config)
    settings = Settings()
    h = Heart(db, settings, embedding_provider=mock_embeddings)
    h.facts._admission_controller = controller
    yield h
    await h.close()


@pytest_asyncio.fixture
async def heart_with_strict_admission(db, mock_embeddings):
    """Heart with strict admission (threshold=0.99)."""
    from nous.heart import Heart
    from nous.heart.admission import AdmissionConfig, AdmissionController

    config = AdmissionConfig(shadow_mode=False, utility_llm_enabled=False, threshold=0.99)
    controller = AdmissionController(config=config)
    settings = Settings()
    h = Heart(db, settings, embedding_provider=mock_embeddings)
    h.facts._admission_controller = controller
    yield h
    await h.close()


@pytest_asyncio.fixture
async def heart_with_shadow_admission(db, mock_embeddings):
    """Heart with shadow mode admission."""
    from nous.heart import Heart
    from nous.heart.admission import AdmissionConfig, AdmissionController

    config = AdmissionConfig(shadow_mode=True, utility_llm_enabled=False)
    controller = AdmissionController(config=config)
    settings = Settings()
    h = Heart(db, settings, embedding_provider=mock_embeddings)
    h.facts._admission_controller = controller
    yield h
    await h.close()


GUARDRAIL_TEST_AGENT = "test-guardrail-agent"


@pytest_asyncio.fixture
async def seed_guardrails(session):
    """Insert the 4 default guardrails into the test session.

    Uses a test-specific agent_id to avoid unique constraint collisions
    with seed.sql data that is already loaded in the real database.

    Uses legacy JSONB format to test backward compatibility.
    """
    guardrails = [
        Guardrail(
            agent_id=GUARDRAIL_TEST_AGENT,
            name="no-high-stakes-low-confidence",
            description="Block high-stakes decisions with low confidence",
            condition={"stakes": "high", "confidence_lt": 0.5},  # Legacy JSONB
            severity="block",
            priority=100,
        ),
        Guardrail(
            agent_id=GUARDRAIL_TEST_AGENT,
            name="no-critical-without-review",
            description="Block critical-stakes without explicit review",
            condition={"stakes": "critical"},  # Legacy JSONB
            severity="block",
            priority=90,
        ),
        Guardrail(
            agent_id=GUARDRAIL_TEST_AGENT,
            name="require-reasons",
            description="Block decisions without at least one reason",
            condition={"reason_count_lt": 1},  # Legacy JSONB
            severity="block",
            priority=110,
        ),
        Guardrail(
            agent_id=GUARDRAIL_TEST_AGENT,
            name="low-quality-recording",
            description="Block low-quality decisions (missing tags/pattern)",
            condition={"quality_lt": 0.5},  # Legacy JSONB
            severity="block",
            priority=120,
        ),
    ]
    for g in guardrails:
        session.add(g)
    await session.flush()
    return guardrails


# ---------------------------------------------------------------------------
# The read-only database login (db_query)
# ---------------------------------------------------------------------------

READER_ROLE = "nous_reader"


@pytest_asyncio.fixture(scope="session")
async def reader_role(db) -> str:
    """The login ``scripts/ops/db_roles.sql`` creates for ``db_query``.

    Skips where the role does not exist (the main test job and a development database, which never run the
    role script). With ``NOUS_REQUIRE_READER_ROLE=1`` (the "DB roles" CI job) a missing role fails instead, so
    the role tests cannot pass by skipping there.
    """
    from sqlalchemy import text

    async with db.engine.connect() as conn:
        exists = (
            await conn.execute(text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :r)"), {"r": READER_ROLE})
        ).scalar()
    if not exists:
        if os.environ.get("NOUS_REQUIRE_READER_ROLE") == "1":
            pytest.fail(f"{READER_ROLE} does not exist and NOUS_REQUIRE_READER_ROLE=1: run scripts/ops/db_roles.sql")
        pytest.skip(f"{READER_ROLE} does not exist (scripts/ops/db_roles.sql has not run on this database)")
    return READER_ROLE


@pytest.fixture(scope="session")
def reader_settings(reader_role) -> Settings:
    """Settings that log ``db_query`` in as the reader: the password comes from ``NOUS_READER_DB_PASSWORD``."""
    settings = Settings()
    if settings.reader_db_user != reader_role or not settings.reader_db_password:
        if os.environ.get("NOUS_REQUIRE_READER_ROLE") == "1":
            pytest.fail(f"set NOUS_READER_DB_PASSWORD (and NOUS_READER_DB_USER={reader_role}) to log in as the reader")
        pytest.skip("NOUS_READER_DB_PASSWORD is not set")
    return settings


async def drain_track_access() -> None:
    """Wait for the access counts a search or recall fired in the background (``_fire_track_access``): read
    ``recall_count`` or ``last_recalled_at``, or delete the rows, only after them (the counter takes a lock per row,
    and a DELETE racing it deadlocked a test's cleanup)."""
    from nous.heart.facts import _TRACK_ACCESS_TASKS

    await asyncio.gather(*list(_TRACK_ACCESS_TASKS))
