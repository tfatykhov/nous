"""Settings to UI Phase 0b: readers that are not handed the app's Settings take the registered shared one, so a value
set on it in place (as the autonomy store does) reaches them; with nothing registered they keep their env fallback."""

from __future__ import annotations

import pytest
from test_compensation import _approval_node

from nous.cognitive.intent import IntentClassifier
from nous.config import Settings, register_shared_settings, shared_settings
from nous.dag.schemas import DAGCreateRequest
from nous.heart import search


def _set(settings: Settings, key: str, value: object) -> None:
    object.__setattr__(settings, key, value)  # as the autonomy store applies a value


def test_the_search_resolver_reads_the_shared_settings_live(monkeypatch):
    monkeypatch.setenv("NOUS_HYBRID_SEARCH_KEYWORD_ENABLED", "false")
    shared = Settings(_env_file=None, hybrid_search_keyword_enabled=True)
    register_shared_settings(shared)
    assert shared_settings() is shared
    assert search._resolve_keyword_enabled() is True  # the shared object, not the env
    _set(shared, "hybrid_search_keyword_enabled", False)
    assert search._resolve_keyword_enabled() is False  # a change in place reaches the next call
    register_shared_settings(None)
    assert search._resolve_keyword_enabled() is False  # nothing registered: the env, as evals and CLIs use it
    monkeypatch.setenv("NOUS_HYBRID_SEARCH_KEYWORD_ENABLED", "true")
    assert search._resolve_keyword_enabled() is True


def test_the_dag_validator_reads_the_shared_settings_live():
    nodes, edges = _approval_node(default_outcome="proceed", undoable_successor=True)
    shared = Settings(_env_file=None, dag_approval_proceed_default_enabled=False)
    register_shared_settings(shared)
    with pytest.raises(ValueError, match="stop"):
        DAGCreateRequest(name="test", nodes=nodes, edges=edges)
    _set(shared, "dag_approval_proceed_default_enabled", True)
    assert len(DAGCreateRequest(name="test", nodes=nodes, edges=edges).nodes) == 3


def test_the_intent_classifier_reads_the_query_mode_at_each_use():
    settings = Settings(_env_file=None, context_query_mode="conditional")
    classifier = IntentClassifier(settings)
    assert classifier._conditional is True
    _set(settings, "context_query_mode", "bag")
    assert classifier._conditional is False
