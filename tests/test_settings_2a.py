"""Settings to UI, Phase 2 batch "What Nous recalls": the card and group shape of ``registry.SETTINGS``, each key's
parent
checked against the code that reads it, the choices of a ``str`` field, and a real reader for the keys whose reader is
cheap to call. Every added key is also saved and reset through the real store, and its candidate checked, by the
parametrised tests of ``test_settings_store.py`` (they run over ``registry.SETTINGS``). Only field names and plain
values are asserted. Each test names the mutant it kills."""

from __future__ import annotations

import inspect
import math
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nous.api import autonomy_routes
from nous.api import retrieval_pipeline as rp
from nous.autonomy import registry
from nous.autonomy import store as store_module
from nous.autonomy.registry import Setting
from nous.autonomy.store import AutonomyRefused, AutonomyStore
from nous.brain.spreading_activation import should_use_spreading_activation
from nous.config import Settings
from nous.handlers.sleep_handler import SleepHandler
from nous.heart.entity_profile import use_mode
from nous.heart.residual_activation import ResidualActivator
from tests import settings_reads
from tests.settings_reads import scan
from tests.test_settings_2b import KEYS_2B
from tests.test_settings_store import _rows, _store, agent_id, cleanup  # noqa: F401  (fixtures)

BASE_KEYS = {  # registered before this batch (1a and 1b): their placement is checked, their readers have own tests
    "cross_encoder_max_candidates",
    "cross_encoder_order_only",
    "mmr_enabled",
    "relevance_floor_enabled",
    "relevance_drop_ratio",
    "staleness_penalty_enabled",
    "staleness_half_life_days",
    "confidence_calibration_factor",
    "fact_format_max_chars",
    "fact_format_full_top_n",
    "fact_pin_top_k",
    "candidate_facts_stable_limit",
    "context_episode_untagged_diversity_cap",
    "proc_catalog_enabled",
    "proc_recommended_body_max_chars",
    "episode_chunk_recall_limit",
    "episode_summary_max_chunks",
    "transcript_max_chars",
    "profile_card_enabled",
    "profile_recency_enabled",
    "profile_core_enabled",
    "profile_intent_leg_enabled",
    "date_leg_enabled",
    "date_leg_inline_rrf",
    "keyed_fact_leg_enabled",
    "recall_backstop_enabled",
    "recall_include_parent_episodes",
    "recall_merge_history_enabled",
    "chunk_hybrid_search_enabled",
    "graph_adjacency_boost_enabled",
    "graph_inferred_edge_penalty",
    "graph_associative_edge_multiplier",
    "sleep_timeout",
    "frame_context_enabled",
    "frame_carry_enabled",
    "vector_weight",
    "rrf_k",
    "cross_encoder_enabled",
    "temporal_said_date_enabled",
    "heartbeat_tick_interval",
    "heartbeat_quiet_start",
    "heartbeat_quiet_end",
    "heartbeat_daily_token_budget",
    "heartbeat_health_interval",
    "heartbeat_self_initiated_interval",
}
ADDED = [s for s in registry.SETTINGS if s.card == registry.RECALL and s.key not in BASE_KEYS and s.key not in KEYS_2B]  # 2b checks its own

RECALL_GROUPS = {
    "Search basics",
    "Ranking and cut-off",
    "Dates and time",
    "Extra search legs",
    "Spreading activation",
    "Graph recall",
    "Carry-over and memory strength",
    "What goes into the prompt",
    "Profiles of people and things",
    "Procedures and skills offered",
}


@pytest.fixture(scope="module")
def found() -> settings_reads.Scan:
    return scan()


def _set(settings: Settings, key: str, value) -> None:
    AutonomyStore(None, settings)._set(key, value)


# ---- shape: card, group, parents, choices ----------------------------------------------------------------------------


def test_every_row_is_placed_in_a_card_and_a_group():
    # mutant: a row registered without its card or group, or in a recall group the screen does not know
    assert len(ADDED) == 160
    for row in registry.SETTINGS:
        assert row.card and row.group, row.key
    assert {r.group for r in registry.SETTINGS if r.card == registry.RECALL} == RECALL_GROUPS
    assert {r.card for r in registry.SETTINGS} == {
        registry.RECALL,
        registry.STORES,
        registry.UPKEEP,
        registry.TURNS,
        registry.BACKGROUND,
        registry.HEARTBEAT,
        registry.RECORDS,
        registry.COMMITMENTS,
        registry.GUARDS,
    }


def test_a_groups_rows_are_together_in_registry_order():
    # mutant: rows of one group split apart (the screen lists a group in registry order)
    seen: list[tuple[str, str]] = []
    for row in registry.SETTINGS:
        place = (row.card, row.group)
        if not seen or seen[-1] != place:
            assert place not in seen, place
            seen.append(place)


def _indent(row: Setting) -> int:
    """How many own-row parents in the same group sit above ``row``: the levels the screen indents it."""
    for parent in row.depends_on:
        own = registry.setting_by_key(parent)
        if own is not None and (own.card, own.group) == (row.card, row.group):
            return 1 + _indent(own)
    return 0


def test_a_parent_is_a_switch_that_is_not_the_row_itself_and_chains_stay_short():
    # mutant: a parent that is a number, a self-reference or a cycle (the screen indents two levels at most)
    for row in registry.SETTINGS:
        for parent in row.depends_on:
            assert parent != row.key and parent in Settings.model_fields, row.key
            kind = Settings.model_fields[parent].annotation
            # recall_deep_max_items is a number whose 0 means off, so it is a switch to the floors under it
            non_bool_switch = parent in (
                "spreading_activation_enabled", "recall_deep_max_items", "dreaming_mode", "wide_choice_mode",
                "later_news_mode",
            )
            assert kind is bool or non_bool_switch, (row.key, parent)
            own = registry.setting_by_key(parent)
            if own is not None:
                assert own.card == row.card, (row.key, parent)
        assert _indent(row) <= 2, f"{row.key} sits three levels down"


def test_a_switch_that_is_a_row_comes_before_the_knobs_in_its_group_that_depend_on_it():
    # mutant: a knob listed above its switch (the screen would show the knob first, indented under nothing)
    position = {r.key: i for i, r in enumerate(registry.SETTINGS)}
    for row in registry.SETTINGS:
        for parent in row.depends_on:
            own = registry.setting_by_key(parent)
            if own is not None and (own.card, own.group) == (row.card, row.group):
                assert position[parent] < position[row.key], (row.key, parent)


def test_the_help_of_every_added_row_is_one_short_plain_sentence():
    # mutant: a developer note (feature number, spec, calibration) shown as help
    for row in ADDED:
        text = Settings.model_fields[row.key].description or ""
        assert 20 <= len(text) <= 200, (row.key, len(text))
        assert not re.search(
            r"\bF\d{2,3}\b|\bPR \d|Phase|codex|NOUS_|\bspec\b|\bCALIBRATION\b|\d{4}-\d\d-\d\d", text
        ), row.key


def test_a_str_choice_has_its_words_and_no_other_field_has_any():
    # mutant: a str field registered without choices (any word could be saved) or a bool or number with choices
    for row in registry.SETTINGS:
        kind = Settings.model_fields[row.key].annotation
        if row.key in {"promise_gate_classifier_model", "dream_model", "wide_choice_model"}:
            assert not row.choices  # Model IDs are validated against the provider configuration.
        elif kind is str:
            assert row.choices and Settings.model_fields[row.key].default in row.choices, row.key
        else:
            assert not row.choices, row.key
    assert registry.setting_by_key("spreading_activation_enabled").choices == ("auto", "true", "false")
    assert registry.setting_by_key("profile_identity_dedup_scope").choices == ("line", "blob")
    assert registry.setting_by_key("entity_profile_use").choices == ("off", "trace", "on")


def test_the_advanced_rule_keeps_main_switches_and_choices_in_view():
    # mutant: every row folded, or none
    advanced = {s.key: registry.is_advanced(s) for s in registry.SETTINGS}
    assert advanced["entity_profile_use"] is False  # a choice with no parent
    assert advanced["profile_identity_dedup_scope"] is False  # a choice with no parent
    assert advanced["mmr_enabled"] is False  # a switch with no parent
    assert advanced["spreading_activation_enabled"] is True  # a choice under a switch
    assert advanced["residual_decay_mode"] is True  # a Literal under a switch
    assert advanced["vector_weight"] is False  # marked main
    assert advanced["date_leg_k"] is True  # a number under a switch
    assert advanced["spreading_fan_normalisation_enabled"] is True  # a switch under a switch
    assert registry.is_advanced(Setting("mmr_enabled", advanced=True)) is True  # the override


# ---- parents against the code that reads them ----------------------------------------------------------------------


def _funcs(found: settings_reads.Scan, key: str) -> set[tuple[str, str]]:
    return {(r.file, r.func) for r in found.reads if r.field == key}


def test_every_added_key_is_read_where_it_is_used(found):
    # mutant: a dead control (no reader of the key at use). Three readers go through getattr(brain.settings, ...), a
    # form the scan does not follow; the next test pins their source.
    unseen = {
        "tinyhippo_consolidated_boost_factor",
        "tinyhippo_consolidated_boost_enabled",
        "graph_adjacency_boost_exclude_deterministic",
    }
    for row in ADDED:
        reads = [r for r in found.reads if r.field == row.key and not r.start]
        assert bool(reads) or row.key in unseen, row.key


def test_the_getattr_readers_the_scan_cannot_follow_name_their_keys():
    # mutant: the boost reader renamed or dropped while the screen still offers its keys
    source = inspect.getsource(rp)
    for key in (
        "tinyhippo_consolidated_boost_factor",
        "tinyhippo_consolidated_boost_enabled",
        "graph_adjacency_boost_exclude_deterministic",
    ):
        assert f'"{key}"' in source, key
    boost = source[source.index("stc_on = bool(") :][:400]
    assert "tinyhippo_lite_enabled" in boost and "tinyhippo_consolidated_boost_enabled" in boost


def test_the_review_fixes_to_parents_and_ranges_hold_against_their_readers():
    # mutant: each is a parent or a range that was wrong against the reader (see the comment on each)
    by = registry.setting_by_key
    # ProfileCardWriter reads these three and is built only under the writer switch; the token cap is read by the
    # prompt builder too, so it has no parent
    for key in ("profile_card_max_entries", "profile_card_source_limit", "profile_card_episodes"):
        assert by(key).depends_on == ("profile_card_writer_enabled",)
    assert by("profile_card_max_tokens").depends_on == ()
    # quiet_hours_end is also read by the continuation timing and the goal driver, whatever the heartbeat switch says
    assert by("heartbeat_quiet_start").depends_on == () and by("heartbeat_quiet_end").depends_on == ()
    # only a reader behind the date leg, the recency resolver, graph recall or graph-primary selection reads these
    assert by("temporal_read_intervals_enabled").depends_on == ("date_leg_enabled",)
    for key in ("temporal_resolver_intervals_enabled", "profile_recency_enabled"):
        assert by(key).depends_on == ("recency_resolver_enabled",)
    for key in ("spreading_activation_enabled", "heart_graph_all_types_enabled"):
        assert by(key).depends_on == ("graph_recall_enabled",)
    assert by("strategy_cards_retrieval_enabled").depends_on == ("proc_selection_graph_primary",)
    # 0 means no cap for the reader of the hourly budget, and the wordings count includes the original
    assert (by("query_expansion_max_per_hour").low, by("query_expansion_max_variants").low) == (1, 2)
    assert by("heart_graph_neighbors_per_seed").low == 1  # the reader does max(1, n)
    # deferred with the cascade batch: they matter only under context_query_mode=conditional, which a validator writes
    assert by("context_query_short_chars") is None and by("context_skip_unchanged_ttl_seconds") is None


# ---- the corrected parents, each pinned to its real reader --------------------------------------------------------


def test_procedure_score_floor_has_no_parent_and_is_read_in_the_prompt_builder(found):
    # mutant: the floor tied to the sleep-time skill learner (procedure_learning_enabled), as the name suggested
    assert registry.setting_by_key("procedure_score_floor").depends_on == ()
    floor = _funcs(found, "procedure_score_floor")
    assert floor and all(file == "nous/cognitive/context.py" for file, _ in floor)
    assert all(
        file.startswith(("nous/handlers/procedure_learner", "nous/main"))
        for file, _ in _funcs(found, "procedure_learning_enabled")
    )


def test_strategy_cards_per_turn_depends_on_the_retrieval_switch_the_prompt_builder_reads(found):
    # mutant: the card allowance tied to strategy_cards_enabled (the distiller's switch) instead of retrieval
    assert registry.setting_by_key("strategy_cards_retrieval_enabled").depends_on == ("proc_selection_graph_primary",)
    assert registry.setting_by_key("strategy_cards_max_per_turn").depends_on == ("strategy_cards_retrieval_enabled",)
    assert _funcs(found, "strategy_cards_max_per_turn") & _funcs(found, "strategy_cards_retrieval_enabled")


def test_the_spreading_fan_and_associative_knobs_depend_on_the_switch_their_reader_checks(found):
    # mutant: the knobs tied to the master spreading switch: spreading_activation_search reads them only with the
    # fan normalisation (or the associative edges) on, so the screen would show a live knob that does nothing
    for key in ("spreading_fan_free_degree", "spreading_fan_exponent"):
        assert registry.setting_by_key(key).depends_on == ("spreading_fan_normalisation_enabled",)
    assert registry.setting_by_key("spreading_associative_weight_mult").depends_on == (
        "spreading_associative_edges_enabled",
    )
    for key in ("spreading_fan_free_degree", "spreading_associative_weight_mult"):
        assert _funcs(found, key) == {("nous/brain/spreading_activation.py", "spreading_activation_search")}


def test_entity_profile_use_has_no_parent_and_the_writer_knobs_have_the_writer():
    # mutant: the prompt switch tied to the writer: profiles already written are shown with the writer off
    assert registry.setting_by_key("entity_profile_use").depends_on == ()
    assert use_mode(SimpleNamespace(entity_profile_use="on", entity_profile_writer_enabled=False)) == "on"
    for key in ("entity_profile_min_facts", "entity_profile_max_calls_per_day", "entity_profile_source_limit"):
        assert registry.setting_by_key(key).depends_on == ("entity_profile_writer_enabled",)


def _sleep(settings: Settings):
    heart = MagicMock()
    session = MagicMock()
    session.commit = AsyncMock()
    heart.db.session.return_value.__aenter__ = AsyncMock(return_value=session)
    heart.db.session.return_value.__aexit__ = AsyncMock(return_value=False)
    return SimpleNamespace(_settings=settings, _heart=heart)


_STATS = {
    "f044_promoted": 0,
    "f044_n_tagged": 0,
    "f044_n_consolidated": 0,
    "f044_ltp_ge1": 0,
    "f044_ltp_ge2": 0,
    "f044_ltp_ge3": 0,
    "f044_reinforced_24h": 0,
}


async def test_the_sleep_weakening_reads_alpha_only_with_its_own_switch_and_the_threshold_with_the_master():
    # mutant: tinyhippo_alpha tied to the master switch (it is read only inside the downscale branch), or either value
    # captured before the change
    assert registry.setting_by_key("tinyhippo_alpha").depends_on == ("tinyhippo_downscale_enabled",)
    assert registry.setting_by_key("tinyhippo_prp_threshold").depends_on == ("tinyhippo_lite_enabled",)
    assert registry.setting_by_key("tinyhippo_downscale_enabled").depends_on == ("tinyhippo_lite_enabled",)
    settings = Settings(
        _env_file=None, NOUS_TINYHIPPO_LITE_ENABLED=True, NOUS_TINYHIPPO_DOWNSCALE_ENABLED=False
    )  # aliased
    me = _sleep(settings)
    consolidate = AsyncMock(return_value=dict(_STATS))
    downscale = AsyncMock(return_value=7)
    with (
        patch("nous.brain.tinyhippo_lite.run_stc_consolidation", consolidate),
        patch("nous.brain.tinyhippo_lite.homeostatic_downscale", downscale),
    ):
        assert await SleepHandler._phase_stc_consolidation(me, {}) is True
        assert consolidate.call_args.args[2] == 3 and downscale.await_count == 0  # the master on, weakening off
        _set(settings, "tinyhippo_prp_threshold", 5)
        _set(settings, "tinyhippo_downscale_enabled", True)
        _set(settings, "tinyhippo_alpha", 0.4)
        stats: dict = {}
        assert await SleepHandler._phase_stc_consolidation(me, stats) is True
        assert consolidate.call_args.args[2] == 5
        assert downscale.call_args.args[2] == 0.4 and stats["f044_downscaled"] == 7
        _set(settings, "tinyhippo_lite_enabled", False)
        consolidate.reset_mock()
        downscale.reset_mock()
        assert await SleepHandler._phase_stc_consolidation(me, {}) is True
        assert consolidate.await_count == 0 and downscale.await_count == 0  # the master off: nothing runs, alpha unused


def test_the_associative_only_flag_does_not_wait_for_the_associative_edges_switch(found):
    # mutant: associative-only tied to spreading_associative_edges_enabled, which "only" overrides
    assert registry.setting_by_key("spreading_associative_edges_only").depends_on == ("spreading_activation_enabled",)
    assert registry.setting_by_key("spreading_associative_edges_enabled").depends_on == (
        "spreading_activation_enabled",
    )


# ---- real readers --------------------------------------------------------------------------------------------------


def test_spreading_activation_reads_its_choice_and_threshold_at_each_call():
    # mutant: spreading_activation_enabled / spreading_activation_density_threshold captured before the call
    settings = Settings(_env_file=None, spreading_activation_enabled="auto", spreading_activation_density_threshold=3.0)
    assert should_use_spreading_activation(settings, 2.0) is False and should_use_spreading_activation(settings, 4.0)
    _set(settings, "spreading_activation_density_threshold", 1.0)
    assert should_use_spreading_activation(settings, 2.0) is True
    _set(settings, "spreading_activation_enabled", "false")
    assert should_use_spreading_activation(settings, 99.0) is False
    _set(settings, "spreading_activation_enabled", "true")
    assert should_use_spreading_activation(settings, 0.0) is True


def test_residual_decay_reads_its_mode_and_rates_at_each_call():
    # mutant: residual_decay_mode / residual_decay_per_turn / residual_power_law_alpha captured at construction
    settings = Settings(_env_file=None, residual_decay_mode="geometric", residual_decay_per_turn=0.5)
    activator = ResidualActivator(settings, MagicMock(), MagicMock())
    assert activator._decay_factor(2) == 0.25
    _set(settings, "residual_decay_per_turn", 0.1)
    assert math.isclose(activator._decay_factor(2), 0.01)
    _set(settings, "residual_decay_mode", "power_law")
    _set(settings, "residual_power_law_alpha", 1.0)
    assert math.isclose(activator._decay_factor(3), 0.25)


def test_entity_profile_use_reads_its_word_at_each_call():
    # mutant: entity_profile_use read once
    settings = Settings(_env_file=None, entity_profile_use="off")
    assert use_mode(settings) == "off"
    _set(settings, "entity_profile_use", "trace")
    assert use_mode(settings) == "trace"
    _set(settings, "entity_profile_use", "on")
    assert use_mode(settings) == "on"


# ---- choices through the store -------------------------------------------------------------------------------------


@pytest.mark.postgres_only
@pytest.mark.parametrize("key", ["spreading_activation_enabled", "profile_identity_dedup_scope", "entity_profile_use"])
async def test_a_word_outside_the_choices_is_400_and_writes_nothing(db, agent_id, cleanup, key):  # noqa: F811
    # mutant: the choices check dropped from setting_problem (any string would be saved, and the readers fall back to
    # off or to the legacy behaviour in silence)
    settings, store = await _store(db, agent_id)
    before = getattr(settings, key)
    for bad in ("sometimes", "", "AUTO", 1, True, None):
        with pytest.raises(AutonomyRefused) as refused:
            await store.set_setting(key, bad, "owner")
        assert refused.value.status == 400 and registry.setting_by_key(key).label in str(refused.value)
    assert getattr(settings, key) == before and await _rows(db, agent_id) == {}
    for word in registry.setting_by_key(key).choices:
        assert store_module.setting_problem(registry.setting_by_key(key), word) is None


def test_the_choices_check_is_what_refuses_an_unknown_word():
    # mutant: a Setting without its choices accepts any str (the control of the previous test)
    row = registry.setting_by_key("entity_profile_use")
    assert store_module.setting_problem(row, "maybe") is not None
    assert store_module.setting_problem(Setting("entity_profile_use", "Show profiles of named things"), "maybe") is None


# ---- the row the screen reads --------------------------------------------------------------------------------------


def test_the_row_names_its_card_group_choices_and_parents():
    # mutant: a field of the row dropped, a parent's state read from the wrong place, or a server switch given a row
    settings = Settings(
        _env_file=None, spreading_activation_enabled="false", query_expansion_enabled=False, heartbeat_enabled=True
    )
    store = AutonomyStore(None, settings)
    row = autonomy_routes.setting_row(store, registry.setting_by_key("spreading_score_depth1_parity"), None)
    assert (row["card"], row["group"], row["advanced"]) == (registry.RECALL, "Spreading activation", True)
    assert row["depends_on"] == [
        {
            "key": "spreading_activation_enabled",
            "env": "NOUS_SPREADING_ACTIVATION_ENABLED",
            "label": "Follow links to related memories",
            "on": False,
            "own": True,
        }
    ]  # a word that says false is off
    server = autonomy_routes.setting_row(store, registry.setting_by_key("query_expansion_max_variants"), None)
    assert server["depends_on"] == [
        {
            "key": "query_expansion_enabled",
            "env": "NOUS_QUERY_EXPANSION_ENABLED",
            "label": "Query expansion",
            "on": False,
            "own": False,
        }
    ]
    choice = autonomy_routes.setting_row(store, registry.setting_by_key("spreading_activation_enabled"), None)
    assert choice["type"] == "choice" and choice["choices"] == ["auto", "true", "false"]
    literal = autonomy_routes.setting_row(store, registry.setting_by_key("residual_decay_mode"), None)
    assert literal["type"] == "choice" and literal["choices"] == ["geometric", "power_law"]
    heartbeat = autonomy_routes.setting_row(store, registry.setting_by_key("heartbeat_tick_interval"), None)
    assert heartbeat["depends_on"][0]["on"] is True and heartbeat["card"] == registry.HEARTBEAT
    plain = autonomy_routes.setting_row(store, registry.setting_by_key("mmr_enabled"), None)
    assert plain["choices"] is None and plain["depends_on"] == []


# ---- more real readers: the adjacency boost, query expansion, residual carry-over ------------------------------------


class _Edge:
    def __init__(self, src, tgt, state):
        self.row = (str(src), str(tgt), 1.0, state)

    def __getitem__(self, i):
        return self.row[i]

    def __len__(self):
        return 4


def _boost_brain(settings: Settings, edges: list, captured: list[str]) -> MagicMock:
    brain = MagicMock()
    brain.agent_id = "a"
    brain.settings = settings

    async def execute(stmt, params):
        captured.append(str(stmt))
        res = MagicMock()
        res.all = MagicMock(return_value=edges)
        return res

    session = MagicMock()
    session.execute = AsyncMock(side_effect=execute)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    brain.db.session = MagicMock(return_value=ctx)
    return brain


async def test_the_adjacency_boost_reads_its_alpha_and_firm_link_keys_at_each_call():
    # mutant: graph_adjacency_boost_exclude_deterministic / tinyhippo_consolidated_boost_* read once, or the factor
    # applied without both switches
    from uuid import uuid4

    a, b, c = (uuid4() for _ in range(3))
    edges = [_Edge(a, b, "consolidated"), _Edge(a, c, "tagged")]  # a: firm + loose, b: firm, c: loose
    settings = Settings(_env_file=None, NOUS_TINYHIPPO_LITE_ENABLED=True)
    sql: list[str] = []
    brain = _boost_brain(settings, edges, sql)

    async def scores(**kw):
        results = [rp.PipelineResult(id=i, type="fact", description="x", score=1.0) for i in (a, b, c)]
        return {r.id: r.score for r in await rp._apply_graph_adjacency_boost(brain, results, **kw)}

    assert (await scores())[a] == pytest.approx(1.15)  # firm links count as any other: degree 2 of max 2
    _set(settings, "tinyhippo_consolidated_boost_factor", 3.0)
    assert (await scores())[a] == pytest.approx(1.15)  # the factor alone does nothing
    _set(settings, "tinyhippo_consolidated_boost_enabled", True)
    assert (await scores())[a] == pytest.approx(1.30)  # degree 3 + 1 of max 2
    _set(settings, "tinyhippo_lite_enabled", False)
    assert (await scores())[a] == pytest.approx(1.15)  # the master off: no boost, as the parent says
    assert (await scores(alpha=0.5))[a] == pytest.approx(1.5)
    assert "extraction_method" not in sql[0]
    _set(settings, "graph_adjacency_boost_exclude_deterministic", True)
    await scores()
    assert "extraction_method" in sql[-1]


async def test_query_expansion_reads_its_gate_and_budget_at_each_call():
    # mutant: query_expansion_min_words / query_expansion_max_per_hour captured at construction
    from nous.heart.query_expansion import QueryExpander

    settings = Settings(_env_file=None, query_expansion_min_words=3, query_expansion_max_per_hour=2)
    expander = QueryExpander(llm=MagicMock(), settings=settings, db=MagicMock(), model="m")
    assert expander._gate_passes("two words") is False and expander._gate_passes("now three words")
    _set(settings, "query_expansion_min_words", 2)
    assert expander._gate_passes("two words") is True
    assert [await expander._budget_consume() for _ in range(3)] == [True, True, False]
    _set(settings, "query_expansion_max_per_hour", 4)
    assert await expander._budget_consume() is True


def test_residual_carry_over_reads_its_boost_weight_at_each_call():
    # mutant: residual_boost_weight captured at construction
    from uuid import uuid4

    settings = Settings(_env_file=None, residual_boost_weight=0.1)
    activator = ResidualActivator(settings, MagicMock(), MagicMock())
    item = SimpleNamespace(id=uuid4(), score=0.5)
    activator.boost_scores([item], {item.id: 1.0})
    assert item.score == pytest.approx(0.6)
    _set(settings, "residual_boost_weight", 0.3)
    activator.boost_scores([item], {item.id: 1.0})
    assert item.score == pytest.approx(0.9)
    _set(settings, "residual_boost_weight", 0.0)
    activator.boost_scores([item], {item.id: 1.0})
    assert item.score == pytest.approx(0.9)


def test_keys_that_other_readers_use_have_no_parent():
    # mutant: a parent put back on a key some reader uses without it (a false "No effect" sentence on the screen):
    # the cross-encoder limits are also read by the sleep-time backfill, the parent-episode cut by the first-turn
    # summary, the profile bounds by the owner's restore of a line, graph_recall_decay by the spreading rows
    for key in (
        "cross_encoder_max_candidates",
        "cross_encoder_text_limit",
        "recall_parent_episode_truncate",
        "entity_profile_max_lines",
        "entity_profile_max_tokens",
        "graph_recall_decay",
    ):
        assert registry.setting_by_key(key).depends_on == (), key
    assert registry.setting_by_key("tinyhippo_consolidated_boost_enabled").depends_on == (
        "tinyhippo_lite_enabled",
        "graph_adjacency_boost_enabled",
    )
