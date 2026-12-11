"""Settings to UI, Phase 1a: ``nous_eval.retrieval --with-stored-settings`` applies the eval agent's saved settings as
the store's load does (a row with a matching record, nothing else) to the Settings every config is built from; without
the flag nothing is read. The matrix run itself is stubbed: only what it is handed is checked."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from nous.config import Settings
from nous.storage.models import AutonomySetting, AutonomySettingLog
from nous_eval import retrieval
from nous_eval.config import EvalSettings

pytestmark = pytest.mark.postgres_only


async def _run(monkeypatch, tmp_path: Path, agent_id: str, flag: bool, probe=None) -> dict:
    """Run ``_run_async`` with the eval DB pointed at the test database; return what the matrix was handed."""
    s = Settings()  # the test database's connection, as the db fixture builds it
    eval_settings = EvalSettings(
        _env_file=None,
        db_host=s.db_host,
        db_port=s.db_port,
        db_user=s.db_user,
        db_password=s.db_password,
        db_name=s.db_name,
        agent_id=agent_id,
        git_sha_override="test",
        report_dir=tmp_path,
        run_history_enabled=False,
    )
    seen: dict = {}

    async def matrix(*, main_settings_template, **_kwargs):
        seen.update(mmr=main_settings_template.mmr_enabled, pin=main_settings_template.fact_pin_top_k)
        if probe is not None:
            seen.update(probe=probe())
        return []

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(retrieval, "Settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(retrieval, "_eval_db_reachable", lambda _s: True)
    monkeypatch.setattr(retrieval, "_verify_fixture_version", nothing)
    monkeypatch.setattr(retrieval, "_verify_corpus_agent_id", nothing)
    monkeypatch.setattr(retrieval, "load_qrels", lambda *_a, **_k: [object()])
    monkeypatch.setattr(retrieval, "run_matrix", matrix)
    monkeypatch.setattr(retrieval, "render_markdown", lambda **_k: "")
    monkeypatch.setattr(retrieval, "render_json", lambda **_k: "")
    monkeypatch.setattr(retrieval, "write_reports", lambda **_k: (tmp_path / "r.md", tmp_path / "r.json"))
    args = retrieval.build_parser().parse_args(["--with-stored-settings"] if flag else [])
    source = SimpleNamespace(
        available=True,
        spec=SimpleNamespace(name="probes", review_filter=False),
        include_unreviewed=False,
        resolved_path="unused",
    )
    assert await retrieval._run_async(args, eval_settings, [], [source]) == 0
    return seen


@pytest.mark.parametrize("flag", [True, False])
async def test_the_flag_applies_the_saved_settings_with_a_matching_record(db, monkeypatch, tmp_path, flag):
    # mutant: the flag not wired (the matrix gets the server's values)
    agent_id = f"test-settings-eval-{uuid.uuid4().hex[:12]}"
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key="mmr_enabled", value=True, updated_by="owner"))
        session.add(AutonomySettingLog(agent_id=agent_id, key="mmr_enabled", old_value=None, new_value=True, actor="o"))
        session.add(AutonomySetting(agent_id=agent_id, key="fact_pin_top_k", value=5, updated_by="owner"))  # no record
        await session.commit()
    try:
        seen = await _run(monkeypatch, tmp_path, agent_id, flag)
    finally:
        async with db.session() as session:
            for model in (AutonomySetting, AutonomySettingLog):
                await session.execute(delete(model).where(model.agent_id == agent_id))
            await session.commit()
    assert seen == {"mmr": flag, "pin": 0}


async def test_the_flag_puts_saved_search_weights_where_the_resolvers_read_them(db, monkeypatch, tmp_path):
    # Phase 1b. mutant: vector_weight is set on the template only, which the search resolvers never read
    from nous.heart.search import _resolve_vector_weight
    from nous.runtime_config import RuntimeConfig

    defaults = {
        "NOUS_RRF_K": "60",
        "NOUS_VECTOR_WEIGHT": "0.7",
        "NOUS_HYBRID_SEARCH_KEYWORD_ENABLED": "true",
        "NOUS_HYBRID_KEYWORD_OR_FALLBACK_ENABLED": "false",
    }
    for var, value in defaults.items():
        monkeypatch.setenv(var, value)  # put back after the test: the flag publishes these
    monkeypatch.setattr(RuntimeConfig, "_instance", None)
    agent_id = f"test-settings-eval-{uuid.uuid4().hex[:12]}"
    async with db.session() as session:
        session.add(AutonomySetting(agent_id=agent_id, key="vector_weight", value=0.5, updated_by="owner"))
        log = AutonomySettingLog(agent_id=agent_id, key="vector_weight", old_value=None, new_value=0.5, actor="o")
        session.add(log)
        await session.commit()
    try:
        seen = await _run(monkeypatch, tmp_path, agent_id, True, probe=_resolve_vector_weight)
    finally:
        async with db.session() as session:
            for model in (AutonomySetting, AutonomySettingLog):
                await session.execute(delete(model).where(model.agent_id == agent_id))
            await session.commit()
    assert seen["probe"] == 0.5
    # A config that sets its own weight still wins over the published one (run_matrix resets RuntimeConfig per config).
    from nous_eval.retrieval_runner import RetrievalConfig, _apply_config_flags

    RuntimeConfig.reset()
    _apply_config_flags(Settings(_env_file=None), RetrievalConfig(name="heavy", flags={"vector_weight": 0.9}))
    assert _resolve_vector_weight() == 0.9
    RuntimeConfig.reset()
    assert _resolve_vector_weight() == 0.5  # a config that sets none: the saved value
