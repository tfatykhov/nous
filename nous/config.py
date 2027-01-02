"""Settings via pydantic-settings with NOUS_ env prefix.

DB connection fields use validation_alias to read from the same unprefixed
env vars (DB_PASSWORD, DB_PORT, etc.) that docker-compose uses, so a single
.env file drives both the container and the Python app.
"""

import json
import logging
import re
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import Field, PrivateAttr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from nous.worker_options import DEFAULT_SETS

# What `run_python` may need past `programmatic_tools_timeout` to stop its script's
# process and the memory calls it had started, before it answers.
PROGRAMMATIC_TOOLS_TIMEOUT_GRACE_SECONDS = 2.0

# recall_deep precision controls (NOUS_RECALL_DEEP_*). The legs are the entry-leg names the F091 trace gives
# recall_deep's rows (graph_expanded covers both spreading activation and the 1-hop fallback); parent_episode is
# the Parent Episode Context fetch in the tool itself. The sections are the formatter's three ranked sections.
RECALL_DEEP_LEGS = (
    "heart_primary", "chunk", "heart_graph", "heart_graph_memory", "brain",
    "graph_expanded", "keyed", "keyed_r2", "exemplar", "parent_episode",
)
RECALL_DEEP_ITEM_TYPES = ("episode", "fact", "procedure", "censor", "decision", "chunk")
RECALL_DEEP_SECTIONS = ("heart", "graph_decisions", "brain_decisions")

MCP_SCHEMA_MIN_CHARS = 8_000
MCP_SCHEMA_MAX_CHARS = 32_000

# NOUS_GITHUB_DEFAULT_REPO: an owner/repo pair, the same charset typed_checks.py accepts for a PR check's repo.
DEFAULT_GITHUB_REPO = "tfatykhov/nous"
_GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")

# NOUS_F099_LINEAGE_WRITE_DIRS: workspace directories no entry may name or lie in. claude-jobs holds runner.sh,
# repos.json and the job directories; each root's lineage writes its own intentions/<root>/ (an entry there would
# give one lineage another's); plugins/ is code a launched job loads.
LINEAGE_WRITE_DIR_RESERVED = frozenset({"claude-jobs", "intentions", "plugins"})
# Plain relative components: no empty, `.`, `..` or hidden one, none starting with `-` (an option to mkdir or cp),
# and nothing the lineage shell's reader refuses or expands (a space, `~`, a glob, a quote, a backslash).
_LINEAGE_WRITE_DIR_ENTRY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")


def lineage_write_dir_entry_problem(entry: object) -> str | None:
    """Why ``entry`` cannot be a NOUS_F099_LINEAGE_WRITE_DIRS directory, or None. A trailing ``/`` is ignored.

    Only the text: ``tool_policy.lineage_write_dirs`` resolves each entry again at every call (a symlink out of the
    workspace, into a reserved directory or onto a file is dropped there)."""
    if not isinstance(entry, str):
        return "not a string"
    if entry.startswith("/"):
        return "an absolute path"
    entry = entry.rstrip("/")
    if not _LINEAGE_WRITE_DIR_ENTRY.fullmatch(entry):
        return "not a plain workspace-relative path (letters, digits, _ . -; no empty, hidden, . or .. component)"
    if entry.split("/")[0] in LINEAGE_WRITE_DIR_RESERVED:
        return f"inside {entry.split('/')[0]}/, which no lineage may write"
    return None


def lineage_write_dir_resolved(workspace_dir: str, entry: object) -> tuple[Path | None, str | None]:
    """``entry`` resolved under ``workspace_dir`` (symlinks followed) as ``(directory, None)``, or ``(None, why)``
    when its text fails ``lineage_write_dir_entry_problem`` or it lands on the workspace itself, outside it, below a
    hidden component, in or around ``claude-jobs``/``intentions``/``plugins``, or on a file. A missing directory is
    kept (a lineage may create it). Checked at load (``Settings``) and again at every call
    (``tool_policy.lineage_write_dirs``), since the filesystem can change in between."""
    problem = lineage_write_dir_entry_problem(entry)
    if problem is not None or not isinstance(entry, str):  # the second only narrows the type: a non-str has a problem
        return None, problem
    try:
        workspace = Path(workspace_dir).resolve()
        d = (workspace / entry.rstrip("/")).resolve()
        if d == workspace or not d.is_relative_to(workspace):
            return None, "it resolves to the workspace itself or outside it"
        if any(p.startswith(".") for p in d.relative_to(workspace).parts):
            return None, "it resolves below a hidden directory"
        if any(
            d.is_relative_to(r) or r.is_relative_to(d)
            for r in ((workspace / n).resolve() for n in LINEAGE_WRITE_DIR_RESERVED)
        ):
            return None, "it resolves into or around claude-jobs, intentions or plugins"
        # Non-strict resolve and exists both hide symlink loops on Python 3.13.
        try:
            mode = d.stat().st_mode
        except FileNotFoundError:
            return d, None
        if not stat.S_ISDIR(mode):
            return None, "it is a file"
    except (OSError, ValueError, RuntimeError):  # an unresolvable name, a symlink loop
        return None, "it cannot be resolved"
    return d, None


AUTO_APPROVAL_ACTOR = "system:auto-approval"


def auto_approval_on(settings: object) -> bool:
    """Read the live owner setting. Missing or unreadable entries default to off."""
    return getattr(settings, "auto_approval_mode", "off") == "on"


def owner_sends_on(settings: object) -> bool:
    """Whether the owner's switch lets background work send to the owner without asking, as it is now. Anything but
    the word ``on`` is off."""
    return getattr(settings, "owner_sends_mode", "off") == "on"


def request_checks_on(settings: object) -> bool:
    """Whether the owner's switch has a proposed call checked that it can run before the owner is asked, as it is now.
    Anything but the word ``on`` is off."""
    return getattr(settings, "request_checks_mode", "off") == "on"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NOUS_",
        env_file=".env",
        # Tolerate env vars beyond what's declared on Settings. Production
        # deployments often carry feature-specific env vars (Google Drive,
        # third-party integrations, scratch experiments) that the in-tree
        # Settings doesn't know about yet. Without this, pydantic's
        # default extra="forbid" makes Settings() raise on first unknown
        # var — turning every prod-current .env into a checkout breakage
        # waiting for a config.py PR. Matches EvalSettings's behavior.
        extra="ignore",
    )

    # DB connection — unprefixed aliases match docker-compose env vars
    db_host: str = Field("localhost", validation_alias="DB_HOST")
    db_port: int = Field(5432, validation_alias="DB_PORT")
    db_user: str = Field("nous", validation_alias="DB_USER")
    db_password: str = Field("nous_dev_password", validation_alias="DB_PASSWORD")
    db_name: str = Field("nous", validation_alias="DB_NAME")

    db_pool_size: int = 10
    db_max_overflow: int = 5
    # A statement that waits longer than this for a lock fails (SQLSTATE 55P03)
    # instead of waiting for ever; 0 = no limit. Only the service's own engine
    # gets it (nous.main), never a script that builds its own Database. Whole
    # seconds: a fraction could round to 0 ms, which Postgres reads as no limit.
    # The upper bound is Postgres's own, 2147483647 ms.
    db_lock_timeout_seconds: int = Field(default=0, ge=0, le=2_147_483)
    # The db_query tool's own database login (nous/api/db_query.py), created by scripts/ops/db_roles.sql with
    # SELECT on the columns of a fixed list of tables. Same host, port and database as the application. An empty
    # password turns the tool off: it is not offered.
    reader_db_user: str = "nous_reader"
    reader_db_password: str = ""
    agent_id: str = "nous-default"
    tool_allowlist: Annotated[frozenset[str], NoDecode] = frozenset()

    @field_validator("tool_allowlist", mode="before")
    @classmethod
    def _tool_names(cls, value):
        if isinstance(value, str):
            if not value.strip():
                return frozenset()
            names = [name.strip() for name in value.split(",")]
            if not all(names):
                raise ValueError("Empty name in NOUS_TOOL_ALLOWLIST")
            return names
        return value

    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    # Audit D2/S7 (2026-06-09): bounded in-process LRU on EmbeddingProvider
    # (entries; 0 disables). Eliminates the 4-7x repeat query embeds per
    # recall and repeat content/template embeds per learn + sleep cycle.
    # Vectors stored packed float32 (~4 B/dim): 1024 x 1536 ~ 6 MB.
    embedding_cache_size: int = Field(default=1024, ge=0)
    log_level: str = "info"

    # Brain settings
    openai_api_key: str = Field("", validation_alias="OPENAI_API_KEY")
    auto_link_threshold: float = Field(
        default=0.85,
        description="How alike two decisions must be (0 to 1) before a new decision is linked to an older one.",
    )
    auto_link_max: int = Field(default=3, description="The most older decisions a new decision is linked to.")
    # A deliberated decision is recorded under a "Plan: <user message>" placeholder and linked on that
    # text; finalize writes the real description later. With this on, an update that changes the
    # description (and re-embeds it) links the decision again on the new text: related_to edges here
    # and the evidence_for / discussed_in edges of DecisionGraphLinker. Add-only: the placeholder's
    # edges stay, and a re-derived edge does not count as LTP reinforcement.
    decision_relink_on_update_enabled: bool = Field(
        default=False,
        description="When a decision's text is rewritten, link it again by its new text. Older links stay.",
    )
    # BR-1: removed `quality_block_threshold` — it had zero readers (decision
    # quality_score is advisory for human review; nothing gates on it). A stale
    # NOUS_QUALITY_BLOCK_THRESHOLD in an operator .env is harmless (extra=ignore).
    # BR-4/6: evaluate the CEL guardrail engine at decision finalize. ADVISORY
    # only (logs + emits guardrail_blocked/warned events + increments activation
    # counts) — the seed guardrails are block-severity and not yet validated
    # (one blocks ALL critical decisions), so enforcement stays a follow-up.
    guardrail_check_enabled: bool = True

    # F058: Confidence calibration scaling. Agent-recorded confidence is
    # systemically ~20% overconfident on Nous prod data (Brier 0.252,
    # gap +19.8% across 401 reviewed decisions). Default 0.7627 was
    # derived empirically; set 1.0 to disable scaling (legacy behavior).
    #
    # RETIRED 2026-09-20 (factor 0.7627 -> 1.0). Refit on n=802 resolved
    # decisions shows the overconfidence regime F058 corrected for has
    # ended, and the static factor now *causes* the error it was built to
    # remove:
    #     raw mean confidence 0.787 | scaled 0.600 | actual outcome rate 0.882
    #     Brier raw 0.098          | Brier scaled 0.167
    # Grid search puts the Brier-optimal factor at 1.10-1.15, but we
    # deliberately stop at 1.0 (pass-through): the 0.882 base rate is an
    # upper bound because batch-sweep self-resolution is plausibly lenient,
    # and a factor >1.0 would compound measurement leniency into genuine
    # overconfidence. 1.0 captures ~90% of the available Brier gain at zero
    # inflation risk. Do not raise above 1.0 without first auditing
    # sweep-resolution leniency.
    confidence_calibration_factor: float = Field(
        1.0, description="Multiplies the confidence of each decision Nous records (1.0 = as stated)."
    )

    # Outcome-based retrieval demotion (2026-07-27). Superseded and noise
    # decisions were outranking the current one in the "## Related Decisions"
    # prompt section (measured: two superseded vacation rows at .931/.908
    # above the current one at .887). Brain._query multiplies each hit's
    # score by its outcome's factor and stable-re-sorts. Demote rather than
    # exclude: 9 of 24 superseded rows have no linked successor, so exclusion
    # can empty the section where demotion still shows a labeled row.
    # `{}` = today's behavior byte-identically (kill switch).
    # JSON env like NOUS_CONTEXT_BUDGET_OVERRIDES; NoDecode for the same
    # empty-string tolerance (ST-1).
    decision_outcome_score_factors: Annotated[dict[str, float], NoDecode] = Field(
        default_factory=lambda: {"superseded": 0.3, "noise": 0.1}
    )

    @field_validator("decision_outcome_score_factors", mode="before")
    @classmethod
    def _parse_decision_outcome_score_factors(cls, v: object) -> object:
        """Decode the JSON env string ourselves so an empty value is tolerated."""
        if v is None:
            return {}
        if isinstance(v, str):
            if not v.strip():
                return {}
            return json.loads(v)
        return v

    @field_validator("decision_outcome_score_factors", mode="after")
    @classmethod
    def _validate_decision_outcome_score_factors(cls, v: dict[str, float]) -> dict[str, float]:
        """Every factor must be in (0, 1] — a demotion, never a promotion.

        A typo of `3` for `0.3` would PROMOTE exactly the rows this feature
        exists to sink, and `0` would silently make demotion an exclusion
        (rejected by design: exclusion can render an empty section).
        """
        for key, val in v.items():
            if not (0.0 < val <= 1.0):
                raise ValueError(
                    f"decision_outcome_score_factors[{key!r}]={val} must be "
                    "in (0, 1] — factors demote, they never promote"
                )
        return v

    # F022 live-linker content guard (post-F058 audit, edge precision
    # report 2026-04-30): empty/short source or target content drove ~30%
    # of NO/WEAK verdicts on `informed_by` and `evidence_for`. Mirrors
    # F054's NOUS_CE_BACKFILL_MIN_DECISION_CHARS=40 but for the live
    # event-bus linker (graph_linker.link_fact_to_decisions /
    # link_fact_to_facts). Set to 0 to disable.
    cross_type_link_min_content_chars: int = Field(
        default=40,
        description=(
            "A new fact shorter than this is not linked when saved, and is not linked to a shorter fact "
            "or decision. 0 links any length."
        ),
    )

    # F058 follow-up (2026-05-01): use tool-use structured output for
    # ConversationCompactor checkpoint summaries. The eval measured 31%
    # silent fact loss with the free-form prompt; structured output
    # forces the model to enumerate facts in an array that can't be
    # paraphrased away. Set to false to revert to the legacy free-form
    # prompt path.
    compaction_structured_facts_enabled: bool = Field(
        default=True,
        description="When older messages are summed up, the facts in them are listed one by one so none is lost.",
    )

    # F059 (2026-05-05): defense-in-depth hallucination guard on compaction
    # output. Extracts entity tokens (emails, IPs, version strings, file
    # paths, named tokens) from the input and the summary, flags entities
    # in the summary that are absent from the input. Warn-only by default
    # so we measure false-positive rate before activating fallback.
    # eval_compaction_fidelity.md showed worst-case substitutions:
    # `marcus.webb@acme.com` → `david.park@acmecorp.com` (authoritative-
    # looking but fabricated). This guard catches that pattern.
    compaction_hallucination_guard_enabled: bool = True
    compaction_hallucination_max_suspect_count: int = 2
    # Fall back to truncation when suspect count exceeds the threshold.
    # Default off — gather false-positive baseline from logs first.
    compaction_hallucination_fallback_enabled: bool = False
    # Persist every fire (any non-empty suspect list, threshold or not)
    # to nous_system.events for retrospective TP/FP audit. Without this,
    # Docker log rotation drops evidence we'd need to decide whether to
    # flip `_fallback_enabled`. Mirrors F026 persistence pattern.
    compaction_hallucination_persist_enabled: bool = True

    # F026 decision persistence — log every action-gate verdict and claim-
    # verification outcome to nous_system.events so a retrospective accuracy
    # eval can run against actual production behavior. Fire-and-forget via
    # asyncio.create_task to avoid latency on the gate path.
    f026_persistence_enabled: bool = True

    # Anti-hallucination (F016 Phase 0)
    anti_hallucination_prompt: bool = True

    # F025 prep: hybrid search vector weight (keyword_weight = 1 - vector_weight)
    vector_weight: float = Field(
        default=0.7,
        description="Share of the meaning-based search in each search result; the word search gets the rest.",
    )
    rrf_k: int = Field(  # RRF smoothing constant (F025)
        default=60,
        description="How evenly the meaning-based and word searches are blended: higher evens out their top results.",
    )
    # F053 (2026-05-03): orphan-edge sleep cleanup.
    # F031 MERGE / F027 cluster_consolidation deactivate facts but the
    # `brain.graph_edges` rows incident to those facts remain. Spreading
    # activation walks edges only (no `active` filter) so it wastes hops
    # on dead nodes. New sleep phase prunes edges where either endpoint is
    # an inactive node, bounded per cycle to avoid long exclusive locks.
    dead_edge_pruning_enabled: bool = Field(
        default=True,
        description="During sleep, remove the links that point at facts or memories no longer in use.",
    )
    dead_edge_pruning_max_per_cycle: int = Field(
        default=1000,
        description="The most links to retired memories removed in one sleep.",
    )
    # Graph fixes 2026-12-13 (Codex GRAPH-FIXES-DESIGN-REVIEW). The guard: spreading (seeds, each hop, the fan count)
    # and the untyped one-hop window only cross facts and procedures that are active rows of this agent. Off: today.
    graph_skip_inactive_walk_enabled: bool = Field(
        default=False,
        description="Links are never followed through retired facts or procedures.",
    )
    # Retention: the dead-edge prune keeps fact-to-fact contradicts and happened_before links to retired facts. Only
    # in effect while graph_skip_inactive_walk_enabled is on (retention implies the guard, so a rollback of the guard
    # alone brings the prune back). Off: today.
    graph_prune_keep_history_enabled: bool = Field(
        default=False,
        description=(
            "Sleep keeps conflict and time-order links between facts when one is retired, but only while "
            "'Never walk through retired memories' is on."
        ),
    )

    # F054 (2026-05-03): keyword channel toggle.
    # F051 channel-isolation eval (90 nous_prod + 20 longmemeval qrels) showed
    # vector_only ties default RRF byte-for-byte on longmemeval and -0.2% on
    # nous_prod; keyword_only collapses (MRR 0.07/0.35). Operators with
    # vector-dominant corpora can flip this off to save one FTS query per
    # recall. Default True preserves current behavior; eval corpora don't
    # represent jargon-heavy ingestion (codenames, IDs, rare terms).
    #
    # Caveat: when False, _rrf_merge sees an empty keyword list, so every
    # candidate's RRF score = vector_weight/(k + v_rank) + (1-vector_weight)/
    # (k + penalty_rank). The keyword half of the score is uniformly suppressed
    # rather than absent, which can shift absolute scores and interact with
    # downstream relevance_floor / staleness_penalty consumers. Order is
    # preserved; absolute thresholds may need tuning if you flip this off.
    hybrid_search_keyword_enabled: bool = True

    # A4 Step 2 (2026-10-16, lands DARK): any-word keyword fallback.
    # The keyword leg uses plainto_tsquery, which ANDs every lexeme, so a query
    # of ~50 words matches almost nothing. When on, a hybrid_search call that
    # opted in (``any_word_fallback=True``), has an embedding, and is not
    # ``require_keyword_hit`` appends rows matching ANY of the query's 8 rarest
    # lexemes after the all-words rows, capped so that a fallback row's keyword
    # term never falls below the absent-from-the-list penalty (see
    # ``_fallback_slots``). Read live from the environment by
    # ``nous.heart.search._resolver_settings`` (like NOUS_RRF_K), so eval probes
    # must publish it per arm.
    hybrid_keyword_or_fallback_enabled: bool = False

    # F017: Relevance floor
    relevance_floor_enabled: bool = Field(
        True, description="Stop adding memories to the context after a sharp drop in relevance score."
    )

    # F038-2.1: Procedure score floor (embedding mode only)
    procedure_score_floor: float = Field(
        0.40,
        description="Lowest score a skill needs to be shown when skills are matched by meaning. It is also the lowest match for a strategy card.",
    )

    # Reasoning Maps L1: strategy card distillation (off by default)
    strategy_cards_enabled: bool = False
    # Reasoning Maps L1: let strategy cards reach a prompt. Off = no card is put into
    # any prompt section, whatever strategy_cards_enabled is (distillation alone only
    # accumulates cards).
    strategy_cards_retrieval_enabled: bool = Field(
        False,
        description="Let strategy cards reach the prompt. Off, no card is shown, even if cards are being written.",
    )
    # Reasoning Maps L1: max strategy cards per turn when retrieval is on, on top of
    # (never instead of) the how-to procedure slots. 0 = none; 1 = ReasoningBank default.
    strategy_cards_max_per_turn: int = Field(
        default=1, ge=0,
        description="Most strategy cards in one turn's prompt, on top of the skills shown. 0 shows none.",
    )

    # F079 catalog-first procedure delivery (progressive disclosure, à la Claude Code):
    #   BREADTH — a static `## Procedure Catalog` listing active procedure names+descs
    #     (proc_catalog_enabled). Renders stable fields only (no activation/effectiveness),
    #     so it is byte-identical BETWEEN procedure CRUD events → cached on the static tier.
    #     NOTE: it is NOT immutable — a learned/edited/retired procedure changes the bytes
    #     and busts the static block (identity+safety+catalog share one breakpoint) on the
    #     next turn. Acceptable: procedure CRUD (sleep learning) is rare vs turns, and sleep
    #     fires at session-end/idle when the cache is already cold; it re-caches immediately.
    #   DEPTH — the full untruncated body loaded on demand via get_procedure(<name>) when
    #     the agent SELECTS one from the catalog.
    # Default ON (catalog-first is the intended delivery mode). With the catalog rendered,
    # the duplicating Track-B embedding slots are auto-suppressed and Critic picks become a
    # slim pointer (option C), so proc_passive_injection_enabled below can stay True (it is
    # the safety-net that re-enables Track B only if the catalog query fails).
    # **PROD DEPLOY GATE:** do NOT ship this ON to prod until skill-path dedup lands — the
    # catalog faithfully lists duplicate procedures (51/62 audit). Pin
    # NOUS_PROC_CATALOG_ENABLED=false in the prod env until then.
    proc_catalog_enabled: bool = Field(  # render the static breadth catalog (catalog-first)
        True, description="List the known skills by name in each turn's context."
    )
    proc_catalog_max: int = Field(
        default=100, ge=1, le=500,
        description="Most skills listed in the skill list.",
    )  # safety cap on catalog row count
    proc_catalog_desc_chars: int = Field(
        default=120, ge=20, le=500,
        description="Longest description of one skill in the skill list; a longer one is cut.",
    )  # per-row desc truncation
    proc_catalog_max_chars: int = Field(
        default=8000, ge=500, le=40000,
        description="Longest the whole skill list may be, in characters.",
    )  # hard total-size cap (>= header + 1 row)
    proc_awareness_cue: bool = Field(
        False,
        description="With the skill list off, still remind Nous that it has skills it can look up.",
    )  # cue-only fallback (instruction, no list) when catalog off
    # When False, the passive embedding-similarity (Track B) procedure slots are skipped —
    # those duplicate the recall_deep cosine path. Critic-recommended skills (Track A) are
    # NOT gated by this flag (no pull equivalent). Unified mode = this flag OFF +
    # proc_catalog_enabled ON (breadth via catalog, depth via get_procedure).
    proc_passive_injection_enabled: bool = Field(
        True,
        description="Add the skills that match the request without being asked. Off, skills are found through the skill list and the lookup tool.",
    )

    # F080 §14.7: procedure selection ladder (graph K-line -> critic -> cosine).
    # The every-turn "Recommended Procedures" section preloads the BODY of the
    # query-relevant procedure (no get_procedure round-trip). Validated 2026-06-08
    # on the prod snapshot: with the cosine leg it reaches 14/14 coverage at 1.64/2
    # judged relevance (graph alone was sparse at 6/14). Default ON; set false to
    # restore the passive name-pointer injection.
    proc_selection_graph_primary: bool = Field(
        True,
        description="Pick the skill to show by its links first, then by meaning. Off, skills are only named.",
    )
    # Per-item char cap for a preloaded procedure body in the Recommended section.
    # Sized to fit a real (full-fidelity) skill body; oversized skills are capped
    # with a pointer to get_procedure for the untruncated full body. The total is
    # still bounded by the per-frame procedure budget (build() accumulates).
    proc_recommended_body_max_chars: int = Field(
        2500, description="Longest text of a recommended skill shown in the context; a longer one is cut."
    )
    # Graph K-line fan-out: procedure neighbors pulled per recalled seed.
    proc_graph_neighbors_per_seed: int = Field(
        3,
        description="Linked skills pulled in for each remembered result when skills are picked by links.",
    )

    # F017: Diminishing returns cutoff (used by adaptive relevance filter)
    relevance_drop_ratio: float = Field(
        0.5, description="A memory scoring below this share of the one before it ends the list."
    )

    # Adaptive relevance filter: per-type min/max result overrides (JSON dicts)
    # e.g. NOUS_RELEVANCE_MIN_RESULTS='{"fact": 2, "decision": 1}'
    relevance_min_results: dict[str, int] = Field(default_factory=dict)
    relevance_max_results: dict[str, int] = Field(default_factory=dict)

    # Pre-turn fact render depth (2026-07-13 plan). Defaults preserve the
    # legacy hardcoded 200-char cap byte-for-byte. NOTE: max_chars is read
    # inside _format_facts, so raising it also affects the User Profile
    # section (shared formatter) — intended.
    fact_format_max_chars: int = Field(
        default=200,
        ge=50,
        description="Per-fact char cap in pre-turn context rendering (_format_facts). Was hardcoded 200.",
    )
    fact_format_full_top_n: int = Field(
        default=0,
        ge=0,
        description="Render the top-N facts in the Relevant Facts section untruncated (0 = all capped).",
    )
    # User Profile identity dedup scope (2026-07-23 plan). "line" = directional
    # per-line coverage at _IDENTITY_LINE_COVERAGE_THRESHOLD (a fact is suppressed
    # only when ONE identity line covers >=75% of its meaningful words — fixes the
    # P1 over-suppression where blob-level overlap hid every post-initiation
    # preference/person/rule fact). "blob" = legacy whole-identity text_overlap
    # at 0.6 (kill-switch). Unknown values fall back to "blob" (fail-safe:
    # a typo degrades to today's behavior, never to no-dedup).
    profile_identity_dedup_scope: str = Field(
        default="line",
        description="User Profile vs identity dedup: 'line' (per-line coverage, default) or 'blob' (legacy whole-blob overlap).",
    )
    profile_fact_limit: int = Field(
        default=20,
        ge=1,
        description="Max preference/person/rule facts fetched for the Tier-1 User Profile section. Was hardcoded 20.",
    )
    # Dark flag (2026-07-23 plan): prod runs NOUS_RECENCY_RESOLVER_ENABLED=true,
    # so the Tier-1 recency pass must NOT piggyback on that flag or it goes live
    # on deploy. Effective activation requires BOTH this AND recency_resolver_enabled.
    profile_recency_enabled: bool = Field(
        default=False,
        description="Apply the pre-turn recency resolver (_resolve_recency) + demotion sort to Tier-1 User Profile facts. Requires recency_resolver_enabled too.",
    )
    # 2026-07-24 pollution fix: reflection lessons are lessons, not user profile
    # data — 1,148 conf-1.0 reflection facts (category "rule") filled all 20
    # profile slots. Applied at SQL level inside list_by_category (a Python
    # post-filter would let excluded rows consume the LIMIT), NULL-safe
    # (NULL-source legacy facts always kept), and category-scoped: only RULE
    # facts from these sources are excluded — a genuine sleep-reflected
    # preference/person fact stays (Tier-1 is its only pre-turn channel).
    profile_exclude_sources: list[str] = Field(
        default_factory=lambda: ["reflection", "sleep_reflection"],
        description="Sources whose RULE facts are excluded from the Tier-1 User Profile section (SQL-level, NULL-source facts always kept, preference/person facts from these sources are kept). Empty list disables.",
    )
    # Profile core/intent split (2026-07-24 plan). Both land dark. The User
    # Profile section, when profile_core_enabled, renders a curated always-on
    # CORE (facts tagged PROFILE_CORE_TAG) plus a probation window of recently
    # learned untagged tier-1 facts (so a new universal fact appears
    # immediately and ages out unless the owner tags it). Zero tagged + zero
    # probation falls back to legacy top-N (no fresh-agent cliff). Flag off is
    # byte-identical legacy.
    profile_core_enabled: bool = Field(
        default=False,
        description="Render the User Profile section as curated core (PROFILE_CORE_TAG) + probation window instead of legacy top-N. Land dark.",
    )
    profile_core_limit: int = Field(
        default=12,
        ge=1,
        description="Max facts in the curated User Profile core (tagged + probation, tagged first).",
    )
    profile_core_probation_days: int = Field(
        default=14,
        ge=0,
        description="Untagged tier-1 facts learned within this many days join the core as probation (0 disables probation).",
    )
    later_news_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description=(
            "At night Nous finds notes that relied on something that changed. When one comes up in chat, "
            "Nous also sees the news. Watch only records what would be added without changing answers."
        ),
    )
    night_question_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description=(
            "After sleep Nous may ask about one outdated note. Most days it asks nothing. Watch only saves a preview "
            "in Memory. Needs later news on or watching and the goals time zone set on the server."
        ),
    )
    shelf_life_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description=(
            'Nous estimates once how long each note holds. “May have changed” prompts a check on older notes, '
            'never rules or preferences. Watch only records which notes qualify without changing answers.'
        ),
    )
    dreaming_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description="Watch only measures which notes could help. On also includes those notes in chat.",
    )
    wide_choice_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description=(
            "Requires Dreaming. Watch only compares without delaying the answer. "
            "On takes about 3 seconds longer before the answer and costs more than today's choice."
        ),
    )
    wide_choice_notes: Literal["100", "200"] = Field(
        default="200", description="How many notes the wider choice can consider. The answer still gets at most ten.",
    )
    wide_choice_model: str = Field(
        default="claude-sonnet-5-6",
        description="Choose once at low effort. If the model is disconnected, use the usual picker for this turn.",
    )
    forgotten_notes_mode: Literal["off", "shadow", "on"] = Field(
        default="off",
        description="Requires Dreaming. Watch only compares a second selection. On includes notes retired for disuse.",
    )
    dream_max_calls_per_day: int = Field(
        default=60, ge=0, le=60, description="Maximum batches sent to the dream model in any rolling 24 hours."
    )
    dream_model: str = Field(
        default="ChatGPT/gpt-6.3-astra",
        description="Use medium effort during sleep and skip dreaming if this model is unavailable.",
    )
    more_facts_mode: Literal["off", "shadow", "on"] = Field(
        default="shadow",
        description=(
            "Watch only records which extra facts would fit a turn. On also shows them, including profile facts "
            "that match only part of the question."
        ),
    )
    # Session Profile intent leg (Task 2, land dark). A per-turn hybrid-search
    # leg restricted to tier-1 categories, surfacing domain facts (trading,
    # sailing, project conventions) only when the turn is about that domain —
    # the ~327 tier-1 facts the always-on core never shows and Tier-3 search
    # excludes. Rendered as its own `dynamic` section (never cached), so
    # per-session variation is cache-free.
    profile_intent_leg_enabled: bool = Field(
        default=False,
        description="Enable the Session Profile intent leg (tier-1 domain facts selected by turn intent). Land dark.",
    )
    profile_intent_leg_limit: int = Field(
        default=5,
        ge=1,
        description="Max facts fetched by the Session Profile intent leg.",
    )
    profile_intent_leg_budget: int = Field(
        default=300,
        ge=0,
        description="Token budget for the Session Profile intent leg section (line-aware truncation).",
    )
    # Absolute RRF-score floor for the Session Profile leg (applied before the adaptive relevance filter, which pads
    # to a >=3 minimum). 0.7 excludes vector-only nearest-neighbor noise (single-leg rank-1 tops out ~0.69 at default
    # weights) while keeping dual-leg domain matches (~0.98). 0 disables the gate.
    profile_intent_leg_min_score: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="Profile facts scoring under this are not added to fit the request; 0 adds every candidate.",
    )
    # Bounded profile card (2026-11-03 spec). A sleep phase rewrites a short card of durable profile lines from the
    # tier-1 facts, each line citing its source facts. The writer and the reader land dark and separately: the
    # owner inspects GET /profile-card before the reader renders it.
    profile_card_writer_enabled: bool = Field(
        default=False,
        description="Run the profile card sleep phase and allow POST /profile-card/rebuild. Land dark.",
    )
    profile_card_enabled: bool = Field(
        default=False,
        description=(
            "Render the profile card's live lines as the User Profile section, in place of the profile facts "
            "(falls back to them when no line cites an active fact). Land dark."
        ),
    )
    profile_card_max_tokens: int = Field(
        default=400,
        ge=1,
        description="Size bound of the profile card in tokens (characters / 4); whole lines are dropped to fit.",
    )
    profile_card_max_entries: int = Field(
        default=25,
        ge=1,
        description="Most lines the profile card keeps.",
    )
    profile_card_source_limit: int = Field(
        default=80,
        ge=1,
        description="Tier-1 facts the card writer reads, by confidence then recency; profile_core facts come on top.",
    )
    profile_card_episodes: int = Field(
        default=5,
        ge=0,
        description="Recent closed episode summaries the card writer sees, for currency only (0 shows none).",
    )
    # Per-entity profiles (F119). The last sleep phase writes a short dated profile of each entity key with enough
    # active facts; the owner reads them on GET /entity-profiles. A turn gets them only with entity_profile_use on.
    entity_profile_writer_enabled: bool = Field(
        default=True,
        description=(
            "Run the entity profile sleep phase and allow POST /entity-profiles/rebuild (on by default; false "
            "switches both off). Profiles are readable on GET /entity-profiles and reach a turn only with "
            "NOUS_ENTITY_PROFILE_USE."
        ),
    )
    entity_profile_min_facts: int = Field(
        default=10,
        ge=1,
        description="Active, unsuperseded facts an entity key needs before the sleep phase writes its profile.",
    )
    entity_profile_max_profiles: int = Field(
        default=150,
        ge=1,
        description="Most entity keys the sleep phase considers, those with the most active facts first.",
    )
    # Most model calls made for entity profiles in any 24 hours, by the sleep phase and the owner's rebuild alike. An
    # entity written with a call is not written again for 24 hours, so the rows written in the last 24 hours are the
    # calls made; the limit has no exception.
    entity_profile_max_calls_per_day: int = Field(
        default=40,
        ge=1,
        description="The most model calls for profiles in any 24 hours, by sleep and your rebuilds together.",
    )
    entity_profile_max_lines: int = Field(
        default=8,
        ge=1,
        description="Most lines one entity profile keeps.",
    )
    entity_profile_max_tokens: int = Field(
        default=300,
        ge=1,
        description=(
            "Size bound of one entity profile in tokens (characters / 4) as rendered, heading and dates included; "
            "whole lines are dropped from the end to fit."
        ),
    )
    entity_profile_source_limit: int = Field(
        default=40,
        ge=1,
        description="The newest active facts of an entity key the profile writer reads.",
    )
    entity_profile_owner_keys: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Comma list of entity keys that name the owner. With user and assistant they get no profile and no "
            "model call (the profile card covers the owner). Normalised as entity keys are. Empty: only user and "
            "assistant."
        ),
    )

    # F119 PR 3: whether an interactive or MCP turn whose message names a profiled entity gets its profile: off, trace
    # (everything but the section; what would have been shown is recorded on the turn) or on. Read on every turn; any
    # other value is off, with one warning.
    entity_profile_use: str = Field(
        default="off",
        description="Whether a message naming a profiled thing gets its profile: off, trace (only recorded) or on.",
    )

    @field_validator("entity_profile_owner_keys", mode="before")
    @classmethod
    def _split_entity_profile_owner_keys(cls, v: object) -> object:
        """Split the env string ourselves (NoDecode) into its stripped, non-empty entries."""
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    fact_pin_top_k: int = Field(
        default=0,
        ge=0,
        description=(
            "Pin the top-K post-recency-resolve fact search hits into pre-turn "
            "context, bypassing diversity/dedup/relevance demotion (0 = off). "
            "Facts tagged superseded by the recency resolver are never pinned. "
            "Remedy for the counterfactual-fact injection miss (2026-07-13 plan)."
        ),
    )
    # Annotate pre-turn injected facts that supersede an earlier fact: 'tag' = generic [current — supersedes an earlier
    # belief] marker; 'named' = quotes the superseded content (anchoring risk — A/B before prod); 'off' = byte-identical
    # legacy rendering.
    supersession_lineage_mode: Literal["off", "tag", "named"] = Field(
        default="off",
        description=(
            "How a fact that replaced an older one is marked in the prompt: not at all, with a short tag, or quoting "
            "the older fact."
        ),
    )
    recall_backstop_enabled: bool = Field(
        default=False,
        description=(
            "When pre-turn fact retrieval yields ZERO surviving facts, inject a "
            "system-prompt instruction to call recall_deep before answering "
            "memory questions. Deterministic trigger (empty set), no score thresholds."
        ),
    )
    # R2.4: render facts whose stored value contradicts common world knowledge (overrides_prior=true) with an explicit
    # trust marker in pre-turn context. Evidence: 12/12 MAB flip-failures were parametric fallbacks; the inoculation
    # must sit AT the fact, not in a generic instruction.
    override_prior_marking_enabled: bool = Field(
        default=False,
        description="Mark facts that go against common knowledge, so Nous trusts the saved fact over what it assumes.",
    )
    # K-13: end the line of a fact the agent wrote itself with [inferred] (sleep_reflection, reflection) or [merged]
    # (cluster_consolidation, contradiction_resolution), in recall_deep and the pre-turn context (User Profile and the
    # intent leg included). Model-facing, so it is A/B-gated. Off: the rendered text is byte-identical. Independent of
    # the flag, facts now carry their source, so the pre-turn relevance filter's pre_prune_extraction exemption
    # (FILTER_EXEMPT_SOURCES), dead until K-13, keeps such a fact past the gap cut.
    fact_source_marker_enabled: bool = Field(
        default=False,
        description="Facts Nous wrote itself end with a marker saying so (inferred or merged).",
    )

    # 064 R1: enumerative extraction (land-dark)
    # R1: extract atomic facts from raw transcript chunks when the density heuristic classifies the episode as
    # enumerable. Modal — enumerable episodes route fact storage through the enumerative leg INSTEAD of the
    # candidate/summary leg (summary candidates in the profile categories person/preference/rule are still stored);
    # narrative episodes and background sessions (DAG, subtask, heartbeat, continuation, job reports) keep the current
    # path unchanged. Requires background LLM.
    extraction_enumerative_enabled: bool = Field(
        default=False,
        description="Read list-like conversations line by line and keep each item as its own fact.",
    )
    # Share of lines outside Assistant turns that are list items, key: value lines or short statements above which a
    # transcript is enumerable (conservative default).
    enumerative_density_threshold: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description=(
            "Share (0 to 1) of list lines, key: value lines or short statements that makes a conversation list-like."
        ),
    )
    # R1.3 cap on enumerative facts per episode; 0 = unlimited. Truncation logs WARNING (never silent).
    enumerative_max_facts_per_episode: int = Field(
        default=1000,
        ge=0,
        description="The most facts kept from one list-like conversation.",
    )
    # Hard bound on extraction LLM calls per episode (one per chunk); 0 = unlimited. Truncation logs WARNING.
    enumerative_max_chunks_per_episode: int = Field(
        default=200,
        ge=0,
        description="The most pieces of one list-like conversation read by the model.",
    )
    # Hourly in-process cap on enumerative extraction LLM calls (mirrors *_max_per_hour pattern); 0 disables.
    enumerative_extraction_max_per_hour: int = Field(
        default=1000,
        ge=0,
        description="The most model calls per hour that read list-like conversations.",
    )
    # Density mode selection: 'heuristic' (no LLM) or 'off' (never enumerable). 'llm' reserved for v2.
    enumerative_classifier: Literal["heuristic", "off"] = Field(
        default="heuristic",
        description="How a list-like conversation is found: by counting its lines, or never.",
    )
    # Min-content floor for source='enumerative_extractor' facts (atomic statements are often <30 chars).
    enumerative_min_content_chars: int = Field(
        default=15,
        ge=0,
        description="The shortest fact, in characters, kept from a list-like conversation.",
    )

    # 064 R2: store-time supersession resolution (land-dark)
    # R2.1: resolve same-(subject_key, attribute_key) conflicts at write time via the F027 classifier + policy.
    supersession_key_resolution_enabled: bool = Field(
        default=False,
        description=(
            "When a new fact gives another value for the same detail of the same thing, settle which one holds when it"
            " is saved."
        ),
    )
    # R2.2 winner rule: 'ordinal' (higher source_ordinal wins, same-episode only; falls back to recency) or 'recency'
    # (later learned_at wins). 'authority' reserved.
    supersession_policy: Literal["ordinal", "recency"] = Field(
        default="ordinal",
        description=(
            "Which fact wins a conflict: the one stated later in the same conversation, or the one learned last."
        ),
    )
    # RC-3: max same-key active candidates examined per insert (newest first).
    supersession_key_candidates_cap: int = Field(
        default=8,
        ge=1,
        description="The most older facts about the same detail compared with each new fact.",
    )
    fact_replacement_mode: Literal["off", "shadow", "on"] = Field(
        default="shadow",
        description=(
            "Watch only records which older facts a new fact would replace, even with different wording. "
            "On also retires those facts."
        ),
    )
    # Separate hourly counters for existing checks and replacement batches. Zero disables the cap.
    supersession_classifier_max_per_hour: int = Field(
        default=500,
        ge=0,
        description="The hourly limit applies separately to existing fact checks and to replacement batches.",
    )
    # R2.1 sleep sweep: max same-key conflict pairs processed per cycle (resumable by construction).
    supersession_sweep_max_pairs: int = Field(
        default=25,
        ge=0,
        description="The most conflicting pairs of facts settled in one sleep cycle.",
    )
    # Gate-1 D2 kill-switch: same-(subject_key, attribute_key) pairs with differing values route to conflict resolution
    # instead of dedup-drop. Default ON (correctness fix).
    same_slot_conflict_routing_enabled: bool = Field(
        default=True,
        description=(
            "Two facts that give different values for one detail are judged as a conflict, not dropped as duplicates."
        ),
    )
    # R3.1 (F085): max entity-key index rows per fact (subject key always included).
    entity_keys_max_per_fact: int = Field(
        default=8,
        ge=1,
        description="The most search keys (names of people and things) stored for one fact.",
    )
    # R3.1 (F085): stop-policy floor - normalized entity keys shorter than this are not indexed (applies to subject keys
    # too).
    entity_key_min_chars: int = Field(
        default=3,
        ge=1,
        description="Search keys shorter than this many characters are not stored.",
    )
    keyed_fact_leg_enabled: bool = Field(
        default=False,
        description="R3.3 (F085) master switch: exact entity-key retrieval leg in run_recall_pipeline. Land-dark.",
    )
    keyed_fact_leg_k: int = Field(
        default=8,
        ge=1,
        description="R3.3: bounded allotment - max keyed facts merged per query.",
    )
    # R3.3: score band ceiling for keyed hits (RRF [0,1] scale, below the direct-hit head). CALIBRATION NOTE (N8,
    # 2026-08-02): 0.55 is mid-range on the [0,1] SCALE but roughly the 10th percentile of the observed DISTRIBUTION
    # (n=2,834 primary rows: min 0.4700, p10 0.5200, median 0.7824). Sorted insertion places a row where its score
    # puts it, so this band lands keyed hits near rank 41-53 — below every fixed-k eval cutoff in use, which is why
    # prior nulls on this leg are unverified rather than settled (see N7). This is now a DELIBERATE below-the-read-
    # zone choice for a land-dark leg, not a scale/distribution unit mismatch. Raise toward the median (~0.78) only as
    # an explicit ranking decision backed by an A/B, not as a bug fix.
    keyed_fact_leg_score: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        description=(
            "The highest score a fact found by name can get; lower puts it further down. "
            "0.55 is about the 10th percentile of scores seen, so these facts land low on purpose."
        ),
    )
    keyed_fact_leg_rounds: int = Field(
        default=1,
        ge=1,
        le=2,
        description="R3v2: keyed-leg retrieval rounds. 1 = v1 behavior (byte-identical); 2 enables the bounded iterative round (multi-hop composition). Land-dark.",
    )
    keyed_fact_leg_k2: int = Field(
        default=8,
        ge=1,
        description="R3v2: round-2 allotment - max round-2 keyed facts merged per query.",
    )
    keyed_fact_leg_r2_max_keys: int = Field(
        default=32,
        ge=1,
        description="R3v2 fan-out guard: max round-2 keys examined (truncation is counted, never silent).",
    )
    keyed_fact_leg_r2_max_candidates: int = Field(
        default=256,
        ge=1,
        description="R3v2 fan-out guard: hard cap on round-2 candidates fetched before ranking (the p90-587 lesson).",
    )
    # Recall quality B (2026-12-12): round 1 orders matched facts by their rarest matched key (fewest active facts of
    # this agent carrying it), then matched-key count, then recency; and when the request also matched a key carried
    # by at most keyed_fact_leg_common_key_limit active facts, keys above that limit are left out of the fetch. A
    # request whose keys are all common (a lookup of one person) keeps them. Off: today's SQL, unchanged.
    keyed_fact_leg_rare_first_enabled: bool = Field(
        default=False,
        description="Facts found by a rare name come first, and very common names give way to rarer ones.",
    )
    keyed_fact_leg_common_key_limit: int = Field(
        default=25,
        ge=1,
        description=(
            "A name on more active facts than this is left out of the named-fact search when the request "
            "also names something rarer."
        ),
    )

    # --- F086 ICL exemplar mode ---
    # F086 write-path master switch: parse-only exemplar extraction of `utterance\nlabel: N` streams into
    # individually-embedded facts (source='exemplar_extractor'). Zero LLM.
    exemplar_extraction_enabled: bool = Field(
        default=False,
        description=(
            "Text made of lines of a request followed by a label is stored as separate examples, with "
            "no model call."
        ),
    )
    # F086 exemplar_density score at/above which a transcript routes to exemplar extraction (checked before R1).
    exemplar_density_threshold: float = Field(
        default=0.8,
        ge=0.0,
        le=1.0,
        description="How closely a text must follow the request-and-label pattern to be stored as examples.",
    )
    # F086 cap on exemplar facts stored per episode; truncation logs WARNING (never silent).
    exemplar_max_per_episode: int = Field(
        default=5000,
        ge=1,
        description="The most examples stored from one conversation; the rest are skipped and a warning is logged.",
    )
    # F086: exemplar labels and utterances can be shorter than ordinary facts.
    exemplar_min_content_chars: int = Field(
        default=5,
        ge=0,
        description="Examples shorter than this many characters are not stored; 0 keeps every one.",
    )
    # F086 read-path master switch: exemplar retrieval leg in run_recall_pipeline (land-dark).
    exemplar_mode_enabled: bool = Field(
        default=False,
        description="Searches that look like a sorting question also pull in stored labelled examples.",
    )
    # F086 max exemplars fetched/injected per query.
    exemplar_top_k: int = Field(
        default=25,
        ge=1,
        description="The most stored examples added to one search.",
    )
    # F086 score-band ceiling for exemplar hits (below the RRF direct-hit head; per-rank decay 0.005). CALIBRATION
    # NOTE (N8, 2026-08-02): this constant was copied from keyed_fact_leg_score — see that field for the distribution
    # measurement. 0.55 is ~p10 of the observed RRF distribution, so exemplar hits land below every fixed-k eval
    # cutoff in use and prior nulls on this leg are unverified. Deliberate for a land-dark leg; changing it is a
    # ranking decision needing an A/B.
    exemplar_leg_score: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        description=(
            "The highest score a stored example can get; lower puts it further down. "
            "0.55 is about the 10th percentile of scores seen, so examples land low on purpose."
        ),
    )
    # F086 cosine floor -- exemplars below this similarity are not merged (bounds false-trigger displacement, gate 2).
    exemplar_min_similarity: float = Field(
        default=0.30,
        ge=0.0,
        le=1.0,
        description="Examples less alike than this to the request are left out.",
    )
    # F086 trigger gate: queries longer than this many words are not classification-shaped.
    exemplar_max_query_words: int = Field(
        default=64,
        ge=1,
        description="Requests longer than this many words are not treated as sorting questions.",
    )

    # F017: Budget scaling
    budget_scale_enabled: bool = Field(
        True,
        description="Scale the prompt's section sizes to the model's context window.",
    )

    # Context budget overrides — JSON dict applied on top of per-frame defaults
    # e.g. NOUS_CONTEXT_BUDGET_OVERRIDES='{"total": 12000, "decisions": 3000}'
    # Audit ST-1 (2026-06-09): NoDecode + the before-validator below tolerate an
    # empty/whitespace env value. docker-compose passes
    # `NOUS_CONTEXT_BUDGET_OVERRIDES=${...:-}` (empty string) on a fresh install
    # with no host .env; pydantic-settings' default complex-field decoder calls
    # json.loads("") and raises SettingsError, crash-looping the container at
    # boot. NoDecode hands the raw string to our validator instead so "" -> {}.
    context_budget_overrides: Annotated[dict[str, int], NoDecode] = Field(default_factory=dict)

    @field_validator("context_budget_overrides", mode="before")
    @classmethod
    def _parse_context_budget_overrides(cls, v: object) -> object:
        """Decode the JSON env string ourselves so an empty value is tolerated."""
        if v is None:
            return {}
        if isinstance(v, str):
            if not v.strip():
                return {}
            return json.loads(v)
        return v

    @field_validator("context_budget_overrides", mode="after")
    @classmethod
    def _reject_negative_budget_overrides(cls, v: dict[str, int]) -> dict[str, int]:
        """AS-7: reject negative budget values — they silently underflow the
        context budget rather than failing loudly."""
        for key, val in v.items():
            if val < 0:
                raise ValueError(f"context_budget_overrides[{key!r}]={val} must be >= 0")
        return v

    # What the pre-turn decision, fact, episode and Session Profile legs search
    # with. "bag" is the keyword bag of IntentClassifier.classify. "conditional"
    # is the input itself when it is at most context_query_short_chars long,
    # and otherwise the task part of the prompt (intent.extract_query). The
    # procedure ladder searches the raw input in both modes. Conditional mode
    # also skips retrieval only for an empty or acknowledgement input, not for
    # any input without a keyword.
    context_query_mode: Literal["bag", "conditional"] = "bag"
    context_query_short_chars: int = Field(
        default=300, ge=1,
        description="In the conditional query mode, the longest request searched as it is, and the cap on a rewritten search.",
    )
    # Conditional mode only: skip the memory legs of a build whose query equals
    # the query the same session last searched with, less than
    # context_skip_unchanged_ttl_seconds ago, as a short input skips them.
    # Memories learned in between are not retrieved until the TTL passes.
    context_skip_unchanged_query: bool = False
    context_skip_unchanged_ttl_seconds: int = Field(
        default=600, ge=0,
        description="How long a search of a request keeps Nous from searching the same request again in the session. 0 never skips.",
    )
    # E-17: the episode leg's diversity stage keys on an episode's first tag and keeps
    # 2 per key. Chat episodes carry no tags, so all of them share the "unknown" key and
    # at most 2 reach the relevance filter. This caps that untagged bucket alone (0 = no
    # cap); tagged buckets keep 2, and decisions and facts are unchanged. 2 = as before.
    context_episode_untagged_diversity_cap: int = Field(
        default=2, ge=0, description="Most past conversations without a tag shown in one turn (0 = no cap)."
    )

    @field_validator("effort", mode="before")
    @classmethod
    def _normalize_effort_alias(cls, v: object) -> object:
        """Map the human alias `extra` to the real Claude API tier `xhigh`.

        The API has no `extra` effort value; operators reaching for
        "extra high" set NOUS_EFFORT=extra. Resolve it here so the rest of
        the code (and the API payload) only ever sees a valid tier.
        """
        if isinstance(v, str) and v.strip().lower() == "extra":
            return "xhigh"
        return v

    # F017: Staleness penalty
    staleness_penalty_enabled: bool = Field(True, description="Rank older facts lower than newer ones.")
    staleness_half_life_days: int = Field(30, description="Age in days at which a fact's rank counts half.")

    # Sleep-cycle stale_scan phase: deactivate facts that are old AND
    # never recalled. Prior filter (active=true AND superseded_by IS NOT NULL
    # AND confidence < 0.5) was structurally impossible — the supersede flow
    # already deactivates at the same time, and prod confidence distribution
    # never goes below 0.7. New filter targets the actual stale-fact pattern.
    # 180, not 60: at 60 days the scan retired notes that were still useful.
    stale_scan_age_days: int = Field(
        180, ge=1, description="Days without use after which sleep retires a note. Retired notes are kept, not deleted."
    )
    # Categories excluded from stale_scan. `rule` represents explicit user
    # directives that may be infrequently exercised but still in force —
    # deactivating them on recall stats alone is unsafe. `person` and
    # `preference` join it: the tier-1 profile channel renders all three
    # every turn (TIER1_FACT_CATEGORIES) through a path that never stamps
    # last_recalled_at, so the scan would deactivate still-true user facts.
    stale_scan_excluded_categories: list[str] = Field(default_factory=lambda: ["rule", "person", "preference"])

    # Sleep-cycle cluster_consolidation phase (F027): merge near-duplicate
    # facts under the same subject into one. Prior code picked top-5 clusters
    # by size, but prod has accumulating subjects like `lesson_learned`
    # (164 facts) and `Tim` (36 facts) at the top — the LLM correctly
    # refuses to merge those, leaving the 11 actually-mergeable small
    # clusters (3-5 facts each) untouched.
    # Cap cluster size so accumulating subjects are skipped and small
    # mergeable clusters get a chance.
    cluster_consolidation_min_facts: int = Field(
        default=3,
        description="During sleep, groups of facts about one subject with at least this many may be merged.",
    )
    cluster_consolidation_max_facts: int = Field(
        default=10,
        description="Groups of facts about one subject with more than this many are left as they are.",
    )
    # F027 refusal memory. A cluster the merge LLM refused (should_merge=false) is skipped by cluster selection for
    # this many days unless its member count changed, so refused clusters stop holding the five selection slots every
    # cycle. Read from the f027_cluster_merge llm_refused events. Shorter than contradiction_recheck_cooldown_days,
    # which covers aborted merges: a refusal is an LLM judgment that may differ on a later run, an abort follows from
    # the stored facts. 0 disables it.
    cluster_refusal_ttl_days: int = Field(
        default=7,
        ge=0,
        description=(
            "Days a group of facts the model refused to merge is skipped, unless its number of facts "
            "changes. At 0, refused groups are asked again every sleep and can crowd out real merges."
        ),
    )

    # F057 (2026-05-04): episode re-linker — periodic backfill of F022
    # episode-graph edges for episodes the live linker missed. Investigation
    # of nous-default prod (2026-05-04) found 99/102 active episodes were
    # graph orphans (97% rate); 94 of those are stuck-open sessions that
    # never received `episode_ended` (so episode_summarizer + F022 linker
    # never fired). Of the 99 orphans, 27 have facts referencing them via
    # source_episode_id — those should have linked; the rest need semantic
    # episode↔episode (handled separately by F040).
    # The re-linker queries live (open, or closed but not deleted) episodes
    # older than min_age_hours that miss a link to one of their active facts,
    # or have no edge at all and a decision to link, and calls
    # graph_linker.link_episode_deterministic; only the linker's outputs change.
    episode_relink_enabled: bool = Field(
        default=True,
        description=(
            "In each sleep cycle, link older conversations to the facts and decisions they were never linked to."
        ),
    )
    # skip recent — live linker handles
    episode_relink_min_age_hours: int = Field(
        default=24,
        description="Conversations younger than this many hours are left to the live linker.",
    )
    episode_relink_max_per_cycle: int = Field(
        default=30,
        description="The most conversations linked again in one sleep cycle.",
    )

    # F060 (2026-05-05): abandoned-episode recovery — sleep-cycle phase that
    # finds active episodes with NULL structured_summary AND last activity >
    # min_age_hours, then invokes EpisodeSummarizer.summarize_episode to
    # populate the missing summary. Closes the gap that F058 was patching at
    # the densifier layer. Requires the F025 P3-C transcript column (rows
    # without a persisted transcript can't be summarized retroactively).
    # A recovered episode is then closed with outcome='partial' once its
    # session has no working-memory activity inside min_age_hours. Keep
    # working_memory_ttl_hours >= abandoned_recovery_min_age_hours: a
    # working-memory row removed by the TTL sweep reads as an idle session.
    abandoned_recovery_enabled: bool = Field(
        default=True,
        description="In each sleep cycle, summarize conversations that were left without a summary.",
    )
    abandoned_recovery_min_age_hours: int = Field(
        default=24,
        description="Hours without activity before a conversation counts as left.",
    )
    abandoned_recovery_max_per_cycle: int = Field(
        default=50,
        description="The most left conversations summarized in one sleep cycle.",
    )
    # Minimum transcript length to bother summarizing — short transcripts
    # produce low-quality summaries (per F051.5 summarize_episode skip).
    abandoned_recovery_min_transcript_chars: int = Field(
        default=50,
        description="Transcripts shorter than this many characters are not summarized. Below 50 it counts as 50.",
    )

    # F060.1 (2026-05-05): fallback to plain `summary` when `transcript` is
    # missing. Prod audit found 0/103 stuck-open episodes had transcripts
    # but 93/103 had a plain summary (~77 chars avg). The plain summary is
    # usually just the user's first message — degraded input vs a full
    # transcript, but produces a usable structured_summary (title, topics)
    # and is strictly better than leaving the row stuck forever.
    abandoned_recovery_summary_fallback_enabled: bool = Field(
        default=True,
        description="Summarize from the short summary when a left conversation has no transcript.",
    )
    abandoned_recovery_min_summary_chars: int = Field(
        default=20,
        description="A short summary shorter than this many characters is not used. Below 50 it counts as 50.",
    )

    # F060.2 (2026-05-05): mark truly unrecoverable episodes as abandoned.
    # An episode with NULL structured_summary AND no usable transcript AND
    # no usable plain summary is data-empty — no path can recover it.
    # Marking active=false + outcome='abandoned' removes them from search
    # and stops the recovery loop from re-querying them every cycle.
    # Separate age threshold (days, not hours) so we give recovery enough
    # cycles to attempt before giving up.
    abandoned_recovery_mark_abandoned_enabled: bool = Field(
        default=True,
        description="Retire left conversations that have nothing to summarize, so they leave search.",
    )
    abandoned_recovery_mark_age_days: int = Field(
        default=7,
        description="Days before a left conversation with nothing to summarize is retired.",
    )
    abandoned_recovery_mark_max_per_cycle: int = Field(
        default=200,
        description="The most left conversations closed or retired in one sleep cycle.",
    )

    # F025 P2-C: Transcript truncation limit for episode summarization
    transcript_max_chars: int = Field(
        16000, description="Size in characters of each piece of a conversation that is summarized."
    )

    # ── Memory fidelity caps (2026-07-02 non-configurable-constants scan) ──
    # Lossless-capture model: capture-side caps are SANITY BOUNDS (paste-bomb
    # protection), never fidelity rations — episodes.transcript keeps raw text
    # for re-derivation. Processing cost is bounded at its own seams:
    # episode_summary_max_chunks (LLM call count) and
    # episode_chunk_max_per_episode (F067 embedding volume). Destructive and
    # admission gates keep their prior literals.
    # SANITY per-message bound when capturing User:/Assistant: lines into the episode transcript (layer.py capture seam
    # — sole source for stored transcript, summary, facts, F067 chunks). Was hardcoded 500. Tune cost via
    # episode_summary_max_chunks / episode_chunk_max_per_episode, not this.
    transcript_message_max_chars: int = Field(
        default=8000,
        ge=50,
        description="The longest message, in characters, kept in a conversation's transcript.",
    )
    # SANITY bound on the end-of-session reflection stored as episodes.lessons_learned. Was hardcoded 500.
    episode_lessons_max_chars: int = Field(
        default=8000,
        ge=50,
        description="The longest reflection, in characters, kept at the end of a conversation.",
    )
    episode_summary_max_chunks: int = Field(
        default=4,
        ge=0,
        description="Max transcript chunks (each <= transcript_max_chars) summarized per episode — bounds summarizer LLM call count. Selection is head+tail (first N-1 + final chunk); dropped chunks are logged and remain raw in episodes.transcript. 0 = unlimited (pre-2026-07-02 behavior).",
    )
    # F067: max chunks embedded into heart.episode_chunks per episode — bounds embedding volume. Tail beyond the cap
    # stays raw in episodes.transcript. 0 = unlimited (pre-2026-07-02 behavior).
    episode_chunk_max_per_episode: int = Field(
        default=100,
        ge=0,
        description="The most pieces of one conversation stored for search. The rest stays in the transcript. 0 means "
        "no limit.",
    )
    # Chars of the first user message used as the episode's seed summary. Was hardcoded 200.
    episode_seed_summary_chars: int = Field(
        default=500,
        ge=50,
        description="How much of the first message, in characters, is kept as the conversation's first summary.",
    )
    # Min combined user+assistant chars for a single-turn no-tool session to keep its episode (below = soft-deleted as
    # trivial).
    episode_min_content_length: int = Field(
        default=200,
        ge=0,
        description="A one-turn conversation with no tools and fewer characters than this is not kept.",
    )
    # F039: chars of the user message and AI response shown to the correction-extraction LLM. Was hardcoded 1000.
    correction_input_max_chars: int = Field(
        default=2000,
        ge=100,
        description="How much of the owner's message and Nous's answer, in characters, is read to find a correction.",
    )
    # F039: output budget for correction extraction. Raised from hardcoded 512 (F031 bug class: truncated JSON silently
    # drops the correction).
    correction_max_tokens: int = Field(
        default=1024,
        ge=256,
        description="The longest reply, in tokens, of the model that finds a correction.",
    )
    # F039: min length of an extracted principle before it is stored as a fact (below = silently dropped). Was hardcoded
    # 30, which dropped terse corrections like 'Always use uv, not pip.' (24 chars).
    correction_min_principle_chars: int = Field(
        default=20,
        ge=0,
        description="A lesson from a correction shorter than this many characters is not kept.",
    )
    # Override for the episode-summarization LLM max_tokens. 0 = auto (3000 when coverage/open-threads prompts are on,
    # else 1500).
    episode_summary_max_tokens: int = Field(
        default=0,
        ge=0,
        description=(
            "The longest summary reply, in tokens. 0 is automatic: the switches that ask for more get more. A small "
            "cap can cut a summary off."
        ),
    )
    # Pre-compaction fact extraction: total chars of the doomed-message snapshot shown to the LLM (head-truncated). Was
    # hardcoded 12000; fires once per compaction, under-capture is permanent loss.
    knowledge_extractor_max_chars: int = Field(
        default=24000,
        ge=1000,
        description="How much of the older messages, in characters, is read for facts before they are compacted.",
    )
    # Per-episode summary chars fed to the sleep reflection LLM. Was hardcoded 200 (~28% of a typical summary).
    sleep_reflection_summary_chars: int = Field(
        default=500,
        ge=50,
        description="How much of each conversation's summary the sleep reflection reads.",
    )
    # Sleep reflection reads only episodes that started within this many hours, and its prompt names the window. Fewer
    # than 2 such episodes skips the LLM call. Before this, it read the last 10 episodes of any age while the prompt
    # said 'past 24 hours'.
    sleep_reflection_hours: int = Field(
        default=24,
        ge=1,
        description="During sleep, Nous reflects on up to ten of the newest conversations from this many past hours.",
    )
    # Per-fact chars shown to the contradiction-resolution LLM (verdicts are destructive: SUPERSEDE/REMOVE/MERGE). Was
    # hardcoded 500; 1000 matches the call's max_tokens.
    sleep_contradiction_fact_chars: int = Field(
        default=1000,
        ge=100,
        description="How much of each fact the model sees when it settles two facts that conflict.",
    )
    # F038-1.2 hard floor: facts shorter than this are rejected before dedup/admission on every write path.
    fact_min_content_chars: int = Field(
        default=15,
        ge=0,
        description="Facts shorter than this many characters are not kept. 0 keeps every fact.",
    )
    # Same-subject supersession cosine gate in _supersede_same_subject (deactivates the old fact). Sibling of
    # fact_native_cosine_threshold.
    fact_supersession_threshold: float = Field(
        default=0.80,
        ge=0.0,
        le=1.0,
        description="How alike (0 to 1) a new fact about the same subject must be to replace the older one.",
    )
    # Recency window for graph-link candidates (fact→decision evidence_for at learn time; decision→fact/episode at
    # record time). Was hardcoded 30; 60 doubles coverage with bounded candidate growth (evidence_for precision 0.70,
    # 2026-06-13 audit). 0 = no time cutoff.
    graph_link_candidate_window_days: int = Field(
        default=60,
        ge=0,
        description=(
            "A new fact is linked only to decisions, and a new decision only to facts and conversations, "
            "from this many past days. 0 has no limit."
        ),
    )

    # F025 P2-D: Fact extractor dedup threshold (raised from 0.85)
    # Leg 1 (hybrid-search RRF pre-check) at fact_extractor.py:243-248
    fact_dedup_threshold: float = Field(
        default=0.92,
        description="How alike (0 to 1) an extracted fact must be to a saved one to count as a duplicate.",
    )

    # F056 #377: Leg 2 (native cosine in Heart.learn) at facts.py:683-691.
    # Was hardcoded 0.95; now env-tunable so the dedup eval (and operators)
    # can sweep both legs. F056 PR #2 smoke showed 0.95 misses ALL paraphrases —
    # text-embedding-3-small cosine on semantic paraphrases sits ~0.85-0.93.
    # Default kept 0.95 for backwards-compat.
    fact_native_cosine_threshold: float = Field(
        default=0.95,
        description="How alike in meaning (0 to 1) a new fact must be to a saved one to count as a duplicate.",
    )

    # F377: Leg-1 dedup tiebreaker. When a fact's hybrid-search (RRF) pre-check
    # flags it as a duplicate, a same-vs-distinct Haiku classifier confirms the
    # verdict before skipping the write. Fixes RRF over-dedup on high-lexical-
    # overlap semantic opposites ("MRR -5%" vs "MRR +5%") that threshold tuning
    # cannot separate (sweep 0.92/0.95/0.97 = byte-identical). Fires only on the
    # RRF-dup path, fails open (None/error -> dedup as before). Reuses
    # contradiction_model. Default OFF (land dark; flip after the dedup eval).
    fact_dedup_tiebreaker_enabled: bool = Field(
        default=False,
        description=(
            "Before an extracted fact is dropped as a duplicate, a model checks that the two really say the same."
        ),
    )

    # 1a (2026-06-13 audit): the in-band contradiction classifier now fires for
    # every dedup hit in [native_cosine_threshold, 0.95) — at the prod 0.80
    # threshold that includes [0.80, 0.85), previously blind-confirmed. Cap the
    # resulting Haiku calls per hour (advisory in-process counter); on exhaustion
    # the band falls open to confirm (today's behaviour). 0 disables the cap.
    fact_band_classification_max_per_hour: int = Field(
        default=1000,
        description="The most model checks per hour of facts that are nearly but not quite duplicates.",
    )

    # Runtime
    host: str = "0.0.0.0"
    port: int = 8000
    anthropic_api_key: str = Field("", validation_alias="ANTHROPIC_API_KEY")
    # Dual auth: auth_token (Bearer) takes precedence over api_key (x-api-key)
    anthropic_auth_token: str = Field("", validation_alias="ANTHROPIC_AUTH_TOKEN")

    # Agent identity
    agent_name: str = "Nous"
    # Set by whoever deploys (NOUS_BUILD_COMMIT, NOUS_BUILD_TIME), empty when unknown. Shown on the About screen only,
    # and only when a value has the shape of a commit hash or a timestamp with a timezone.
    build_commit: str = ""
    build_time: str = ""
    identity_prompt: str = (
        "You are Nous, a cognitive AI agent that learns from experience. "
        "You record decisions with reasoning (record_decision), extract and store facts (learn_fact), "
        "search all memory types (recall_deep), and create guardrails (create_censor). "
        "Be concise, honest, and thoughtful. When you make a choice, record it. "
        "When you learn something new, store it as a fact."
    )

    # Event Bus
    event_bus_enabled: bool = True
    episode_summary_enabled: bool = True
    fact_extraction_enabled: bool = True
    sleep_enabled: bool = True
    decision_review_enabled: bool = True
    # Seconds between periodic decision review sweeps (default: 1 hour)
    decision_sweep_interval: int = Field(
        default=3600,
        description="Seconds between the regular reviews of past decisions.",
    )
    # 2026-07-28: populate brain.decisions.session_id from the record_decision tool path (RecordInput.session_id has
    # always existed; the tool never passed it, so 718 of 1005 prod rows are NULL). Default OFF because turning it on
    # changes a WRITE path: session-scoped decisions enter DeliberationProtocol._is_duplicate's pool
    # (deliberation.py:245-260) for the first time, where a match silently drops the deliberation decision at DEBUG
    # level (deliberation.py:106-110). With this off, every session_id-keyed join stays as empty as it is today.
    decision_session_id_enabled: bool = Field(
        default=False,
        description="Record which conversation each decision was made in, so it can be found by conversation.",
    )
    # F118 outside judge (nous/judge/): a decision the agent resolved as success, partial or failure is judged later,
    # in a background queue, from its record and the tool calls that were run; the verdict is stored beside the
    # agent's own grade in nous_system.judge_verdicts and changes nothing else. off: nothing is built. An empty model
    # is NOUS_BACKGROUND_MODEL; Models page choices override this default. The limit counts each judge's model calls per
    # UTC day (0: none).
    # With NOUS_OUTSIDE_JUDGE_SECOND=jev (and the mode shadow), a second judge, TypeSafe's Jev model, grades the same
    # decisions beside the built-in one, each writing its own rows under its own daily limit: the same record is also
    # sent to api.typesafe.ai, with TYPESAFE_API_KEY, to the model NOUS_OUTSIDE_JUDGE_JEV_MODEL (a versioned id).
    outside_judge_mode: Literal["off", "shadow"] = "off"
    outside_judge_model: str = ""
    outside_judge_daily_calls: int = Field(default=100, ge=0, le=5000)
    outside_judge_second: Literal["", "jev"] = ""
    typesafe_api_key: str = Field("", validation_alias="TYPESAFE_API_KEY")
    outside_judge_jev_model: str = "jev-1.14.0"
    # F118 PR 3: the second judge's settings on the dashboard (its switch, model, daily limit and API key, stored in
    # nous_system.judge_second_settings, the key sealed with NOUS_MCP_CLIENT_KEY_FILE's key). Off: the table is never
    # read and the three settings above decide, as before. On, with the mode shadow: a stored value applies over the
    # server's, each change at once, and the daily limit is never above NOUS_OUTSIDE_JUDGE_DAILY_CALLS.
    outside_judge_settings_enabled: bool = False
    # F118 task reports: with this on and the mode shadow, the report of a background task that finished as completed
    # is judged too, by the first judge only, from the calls the task ran (nous_system.judge_verdicts, subject_kind
    # task_report; reports use at most half the daily limit), and the first judge runs an hourly sweep that queues
    # what a restart lost and decisions graded by the owner, the review route or a fixed signal, at most five a pass
    # and none past half its daily limit; a second judge, when one runs, runs the same sweep over decisions at its own
    # limit. Off: neither.
    outside_judge_reports_enabled: bool = False
    # Whether that sweep also takes decisions graded by a continuation's own lineage (reviewer f099). Read on each pass.
    outside_judge_lineage_grades_enabled: bool = Field(
        True,
        description="Let the outside judge also check the grades follow-up tasks get from their own record.",
    )
    temporal_context_enabled: bool = Field(
        True,
        description="Tell the model today's date and time in each turn's context.",
    )  # 008.6
    github_token: str = Field(
        default="",
        validation_alias="GITHUB_TOKEN",
    )
    # The repository a DAG's pr wait reads when its wait_for names none, and a lineage's bash gets as GH_REPO. An
    # owner/repo pair; anything else falls back to the default with a WARNING, never a boot failure.
    github_default_repo: str = DEFAULT_GITHUB_REPO

    @field_validator("github_default_repo", mode="before")
    @classmethod
    def _check_github_default_repo(cls, v: object) -> str:
        repo = v.strip() if isinstance(v, str) else ""
        if _GITHUB_REPO.fullmatch(repo) and not any(part in (".", "..") for part in repo.split("/")):
            return repo
        logging.getLogger(__name__).warning(
            "NOUS_GITHUB_DEFAULT_REPO %r is not an owner/repo pair; using %s", v, DEFAULT_GITHUB_REPO
        )
        return DEFAULT_GITHUB_REPO

    background_model: str = Field(
        default="claude-sonnet-4-6",
        validation_alias="NOUS_BACKGROUND_MODEL",
    )
    session_idle_timeout: int = Field(
        default=1800,
        validation_alias="NOUS_SESSION_TIMEOUT",
        description=(
            "Seconds without a message after which Nous ends a conversation and keeps it as an episode. Telegram "
            "starts a new one after 30 minutes whatever this is."
        ),
    )
    sleep_timeout: int = Field(
        default=7200,
        validation_alias="NOUS_SLEEP_TIMEOUT",
        description="Seconds without any activity before Nous goes to sleep and tidies its memory.",
    )
    sleep_check_interval: int = Field(
        default=60,
        validation_alias="NOUS_SLEEP_CHECK_INTERVAL",
        description="Seconds between checks of whether Nous has been idle long enough to go to sleep.",
    )

    # MCP
    mcp_enabled: bool = True
    # F112 MCP client: the agent uses tools of external MCP servers (mcp__<server>__<tool>). Off: nothing of
    # nous.mcp_client is imported and no such tool is registered. Servers and tools are rows of
    # nous_system.mcp_servers / mcp_server_tools, written by the owner's /integrations/mcp routes or on the host by
    # `python -m nous.mcp_client.seed`.
    mcp_client_enabled: bool = False
    # One MCP tool result, flattened to text, is cut to this many characters (with a note saying so).
    mcp_client_max_result_chars: int = Field(default=20000, ge=1)
    mcp_client_tools_per_server: int = Field(
        default=60,
        ge=1,
        le=200,
        description=(
            "Tools in use on one server, in name order. More tools can use more tokens on each model call."
        ),
    )
    mcp_client_schema_max_chars: int = Field(
        default=20_000,
        ge=MCP_SCHEMA_MIN_CHARS,
        le=MCP_SCHEMA_MAX_CHARS,
        description=(
            "Nous sends the full description on each call that offers the tool, "
            "so longer descriptions use more tokens unless the model loads them on demand."
        ),
    )
    # Comma list of host names the client's address guard lets reach a private, loopback or link-local address.
    # An http server address is taken only for a host in this list (to it nothing is encrypted).
    mcp_client_allow_private_hosts: str = ""
    # Optional ceiling, set on the host: entries name=host[:port];tool|tool separated by commas. Empty: no ceiling,
    # every allowed tool of an enabled server registers. Set: a stored tool registers only when its server's name is
    # pinned here, the stored URL's host (and port, when it names one) is the pinned one and the tool's own name is in
    # the pin's list (a value that pins nothing valid registers nothing). The pin does not cover the URL's path, the
    # descriptions and schemas stored for pinned tools, or code the agent runs in this process.
    mcp_client_pinned_servers: str = ""
    # Optional ceiling, set on the host: comma list of server names. Empty: a server row's background switch alone
    # decides whether background work may use its tools. Set: background use also needs the server listed here.
    mcp_client_background_servers: str = ""
    # One HTTP response body from an MCP server is read up to this many bytes; past it the call fails.
    mcp_client_max_response_bytes: int = Field(default=2_000_000, ge=1)
    # F112 PR 2a: the hex SHA-256 of the secret the owner's proxy adds as X-Nous-Proxy-Secret to the requests it has
    # authenticated. The /integrations/mcp routes require that header; unset (or not a SHA-256 digest), they answer
    # 503. A LAN control only: code running in this process can call the routes or write the rows itself.
    mcp_client_ui_secret_sha256: str = ""
    # F112 PR 2c: the path of the file holding the key that encrypts the MCP servers' stored credentials (32 random
    # bytes, base64 on one line), kept on the host outside the repository and away from the database's backups.
    # Empty or unusable: no credential can be stored, and a server with a stored one is skipped.
    mcp_client_key_file: str = ""
    _model_providers: Any = PrivateAttr(default=None)
    _browser_owner: bool = PrivateAttr(default=False)
    action_gating_timeout_seconds: float = Field(default=5, gt=0, le=600)
    # F112: the public https address of Nous's client ID metadata document (its client id at an OAuth provider that
    # takes one, used before dynamic registration). Nous serves the document at
    # /integrations/mcp/oauth/client-metadata.json; a provider fetches it with no credential, so that exact path
    # must be reachable from the internet with no sign-in (or the document is hosted elsewhere and named here).
    # Empty or not such an address: no document is used, and sign-in registers dynamically as before.
    mcp_client_id_metadata_url: str = ""

    # LLM
    model: str = "claude-sonnet-4-6"
    max_tokens: int = 4096

    # Extended thinking
    thinking_mode: Literal["off", "adaptive", "manual"] = "off"
    thinking_budget: int = 10000  # budget_tokens for manual mode (min 1024)
    # Claude API effort tiers (output_config.effort). `xhigh` was added in
    # Opus 4.7 (between high and max) and is the recommended tier for coding /
    # agentic work on Opus 4.7/4.8. `extra` is not a real API value — it's a
    # human-facing alias for "extra high" that we normalize to `xhigh` below
    # so an operator's NOUS_EFFORT=extra loads instead of crashing startup.
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"

    # Context window override (0 = auto-detect from model name)
    context_window: int = Field(default=0, validation_alias="NOUS_CONTEXT_WINDOW")

    # API backend: "sdk" (official anthropic SDK) or "httpx" (direct httpx calls)
    api_backend: str = "sdk"

    # Direct API settings
    max_turns: int = 10  # Max tool use iterations per turn
    api_base_url: str = "https://api.anthropic.com"
    api_timeout_connect: int = 10  # seconds
    api_timeout_read: int = Field(
        default=120, description="Seconds a call waits for more of the model's reply before it fails."
    )

    # F048: Background streaming aggregation (Mechanism B)
    api_background_streaming_enabled: bool = Field(
        default=True,
        description="Background calls get the model's reply as a stream, so a long reply keeps the connection.",
    )
    api_background_timeout_read: int = Field(
        default=600, description="Seconds a background call waits for more of a streamed reply before it fails."
    )

    # F048: TCP keep-alive on httpx transports (Mechanism A)
    api_socket_keepalive_enabled: bool = True
    api_socket_keepalive_idle: int = 30  # seconds before first keep-alive probe
    api_socket_keepalive_interval: int = 10  # seconds between probes
    api_socket_keepalive_count: int = 3  # failed probes before RST

    workspace_dir: str = "/tmp/nous-workspace"

    # 011.2 / F024 — Inbound multimodal attachments
    attachments_enabled: bool = True  # master switch (on by default; requires a vision-capable NOUS_MODEL)
    attachments_dir: str = ""  # empty => computed as f"{workspace_dir}/attachments"
    attachments_max_per_message: int = Field(default=5, description="The most files read from one message.")
    # save originals to disk + record fact reference
    attachments_persist: bool = Field(
        default=True,
        description="Keep the original files sent to Nous on disk, with a fact that points to each.",
    )
    # chunk text/code bodies into episode_chunks
    attachments_ingest_text_files: bool = Field(
        default=True,
        description="Store the text of text and code files sent to Nous for search.",
    )
    # extract + chunk-ingest PDF text for recall
    attachments_ingest_pdfs: bool = Field(
        default=True,
        description="Store the text of PDF files sent to Nous for search.",
    )
    attachments_pdf_transcription_model: str = "claude-haiku-5-5"  # scanned-PDF fallback
    # output cap for the fallback transcription
    attachments_pdf_max_transcription_tokens: int = Field(
        default=8000,
        description="The longest reply, in tokens, when a model reads a scanned PDF.",
    )
    attachments_default_prompt: str = "What can you tell me about this?"

    # Web tools
    brave_search_api_key: str = Field("", validation_alias="BRAVE_SEARCH_API_KEY")
    web_search_daily_limit: int = 100  # Max web searches per day
    # F069 (2026-05-26): bumped from 10000 -> 50000 so an arxiv paper /
    # long doc page is not silently truncated to 1-2 sections. Hard ceiling
    # in _web_fetch raised to 200000 in lockstep so callers can pass an
    # explicit max_chars=200000 when they intend to ingest a full document
    # (e.g. before calling ingest_document). Pure dialogue web_fetch calls
    # are still soft-trimmed downstream by tool_soft_trim_chars.
    web_fetch_max_chars: int = Field(
        default=50000, description="Characters of a fetched page Nous keeps when the call asks for no other amount."
    )
    # F103: flag-only prompt-injection + secret screen over web_fetch results and the
    # browser_task summary (nous/api/injection_screen.py). off = no screen; flag = log a
    # WARNING and emit an injection_screen_flagged event; the content is never changed.
    injection_screen_mode: Literal["off", "flag"] = "flag"
    # Outside-content tagging (PR 2, shadow): off = nothing recorded, events unchanged; shadow = record
    # per session which tools brought in outside content (at dispatch), carry the list on the
    # session_ended / conversation_compacting / episode_summarized events, and log what the fact
    # extractors would tag. Nothing stored or shown changes. "on" behaves like shadow until PR 3.
    outside_content_tagging_mode: Literal["off", "shadow", "on"] = "off"
    tavily_api_key: str = Field("", validation_alias="TAVILY_API_KEY")
    exa_api_key: str = Field("", validation_alias="EXA_API_KEY")
    search_provider: str = "auto"  # auto, tavily, exa, brave

    # Tool execution
    tool_timeout: int = Field(
        default=120, validation_alias="NOUS_TOOL_TIMEOUT"
    )  # Max seconds for any single tool execution
    keepalive_interval: int = Field(
        default=10, validation_alias="NOUS_KEEPALIVE_INTERVAL"
    )  # Seconds between keepalive events during tool execution
    sse_ping_interval: int = Field(
        default=15,
        validation_alias="NOUS_SSE_PING_INTERVAL",
        description=(
            "Seconds between the pings a streamed reply sends while it is quiet, to keep it open. An open companion "
            "stream keeps the old value until it reconnects."
        ),
    )  # Seconds between SSE comment-line pings on /chat/stream — keeps
    # the socket alive during stalls in pre_turn, compaction, or any
    # other non-streaming phase of stream_chat. Comment lines (`:`) are
    # ignored by spec-compliant SSE clients but reset their read timer.

    # Event-loop watchdog (2026-09-26 wedge: the loop sat blocked on a leaked
    # lock for 2.5 h while the container reported `unhealthy` and nothing acted
    # on it). If the loop stops turning for this long, every thread's stack is
    # written to stderr and the process exits, so the restart policy recovers.
    event_loop_watchdog_enabled: bool = True
    event_loop_watchdog_timeout_seconds: int = Field(
        default=120,
        ge=30,
        description=(
            "Seconds the event loop may go without turning before the watchdog "
            "dumps all thread stacks and exits. Floor 30 s so a legitimately "
            "slow tick cannot kill a healthy process."
        ),
    )

    # SmartCompress (F020 Phase 1)
    smart_compress_enabled: bool = Field(
        default=True,
        description=(
            "Long repetitive tool output is cut to its most telling lines when it arrives; the full output of a tool "
            "that cannot be rerun is cached."
        ),
    )
    # 8000, not 500: in 72 h of prod bash results, those under 2 KB saved 19.6 K chars in all (87 of 113 by dedup
    # alone) and those of 2-5 KB saved 92 K, while every cut costs a re-read; 10-20 KB results saved 613 K.
    smart_compress_min_chars: int = Field(default=8000, description="Tool output shorter than this is never shortened.")
    smart_compress_max_k: int = Field(
        default=50,
        description="Most lines or items kept from one shortened output, besides error lines, which are always kept.",
    )
    smart_compress_elbow_threshold: float = Field(
        default=0.3,
        description="A drop in line score larger than this ends the kept lines early; higher keeps more lines.",
    )
    smart_compress_exempt_tools: list[str] = Field(
        default=["recall_deep", "recall_recent", "read_file", "dag_manage", "db_query"],
        description=(
            "Tools whose output SmartCompress must pass through untouched. "
            "SmartCompress ranks by ORIGINAL POSITION (30% head + 15% tail) and "
            "by `_score_line`, a heuristic that scores a line on whether it "
            "contains a digit, a URL, a file path or an error word — it never "
            "reads the retrieval score. Applied to memory recall that is the "
            "curated output of RRF + relevance floors + MMR + CE rerank + graph "
            "scoring, that is a second and much cruder ranker overriding a "
            "careful one. Measured on 25 prod-shaped blocks built from real prod "
            "content: `is_crushable` fires 25/25 (via the uniqueness ratio on "
            "all 25, via the error regex on 22), blocks are cut 225 -> 75 lines, "
            "and graph/spreading rows survive at 43.1% against 92.0% for top-10 "
            "heart rows — a 7x asymmetry against exactly the rows the ranking "
            "work is meant to promote. "
            "COST: exempting is +6.0k tokens per call at recall_deep's default "
            "limit=10 and +8.3k at limit=50 (~72% of that is chunk content, "
            "whose allotment is flat at NOUS_EPISODE_CHUNK_RECALL_LIMIT). Size "
            "control for these tools belongs in the pipeline, where scores are "
            "known — not in a downstream text cutter. "
            "read_file is exempt because sampling non-contiguous lines of a file "
            "the model asked to read silently drops the middle (a 303-line report "
            "kept 63 lines, 2026-10-07); read_file_tool pages instead, returning "
            "a contiguous window plus a trailer naming the next offset. "
            "dag_manage is exempt because a Telegram push over 4096 units is cut with a "
            "marker pointing at `dag_manage status <id>` for the stored summary, and a "
            "failed DAG's status (error words) was sampled to ~47 of 120 summary lines "
            "(#724). Its size is bounded by the DAG: at most 10 nodes, one line each "
            "(result preview 500 chars), plus the stored summary; node_result returns one "
            "node's whole result, as its contract says. "
            "db_query is exempt because it bounds its own result (200 rows, 500-char "
            "cells, 100,000 chars) and says when rows were cut; sampling a query "
            "result changes the answer. "
            "Set to `[]` to restore compression for every tool (kill switch)."
        ),
    )

    # F036: Prompt Cache Optimization
    cache_break_detection_enabled: bool = Field(default=True, validation_alias="NOUS_CACHE_BREAK_DETECTION_ENABLED")
    cache_split_system_prompt: bool = Field(default=True, validation_alias="NOUS_CACHE_SPLIT_SYSTEM_PROMPT")
    cache_single_breakpoint: bool = Field(default=True, validation_alias="NOUS_CACHE_SINGLE_BREAKPOINT")
    tool_schema_cache_enabled: bool = Field(default=True, validation_alias="NOUS_TOOL_SCHEMA_CACHE_ENABLED")
    stable_tool_set_enabled: bool = Field(
        default=True,
        validation_alias="NOUS_STABLE_TOOL_SET_ENABLED",
        description=(
            "Every frame but the first-run one is offered the same tools, so the cached prompt stays valid. Off, team "
            "tasks are not given out."
        ),
    )
    # Harness Phase 1a: what happens when the model calls a tool it was NOT
    # offered this iteration. Every per-context restriction (subtask
    # exclusions, tool_filter, F078 refuse) edits only the schema list; the
    # dispatcher resolves any registered name, so such a call runs today.
    #   off     - no check
    #   warn    - run it, log WARNING, persist a harness_unoffered_tool_call event
    #   enforce - refuse it with a tool error (never dispatched)
    # Ships `warn`: prod dynamic-check callbacks with on_complete_tools=['bash']
    # are prompted to "notify via Telegram" and only succeed because the hole
    # exists; flip to `enforce` once the events show what would break.
    tool_offered_set_enforcement_mode: Literal["off", "warn", "enforce"] = "warn"
    # Harness Phase 2a: what happens when a call breaks the per-context policy
    # in nous/api/tool_policy.py (heartbeat triage sending email, a DAG node
    # spawning, a callback re-enabling its own check, a check using a tool it
    # did not declare). off = no check; warn = run it, log WARNING, persist
    # harness_context_policy_violation; enforce = refuse with a blocked row.
    tool_context_policy_mode: Literal["off", "warn", "enforce"] = "warn"
    # Salvage tool args the model leaked as XML <parameter> tags inside a
    # string arg (dispatch-level repair; see ToolDispatcher.dispatch).
    tool_arg_salvage_enabled: bool = Field(default=True, validation_alias="NOUS_TOOL_ARG_SALVAGE_ENABLED")
    # Kill-switch for the agent-facing decision-resolution tools
    # (resolve_decisions, its alias resolve_decision, list_decisions). Set False to
    # un-register them; the migration + calibration filter are unconditional.
    decision_resolution_enabled: bool = Field(default=True, validation_alias="NOUS_DECISION_RESOLUTION_ENABLED")

    # Compaction: Layer 1 (Tool Pruning)
    tool_pruning_enabled: bool = Field(
        default=True,
        validation_alias="NOUS_TOOL_PRUNING_ENABLED",
        description="In a long turn, older tool results are shortened step by step so the prompt stays small.",
    )
    tool_soft_trim_chars: int = Field(default=4000, validation_alias="NOUS_TOOL_SOFT_TRIM_CHARS")
    tool_soft_trim_head: int = Field(default=1500, validation_alias="NOUS_TOOL_SOFT_TRIM_HEAD")
    tool_soft_trim_tail: int = Field(default=1500, validation_alias="NOUS_TOOL_SOFT_TRIM_TAIL")
    tool_hard_clear_after: int = Field(default=12, validation_alias="NOUS_TOOL_HARD_CLEAR_AFTER")
    # #179: results at/above this size (original size, pre-trim) are treated
    # as bulk operations — escalated to the aggressive 'bulk' decay profile
    # with anti-replay stub text. 0 disables bulk detection.
    tool_bulk_result_chars: int = Field(
        default=50_000,
        validation_alias="NOUS_TOOL_BULK_RESULT_CHARS",
        description=(
            "A bash or Python result this long or more is cleared sooner, with a note not to rerun it; 0 is off."
        ),
    )
    keep_last_tool_results: int = Field(
        default=2,
        validation_alias="NOUS_KEEP_LAST_TOOL_RESULTS",
        description="The newest tool results that are always kept whole in a long turn.",
    )
    tool_metadata_degrade_after: int = Field(default=8, validation_alias="NOUS_TOOL_METADATA_DEGRADE_AFTER")

    # Compaction: Layer 2 (History Compaction) — Phase 2
    compaction_enabled: bool = Field(default=True, validation_alias="NOUS_COMPACTION_ENABLED")
    compaction_threshold: int = Field(default=100_000, validation_alias="NOUS_COMPACTION_THRESHOLD")
    keep_recent_tokens: int = Field(default=20_000, validation_alias="NOUS_KEEP_RECENT_TOKENS")

    # 011.1: Subtasks & Scheduling
    subtask_enabled: bool = True
    subtask_workers: int = 2
    subtask_poll_interval: float = Field(
        default=2.0,
        description="How long an idle task worker waits before it looks for a new task again. A new value takes effect after the current wait.",
    )
    subtask_default_timeout: int = 600  # F048: bumped from 120 so outer wait_for doesn't cancel inner streaming
    subtask_max_timeout: int = 3600  # F048: bumped from 900 to support long-running background streaming
    # F049: max seconds to wait for end_conversation in subtask finally before logging ERROR
    subtask_cleanup_timeout_seconds: int = Field(
        default=30,
        validation_alias="NOUS_SUBTASK_CLEANUP_TIMEOUT_SECONDS",
        description="How long a finished task's conversation may take to close before an error is logged.",
    )

    # F061: Subtask Hardening — forced terminal-tool contract + structural validator + bounded retry.
    # All fields use plain names (no validation_alias); env_prefix="NOUS_" picks up NOUS_SUBTASK_*.
    subtask_hardening_enabled: bool = False
    subtask_max_attempts: int = Field(default=2, ge=1, le=3)
    subtask_report_min_summary_chars: int = Field(default=50, ge=1)
    subtask_outcome_persistence_enabled: bool = True
    subtask_force_tool_on_penultimate: bool = True
    # F113 fixed finish checks (nous/cognitive/finish_checks.py), run on a validated final report:
    # `off` runs nothing; `shadow` records a verdict in heart.subtasks.metadata.finish_check and
    # changes nothing else.
    finish_checks_mode: Literal["off", "shadow"] = "off"

    # F062: typed spawn_sync — flag gates both the exposed `payload_schema`
    # property on _SPAWN_TASK_SCHEMA / submit_final_report AND the post-execution
    # jsonschema.validate step inside execute_hardened. When false, F062 is
    # entirely dormant — spawn_sync is not registered as a tool.
    subtask_payload_schema_enabled: bool = False

    # F049: WM TTL safety-net sweep
    # F049: delete heart.working_memory rows older than this (0 disables)
    working_memory_ttl_hours: int = Field(
        default=24,
        validation_alias="NOUS_WORKING_MEMORY_TTL_HOURS",
        description="Working notes older than this many hours are deleted. 0 keeps them.",
    )
    # F049: minimum seconds between WM TTL safety-net sweeps
    working_memory_sweep_interval_seconds: int = Field(
        default=3600,
        validation_alias="NOUS_WORKING_MEMORY_SWEEP_INTERVAL_SECONDS",
        description="The shortest time in seconds between two cleanups of old working notes.",
    )
    # F049: rows per DELETE batch during WM sweep
    working_memory_sweep_batch_size: int = Field(
        default=5000,
        validation_alias="NOUS_WORKING_MEMORY_SWEEP_BATCH_SIZE",
        description="How many old working notes one cleanup deletes at a time.",
    )

    # F046: DAG node timeouts
    dag_node_default_timeout: int = Field(
        600,
        ge=1,
        description="Default timeout (seconds) for DAG nodes when node spec omits timeout_seconds",
    )
    dag_node_max_timeout: int = Field(
        7200,
        ge=1,
        description="Hard ceiling (seconds) for DAG node timeout_seconds",
    )
    schedule_enabled: bool = True
    schedule_check_interval: int = Field(
        default=60,
        description="How often Nous looks for schedules that are due. For a schedule set to catch up, a run counts as "
        "missed when it is later than this. A new value takes effect after the current wait.",
    )
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    # 012.3: Programmatic tool calling
    programmatic_tools_enabled: bool = True
    programmatic_tools_timeout: int = Field(
        90,
        ge=1,
        description=(
            "Wall-clock deadline for a run_python execution. Raised 10 -> 90 when "
            "the in-script `recall_deep` stopped being a facts-only search and "
            "became the real `run_recall_pipeline`: measured on prod "
            "`nous_system.retrieval_log` (n=104), a pipeline retrieval runs "
            "p50 5.3s / p95 14.7s, so the old 10s budget could not fit even ONE "
            "call reliably, and the whole point of the tool is batching several. "
            "90s fits ~6 calls at p95. Must stay below `tool_timeout` (120s), "
            "which wraps every tool in `_dispatch_with_keepalive` and would "
            "otherwise cancel the call before this deadline ever fired."
        ),
    )
    programmatic_tools_max_concurrent: int = Field(
        4,
        ge=1,
        description="Python runs Nous may have going at the same time; a run beyond them is refused for now.",
    )

    # 012.2: Subtask execution guardrails (configurable constants)
    subtask_tool_call_limit: int = 20
    inline_subtask_timeout: int = Field(  # seconds
        default=90,
        description="Time limit of a task Nous waits for in the same turn, when the task names none.",
    )
    frame_default_models: dict[str, str] = Field(
        default_factory=dict,
    )

    # F098: result inbox — subtask/DAG results routed to the conversation by
    # channel (telegram:<chat_id>) instead of the ephemeral session id. Off:
    # nothing is written to heart.result_inbox / channel_sessions and pre_turn
    # runs the legacy get_undelivered(session_id) path unchanged.
    result_inbox_enabled: bool = False
    result_inbox_max_age_hours: int = Field(
        default=72, ge=1, description="A task's result older than this is no longer brought into a conversation."
    )
    result_inbox_max_items: int = Field(
        default=10, ge=1, description="The most task results shown in full in one turn; older ones are only counted."
    )
    result_inbox_body_max_chars: int = Field(
        default=4000, ge=200, description="A task's result text is cut to this many characters where it is shown."
    )
    # Route DAGs with no origin channel (scheduler/heartbeat) to
    # telegram:<telegram_chat_id>. Off: such DAGs keep only the F087 push.
    result_inbox_dag_scheduled: bool = False

    # F099 Phase 1: every spawn records the intention behind it
    # (brain.intentions, in the work row's transaction). Recording only:
    # routing stays F098 Phase A's, and every intention closes as 'legacy'
    # when its source finishes. The inbox writers are what close it, so it
    # needs result_inbox_enabled; without it a WARNING is logged and this
    # stays off.
    intentions_enabled: bool = False
    # F099 Phase 2: continue-policy results return to Nous's own continuation
    # turn instead of the chat (spec section 4.3). Needs intentions_enabled. Default off:
    # the owner turns it on (PR-2e shipped the runner and the owner's cancel).
    continuation_enabled: bool = False
    # Bounds per root (section 4.6). Derived from rows, never counted in memory.
    continuation_max_depth: int = Field(default=3, ge=1)
    continuation_max_spawns_per_root: int = Field(default=12, ge=1)
    continuation_max_turns_per_root: int = Field(default=8, ge=1)
    continuation_max_tokens_per_root: int = Field(default=1_000_000, ge=1000)
    continuation_stall_limit: int = Field(default=2, ge=1)
    # A root's TTL; a child's deadline is min(parent deadline, created + this).
    intention_root_ttl_hours: float = Field(default=72, gt=0)
    continuation_max_concurrent: int = Field(default=2, ge=1)
    # A claim waits this long after the newest result, but no longer than max_wait after the oldest.
    continuation_debounce_seconds: int = Field(default=20, ge=0)
    continuation_max_wait_seconds: int = Field(default=120, ge=0)
    # A claimed arrival's lease. The turn timeout must sit at least 60 s below it.
    continuation_lease_seconds: int = Field(default=900, ge=120)
    continuation_turn_timeout_seconds: int = Field(default=780, ge=60)
    continuation_max_attempts: int = Field(default=3, ge=1)
    intention_proposal_ttl_hours: float = Field(default=24, gt=0)
    # F099 Phase 3a: the owner's proposal and question cards on the companion (Approve / Reject, a free-text
    # answer). Pushed beside the Telegram message, never instead of it. Needs continuation_enabled and a2ui_enabled.
    intention_cards_enabled: bool = False
    # F099 Phase 3d: grade every arrival's Brain decision from the lineage's own rows (a proposal the owner
    # decided, a cancel, a report, a drop, a bound) and keep those decisions out of the generic review feeds.
    # Needs continuation_enabled. Default off.
    intention_calibration_enabled: bool = False
    # F099 lineage shell: offer bash to internal_only turns (continuations and the subtasks and
    # DAG nodes of a lineage), each call held to tool_policy.lineage_bash_allowed (runner.sh,
    # read-only gh and plain reads). Off: bash stays on the internal_only denylist (as before).
    f099_lineage_shell: bool = True
    # F099 lineage build commands: with the lineage shell, also allow git status|log|diff|show, pytest, ruff
    # check|format --check and make <target> in a repo's top level, each with a closed option map
    # (tool_policy._build_allowed); the command runs without the GitHub token. Off: the shell is as before.
    f099_lineage_build_commands: bool = True
    # F099 lineage write dirs: workspace-relative directories (a comma list in env) every lineage may also write
    # into, with write_file, a redirection, or the lineage shell's mkdir -p / touch / cp. An entry that names or
    # lies in claude-jobs, intentions or plugins, the workspace root, an absolute path, a `..` or hidden component
    # is dropped with a WARNING (lineage_write_dir_entry_problem); tool_policy.lineage_write_dirs resolves the rest
    # again at every call. Empty: as before.
    f099_lineage_write_dirs: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("f099_lineage_write_dirs", mode="before")
    @classmethod
    def _parse_lineage_write_dirs(cls, v: object) -> list[str]:
        """Split the env string ourselves and drop every entry that is not a plain workspace directory."""
        log = logging.getLogger(__name__)
        if v is None:
            return []
        if isinstance(v, str):
            v = v.split(",")
        if not isinstance(v, (list, tuple)):
            log.warning("NOUS_F099_LINEAGE_WRITE_DIRS is not a comma list; no extra write dir is allowed")
            return []
        kept: list[str] = []
        for item in v:
            entry = item.strip() if isinstance(item, str) else item
            if entry == "":
                continue
            problem = lineage_write_dir_entry_problem(entry)
            if problem is not None:
                log.warning("NOUS_F099_LINEAGE_WRITE_DIRS: dropped %r: %s", entry, problem)
            elif entry.rstrip("/") not in kept:
                kept.append(entry.rstrip("/"))
        return kept

    # F114 goals: a goal the owner approves is worked on in background sessions, each a continuation chain.
    # Needs continuation_enabled, intentions_enabled, result_inbox_enabled and subtask_enabled; without them a
    # WARNING and it stays off. Default off.
    goals_enabled: bool = False
    goals_tick_seconds: int = Field(
        default=60, ge=5, description="How often Nous looks at the goals to start, continue or finish their work."
    )
    goals_max_active_sessions: int = Field(default=1, ge=1)
    # Continuation slots a goal's chain may never take, so the owner's own chains are not queued behind goals.
    goals_reserved_slots: int = Field(default=1, ge=0)
    # Places a goal session leaves free in the subtask queue: none starts while fewer are free.
    goals_queue_headroom: int = Field(default=2, ge=0, le=4)
    # Files the owner attaches to a goal (nous/goals/attachments.py): the most one file and all of one goal's files
    # may hold, in MB. Read at each upload; the owner changes them on the Limits screen.
    goal_attachment_max_mb: int = Field(default=10, ge=1, le=32)
    goal_attachments_total_mb: int = Field(default=25, ge=1, le=200)
    # G-0031: the owner's price list for the cost summary a goal gets when it ends (nous/goals/cost.py), as JSON:
    # {"<model>": {"input": 3, "cache_write": 3.75, "cache_read": 0.3, "output": 15}}, dollars per million tokens.
    # Empty or not that JSON: every model's tokens are shown with "price unknown". Text, so an empty value never
    # stops the start. Changes no budget.
    goal_cost_prices: str = Field(
        default="",
        description="Dollars per million tokens of each model, for the cost summary a goal gets when it ends.",
    )
    # F115 per-goal tools: the owner may allow one goal's background sessions to use an outward tool (send_file,
    # send_email, browser_task, a connected MCP server's tool) without asking (nous/goals/grants.py). Needs
    # goals_enabled, autonomy_settings_enabled and tool_guard_enabled; without them a WARNING and it stays off.
    # Default off.
    goal_tool_grants_enabled: bool = False
    # The Goals page says what a goal's session is doing now (GET /goals/{ref}/activity, nous/goals/activity.py) and
    # its sections fold, the viewer's choice kept in the browser. Off: the options carry no `activity` key, the route
    # answers activity_enabled false and reads no table, and the page is as before. Default off.
    goal_activity_enabled: bool = Field(
        default=False, description="The Goals page says what a goal's session is doing now, in sections that fold."
    )
    # The owner may let a goal's tasks run any command with bash until an end time, chosen when the goal is created or
    # later, from its page (nous/goals/commands.py). Needs goals_enabled, autonomy_settings_enabled, tool_guard_enabled,
    # goal_tool_grants_enabled, owner_entry_mode=enforce and both owner digests (owner_route_secret_sha256,
    # mcp_client_ui_secret_sha256); without them a WARNING and it stays off. Default off.
    goal_commands_enabled: bool = False
    # The most hours such a goal may run any command, from its approval or from when the owner allows an approved goal
    # (also never past its deadline). This and the next are starting values: the owner changes them on the dashboard's
    # Limits and tools screen (nous/autonomy/registry.py).
    goal_commands_max_hours: int = Field(default=24, ge=1, le=2160)
    # How many goals may run any command at a time. Lowering it ends none of them; it refuses the next one.
    goal_server_max_goals: int = Field(default=3, ge=1, le=20)
    goal_commands_max_goals: int = Field(default=1, ge=1, le=20)
    # Goal pacing (nous/goals/pacing.py): the owner may set a goal to work once a day, from a time of day in
    # goals_timezone, and may change an existing goal's session settings from its page. Needs goals_enabled and a
    # goals_timezone that is a known zone; without them a WARNING and it stays off. Default off.
    goals_pacing_enabled: bool = False
    # The one time zone of the once-a-day goals' days and times: an IANA name such as America/New_York. Read only
    # with goals_pacing_enabled on. The day budget, job launches and quiet hours stay on the UTC day.
    goals_timezone: str = Field(default="", max_length=64)

    # F115 autonomy settings: the owner changes the limits of background work on the dashboard (nous/autonomy). Each
    # change is a row of nous_system.autonomy_settings with a record in autonomy_settings_log, applied in place on
    # this object with no restart and again at the next start. Off: no row is read and every limit is the host's.
    autonomy_settings_enabled: bool = False
    # The tool guard: per tool, the owner may switch a tool off for background work (it is then not offered to a
    # background turn and a call to it is refused, in every enforcement mode). Needs autonomy_settings_enabled.
    tool_guard_enabled: bool = False
    # Host ceilings on the owner's limits: comma list of key=whole number (a key of nous/autonomy/registry.py). The
    # owner cannot set a value above its ceiling, and a host value above it is lowered to it at start.
    autonomy_ceilings: str = ""
    # Tools background work may never use, whatever the owner sets: comma list of tool names. Needs the tool guard.
    autonomy_locked_tools: str = ""
    # Settings to UI kill switch (host only): on, no setting the owner saved on the dashboard's Settings screen
    # (registry.SETTINGS) is applied at start, and none can be saved; a reset still works. The F115 limits, entries and
    # tools are not affected.
    settings_overrides_ignored: bool = False
    # The entries of nous/autonomy/registry.py: private, so no environment variable sets them. Only the settings store
    # does, from the owner's saved values; readers use the properties of the same name.
    _owner_sends_mode: str = PrivateAttr(default="off")
    _owner_addresses: tuple[str, ...] = PrivateAttr(default=())
    _request_checks_mode: str = PrivateAttr(default="off")
    _auto_approval_mode: str = PrivateAttr(default="off")
    _promise_reports_mode: str = PrivateAttr(default="off")
    _promise_tidy_mode: str = PrivateAttr(default="off")
    _promise_wake_mode: str = PrivateAttr(default="off")  # F111: act on overdue promises
    _worker_options_mode: str = PrivateAttr(default="off")
    _worker_models: tuple[str, ...] = PrivateAttr(default=())
    _worker_tool_sets: dict[str, tuple[str, ...]] = PrivateAttr(default_factory=lambda: dict(DEFAULT_SETS))
    _worker_personas: dict[str, int] = PrivateAttr(default_factory=dict)
    _worker_member_types: dict[str, dict[str, Any]] = PrivateAttr(default_factory=dict)
    # Goals with a team (nous/goals/team.py).
    _coordinator_mode: str = PrivateAttr(default="off")
    _goal_resource_mode: str = PrivateAttr(default="off")
    _team_formation_mode: str = PrivateAttr(default="off")
    # Before a task of a team whose tools go online starts: refuse | check | skip.
    _brief_check_mode: str = PrivateAttr(default="refuse")
    _brief_check_model: str = PrivateAttr(default="claude-haiku-5-5")
    # Team permissions: online members share intentions/<root>/tasks/shared/out (on | off), and the connected tools a
    # waiting plan step does not hold, as they only read.
    _team_online_shared_mode: str = PrivateAttr(default="off")
    _team_read_only_tools: tuple[str, ...] = PrivateAttr(default=())
    # The owner's lists of team permissions: skills members may not read, the owner's public facts the brief check
    # passes, and workspace folders whose files online members may get.
    _team_private_skills: tuple[str, ...] = PrivateAttr(default=())
    _team_public_facts: tuple[str, ...] = PrivateAttr(default=())
    _team_shareable_folders: tuple[str, ...] = PrivateAttr(default=())
    _team_closed_folders: tuple[str, ...] = PrivateAttr(default=())
    # The model that reads a workspace file when read_file is asked a question about it (the owner's, on the Team tab).
    _file_analysis_model: str = PrivateAttr(default="claude-haiku-5-5")
    # A team's done claim the check confirms finishes the goal: on | off.
    _goal_auto_finish_mode: str = PrivateAttr(default="on")
    # The team review before a goal is marked done (nous/goals/review_contract.py): the switch, a bool, and the
    # reviewer model, "auto" or a Claude model of the owner's list.
    _goal_review_enabled: bool = PrivateAttr(default=True)
    _goal_review_model: str = PrivateAttr(default="auto")
    # A team that may use the sandbox may make private repositories, unless its goal says otherwise: on | off.
    _team_repositories_mode: str = PrivateAttr(default="on")
    # F118: a task report the outside judge finds not backed, with high confidence, is flagged and shown to the owner.
    _outside_judge_reports_mode: str = PrivateAttr(default="off")
    _outside_judge_decisions_mode: str = PrivateAttr(default="off")
    # F125 the separate box (nous/autonomy/sandbox.py).
    _box_mode: str = PrivateAttr(default="off")
    _box_net_default: str = PrivateAttr(default="open")
    _box_home_mode: str = PrivateAttr(default="open")
    brief_checks_per_day: int = Field(default=200, ge=1)
    # What a new goal with a team starts with (migration 127 holds the same ranges).
    _team_task_extension_mode: str = PrivateAttr(default="auto")
    team_task_cap_ceiling_x: int = Field(default=3, ge=1, le=5)
    team_task_extension_pct: int = Field(default=50, ge=10, le=100)
    team_task_max_minutes: int = Field(default=180, ge=60, le=360)
    team_size_default: int = Field(default=5, ge=1, le=6)
    team_tasks_default: int = Field(default=12, ge=1, le=24)
    team_rounds_default: int = Field(default=12, ge=2, le=40)
    team_session_budget_default: int = Field(default=2_000_000, ge=100_000, le=5_000_000)
    team_task_cap_default: int = Field(default=300_000, ge=20_000, le=500_000)
    # The most tokens one review run (reviewer or critic) may use, and what its start needs left: never more than the
    # goal's own task cap. A hard ceiling: a review role only reads, so its run is never extended.
    team_review_task_cap: int = Field(default=200_000, ge=100_000, le=1_000_000)

    # F098 Phase C: result memory — a finished background subtask result
    # becomes an episode (+ document chunks), so recall_deep can find it.
    # Independent of result_inbox_enabled. Off: the hooks and the reconciler
    # pass return at once and nothing is written, not even log rows.
    result_memory_enabled: bool = False
    # Tier 2: scheduled notify=true results (launcher stubs filtered out).
    result_memory_scheduled: bool = Field(default=False, description="Also remember the results of scheduled jobs.")
    result_memory_min_chars: int = Field(
        default=200,
        ge=0,
        description="Results shorter than this many characters are not remembered.",
    )
    result_memory_summary_chars: int = Field(
        default=800,
        ge=100,
        description="The length, in characters, of the summary kept for a remembered result.",
    )
    # Text beyond this is cut (with a marker) before chunking: bounds embedding cost.
    result_memory_max_chars: int = Field(
        default=200_000,
        ge=1000,
        description="Result text beyond this many characters is cut before it is stored.",
    )
    result_memory_sweep_lookback_hours: int = Field(
        default=72,
        ge=1,
        description="How many hours back the regular pass looks for results not yet remembered.",
    )
    result_memory_max_attempts: int = Field(
        default=3,
        ge=1,
        description="How many times Nous tries to remember one result.",
    )

    # F022: Graph-Augmented Recall
    graph_recall_enabled: bool = Field(
        True,
        description="In a deep recall, add the memories linked to the best results.",
    )
    graph_recall_max_expand: int = Field(
        5,
        description="Most best results whose links a deep recall follows.",
    )
    graph_recall_decay: float = Field(
        0.7,
        description="Share of its source's score a linked memory keeps in a deep recall.",
    )
    graph_recall_max_neighbors: int = Field(
        3,
        description="Most linked memories a deep recall adds for each result it follows.",
    )

    # F065: Edge-provenance penalty multiplier for `inferred`-tier edges
    # in recall_deep graph expansion. Defaults to 1.0 (dark launch — no
    # behavioral change). Flip to 0.7 after the F051 harness quantifies
    # the MRR impact.
    graph_inferred_edge_penalty: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="F065: down-weight multiplier for 'inferred' provenance edges in recall_deep (1.0 = disabled).",
    )

    # F065: Hub autosurface — when True, pre_turn detects rank shifts
    # in the top-10 hub list and injects a hub-shift notice into the
    # working-memory context. Disabled by default for one release of
    # bake-time on the snapshot table.
    graph_hub_autosurface_enabled: bool = Field(
        False,
        description="When the most linked memories change rank, tell Nous in its context.",
    )

    # F065: Hub-snapshot retention (sleep handler prunes older rows).
    # Set to 0 to disable the prune phase entirely (rows accumulate).
    # F065: days to retain brain.graph_hub_snapshots rows. Sleep handler prunes older rows. 0 disables the prune
    # phase.
    graph_hub_snapshot_retention_days: int = Field(
        default=90,
        ge=0,
        description="Days a record of the most connected memories is kept; 0 never clears them.",
    )

    # F035.6: Consolidation Audit Diff — reviewable per-sleep-cycle changelog.
    # Master kill-switch. Default OFF: sleep runs byte-for-byte as today (no
    # envelope opened, no cycle_id threaded, no action emits, no retention phase).
    consolidation_audit_enabled: bool = Field(
        default=False,
        description="F035.6: persist a per-sleep-cycle consolidation audit diff to nous_system.consolidation_cycles/actions. Default off = zero behavior change.",
    )
    consolidation_audit_retention_days: int = Field(
        default=30,
        ge=0,
        description="F035.6: days to retain consolidation_actions rows (the per-night cycle totals are kept indefinitely). 0 disables the retention sweep.",
    )
    consolidation_audit_max_inflight: int = Field(
        default=32,
        ge=1,
        description="F035.6: soft cap on in-flight batched action-insert tasks; the next batch is awaited inline once exceeded (backpressure).",
    )

    # F065: top-N hubs the autosurface tracks.
    # F065: size of the top-N hub list used for rank-shift detection.
    graph_hub_autosurface_top_n: int = Field(
        default=10,
        ge=1,
        le=50,
        description="How many of the most connected memories are watched for a change of rank.",
    )

    # F066.1 Phase 1.5: LLM-based fix-node dispatch. When False (default),
    # the orchestrator uses fix_executor.choose_action (rule-based, Phase 1
    # behavior). When True AND an LLM client is wired into DAGOrchestrator,
    # the orchestrator calls fix_executor.choose_action_llm; any failure
    # (timeout, parse error, unsupported action) falls back to the
    # rule-based path.
    dag_fix_llm_dispatch_enabled: bool = False
    dag_fix_llm_model: str = Field(
        default="claude-haiku-5-5",
        description="F066.1 Phase 1.5: model for fix-node LLM dispatch. Default Haiku — the action set is small (4 enum values) and the prompt is short.",
    )
    # F066.1 Phase 1.5: per-call timeout for the fix-node LLM dispatcher. Bounded so a slow LLM never hangs the
    # orchestrator tick.
    dag_fix_llm_timeout_seconds: float = Field(
        default=10.0,
        gt=0.0,
        le=60.0,
        description="How long the model may take to choose how to fix a failed workflow step, before the fixed "
        "rules choose.",
    )

    # F022 Phase 2: Cross-type linking
    cross_type_linking_enabled: bool = Field(
        default=True,
        description=(
            "Link each new fact, decision and procedure to related memories when it is saved. Off, recall"
            " also stops following links from the memories it found."
        ),
    )
    cross_type_threshold: float = Field(
        default=0.80,
        description=(
            "How alike (0 to 1) a new fact and a decision must be to be linked when the fact is saved. At"
            " 1, it links almost nothing."
        ),
    )
    cross_type_same_threshold: float = Field(
        default=0.90,
        description=(
            "How alike (0 to 1) a new fact and an older fact must be to be linked when it is saved. At 1,"
            " it links almost nothing."
        ),
    )

    # F022 Phase 3: Contradiction detection
    contradiction_detection: bool = Field(
        default=True,
        description="Flag recalled facts and decisions that contradict each other, so the answer can say which holds.",
    )
    contradiction_similarity_threshold: float = 0.85
    contradiction_model: str = "claude-haiku-5-5"
    # F031 re-check cooldown (2026-06-14 audit). find_contradiction_candidates had no 'already-resolved' filter, so
    # genuine-KEEP_BOTH pairs (both stay active) were re-fetched + re-resolved every sleep cycle forever — wasted LLM
    # calls, and at scale they fill the ORDER BY similarity LIMIT slots and starve new candidates. When > 0, a pair with
    # an f031_contradiction_resolution event within this many days is skipped (re-evaluated after the window, so a
    # changed pair still gets reconsidered). The same window skips a pair or an F027 cluster (of unchanged size) whose
    # sleep merge was aborted because the merged content confirmed a third fact or the merged fact went inactive. 0
    # disables the cooldown.
    contradiction_recheck_cooldown_days: int = Field(
        default=30,
        ge=0,
        description="Days before a pair of facts already judged is checked again. 0 checks every sleep cycle.",
    )

    # F022 Phase 4: Spreading activation
    spreading_activation_enabled: str = Field(
        "auto",
        description="Follow links from the best results to related memories: auto (only when the memory is dense enough), true (always) or false (never).",
    )  # "auto", "true", "false"
    spreading_activation_density_threshold: float = Field(
        3.0,
        description="With auto, the link density above which linked memories are followed.",
    )
    # A7: both of these were plain int/float with no bounds. `max_depth` is the
    # EXPONENT of an exponential traversal, and `decay > 1.0` would AMPLIFY
    # activation per hop — breaking the `activation <= seed_score <= 1` invariant
    # that the CTE's MAX aggregation relies on to keep spreading rows on the
    # candidates' score scale (see spreading_activation_search's docstring).
    # F022: per-hop activation multiplier. Must be in (0, 1] — a value above 1.0 amplifies activation per hop and
    # breaks the bounded-path invariant MAX aggregation depends on.
    spreading_activation_decay: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        description="The share of strength kept at each hop; lower makes far links count less.",
    )
    # F022: max traversal hops. Bounded at 3 because the recursive CTE fans out multiplicatively with node degree
    # (prod p99 degree 55, max 248), so each extra hop is an order-of-magnitude cost step.
    spreading_activation_max_depth: int = Field(
        default=2,
        ge=1,
        le=3,
        description="The most links followed in a row from a result; each extra hop costs much more to search.",
    )
    # F022 C-S. When true, a spreading row scores `activation / spreading_activation_decay` instead of `activation *
    # graph_recall_decay` — correcting an off-by-one in the decay exponent. The CTE decays EVERY hop including the
    # first (`decay^depth`), while the 1-hop leg that spreading REPLACES scores the identical (seed, edge, neighbour)
    # triple as `seed * w` undecayed; the extra `graph_recall_decay` made the gap 2.857x. This yields
    # `decay^(depth-1)`: depth-1 at exact parity with 1-hop, each ADDITIONAL hop still discounted. The MAX-aggregation
    # bound holds (depth-1 = seed * w, w clamped to 1.0, so <= seed <= 1). MEASURED over 64 prod retrievals / 848
    # rendered spreading rows: today AND the weaker 'just drop graph_recall_decay' variant (x1.43) both put ZERO
    # spreading rows in the top 10 — 1.43x only lifts the peak to 0.479 against a 0.72-0.83 cutline, so it is a
    # measured no-op. Parity puts 2 there (peak 0.958) at 0.03 evictions per call. Modest, because depth-1 is 92%
    # inferred edges averaging weight 0.41 — but it is a PREREQUISITE: while spreading rows cannot rank, upstream
    # C-R/C-W work cannot show up. PRECONDITION (codex P2): parity is defined relative to a SCORING POLICY, so this is
    # gated on the policy in force. `seed * w` is what the 1-hop leg returns only on its seed-score branch with no
    # provenance penalty — i.e. `graph_neighbor_seed_score_enabled=true` AND `graph_inferred_edge_penalty >= 1.0`,
    # which is prod. At seed 0.8 / w 0.9 the 1-hop leg returns 0.7200 there, 0.6300 with seed-score off, and 0.5040
    # with an F065 penalty of 0.7, while the parity branch always returns 0.7200 — so ungated this flag would mean
    # parity, a mild promotion or a large one depending on two unrelated settings, and the C-S arm could not attribute
    # its own result. Where the policy does not match, the flag goes INERT (today's scoring) rather than silently
    # promoting. The penalty cannot be mirrored onto a spreading row instead: an activation composes several edges of
    # mixed provenance, so there is no single `extraction_method` to price. Default OFF: this is a ranking change and
    # no relevance oracle exists yet to judge whether the 2 promoted rows beat what they evict. Membership-invariant
    # by construction — the floor and cap act on `activation` BEFORE scoring — so recall@served cannot move; if it
    # does, the harness is wrong.
    spreading_score_depth1_parity: bool = Field(
        default=False,
        description=(
            "When on, a result one link away scores as it did before link spreading replaced the "
            "single-link step, not discounted twice."
        ),
    )
    # A4: was a bare `activation > 0.1` literal at two sites in
    # retrieval_pipeline.py — the filter and its F091 telemetry mirror. Hoisted
    # so the floor becomes a config arm rather than a code change. Default is
    # the prior constant, so this is an exact no-op.
    # F022: minimum activation for a spreading result to survive. Default 0.1 reproduces the previously-hardcoded
    # literal exactly.
    spreading_activation_floor: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        description="Results found through links with less strength than this are dropped.",
    )
    # F105 Task 3: fan (degree) normalisation inside the CTE. Off reproduces
    # today's SQL byte for byte (tests/test_spreading_sql_identity.py).
    # F105: when true, activation leaving a node of eligible-edge degree d is multiplied by 1 when d <=
    # spreading_fan_free_degree, else by (free_degree / d) ** spreading_fan_exponent, so a hub stops passing full
    # activation to each of its neighbours. The factor is <= 1, which keeps the MAX bound activation <= seed_score.
    spreading_fan_normalisation_enabled: bool = Field(
        default=False,
        description=(
            "When on, a memory with very many links passes less strength to each, so busy memories do "
            "not flood the results."
        ),
    )
    # F105: D0, the degree up to which fan normalisation leaves a node undamped.
    spreading_fan_free_degree: int = Field(
        default=10,
        ge=1,
        description="A memory with up to this many links is not damped.",
    )
    # F105: gamma in (D0 / d) ** gamma. 0.5 is a square-root dampener; 1.0 with free degree 1 is SYNAPSE's plain 1/d.
    spreading_fan_exponent: float = Field(
        default=0.5,
        gt=0.0,
        le=2.0,
        description="How hard a memory with more links than that is damped; higher damps more.",
    )
    # F105 Task 4: associative edges in the traversal. Off reproduces today's
    # SQL byte for byte. compute_graph_density does not read it: the auto-mode
    # density gate stays builder-flag-proof.
    # F105: when true, spreading activation also traverses associative edges (relation co_occurred, or
    # extraction_method co_mention), each such hop multiplied by spreading_associative_weight_mult. supersedes,
    # contradicts and happened_before stay excluded.
    spreading_associative_edges_enabled: bool = Field(
        default=False,
        description="Link spreading also follows links made because two things were mentioned together.",
    )
    # F105: multiplier on a hop over an associative edge. le=1.0 keeps the MAX bound activation <= seed_score.
    spreading_associative_weight_mult: float = Field(
        default=0.5,
        gt=0.0,
        le=1.0,
        description=(
            "Strength kept across a co-mention link, on top of the usual loss per hop; lower ranks "
            "them below ordinary links."
        ),
    )
    # 2026-11-03 memory review, PR-S: an eval arm that spreads over the edges
    # that carry information only. Off reproduces today's SQL byte for byte.
    # When true, spreading activation traverses ONLY associative edges (relation co_occurred, or extraction_method
    # co_mention), whatever spreading_associative_edges_enabled says; supersedes, contradicts and happened_before stay
    # excluded even when such an edge carries method co_mention. spreading_associative_weight_mult is not applied: it
    # ranks an associative hop below a regular one, and no regular hop is taken, so it would only rescale every row
    # against the absolute activation floor.
    spreading_associative_edges_only: bool = Field(
        default=False,
        description=(
            "Link spreading follows only the links made from things mentioned together, whatever the "
            "setting above it says."
        ),
    )
    # F105 Task 5: query-conditioned gate, applied to the CTE's rows in Stage 4
    # (retrieval_pipeline) before the floor and the cap. The SQL is unchanged.
    # F105: when true, each spreading row's activation is multiplied by gate_factor(cos(node, query), cos(winning
    # seed, query)), in [0, 1], before the activation floor and the result cap. A missing embedding is neutral (1.0);
    # no embedder or an empty query vector skips the gate.
    spreading_query_gate_enabled: bool = Field(
        default=False,
        description="Results found through links count for more the closer they are to the request itself.",
    )
    # F105: seed_relative = min(1, max(cos_node, 0) / max(cos_seed, seed_min)); quantile = clamp((cos_node - q_lo) /
    # (q_hi - q_lo), 0, 1); raw = max(cos_node, 0).
    spreading_query_gate_mode: Literal["seed_relative", "quantile", "raw"] = Field(
        default="seed_relative",
        description=(
            "How closeness to the request becomes a weight: relative to the starting result "
            "(seed_relative), by rank among results (quantile) or as it is (raw)."
        ),
    )
    spreading_query_gate_q_lo: float = Field(
        default=0.0,
        ge=0.0,
        lt=1.0,
        description="F105: quantile mode's lower anchor (factor 0 at or below it).",
    )
    spreading_query_gate_q_hi: float = Field(
        default=1.0,
        gt=0.0,
        le=1.0,
        description="F105: quantile mode's upper anchor (factor 1 at or above it).",
    )
    # F105: seed_relative mode's smallest denominator, so a seed with a low or negative query cosine still gates its
    # rows. 0.19 is the median cos(seed, query) of the Task 5 replay (831 seeds, text-embedding-3-large at 1536
    # dimensions); another embedding model needs its own value.
    spreading_query_gate_seed_min: float = Field(
        default=0.19,
        gt=0.0,
        le=1.0,
        description=(
            "The smallest closeness of a starting result used to weigh results, so a starting result "
            "far from the request still lets its links through; tuned to one embedding model."
        ),
    )
    # 2026-11-03 memory review B-7: the gate ran before the absolute floor, so
    # a typical depth-1 row with any factor below about 0.56 fell under 0.1.
    # When true (and the query gate is on), the activation floor compares each row's RAW activation, so the gate no
    # longer removes rows there. The gated value still orders the rows for the result cap and is still the row's score
    # (edge_weight), so a row the gate scores 0 survives at score 0. Off: the floor sees the gated value, as before.
    spreading_query_gate_order_only: bool = Field(
        default=False,
        description=(
            "When on, the request's weight changes only the order of link results and does not drop "
            "any below the strength floor."
        ),
    )
    # 2026-11-03 memory review B-5: a node without an embedding was neutral
    # (1.0) while an embedded one is scaled down, so unembedded nodes were
    # favoured into the result cap.
    # The query gate's factor for a spreading row whose node has no embedding, in every gate mode. 1.0 (default) is
    # today's neutral factor; a value below 1 stops such a row from outranking embedded rows the gate scales down. A
    # seed without an embedding stays neutral in seed_relative mode.
    spreading_query_gate_unembedded_factor: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description=(
            "The weight of a link result with no meaning-search data; 1 leaves it as it is, lower "
            "puts it below the rest."
        ),
    )
    # F105 Task 6: a budget on spreading rows in the merged recall list
    # (retrieval_pipeline._apply_spreading_budget), after the F071 filter.
    # F105: when true, spreading rows in the merged recall list are bounded: a row scoring below the cutline (the
    # spreading_budget_cutline_rank-th best non-spreading score) is dropped, then the spreading_budget_max_rows best
    # of the rest are kept. Non-spreading rows and the survivors' order are untouched.
    spreading_budget_enabled: bool = Field(
        default=False,
        description=(
            "When on, link results are capped: those under the cut-off rank are dropped and only the "
            "best few stay."
        ),
    )
    # F105: how many spreading rows the budget keeps, by score. 20 is Stage 4's own result cap, so le=20.
    spreading_budget_max_rows: int = Field(
        default=5,
        ge=0,
        le=20,
        description="The most link results kept when the cap is on; 0 keeps none.",
    )
    # F105: 0 = no cutline. Otherwise a spreading row must score at least the score of this rank among the non-
    # spreading rows; with fewer non-spreading rows than this, there is no cutline.
    spreading_budget_cutline_rank: int = Field(
        default=0,
        ge=0,
        description="A link result must score at least as high as the other result at this rank; 0 sets no cut-off.",
    )
    # F105 Task 7: how the CTE combines several seeds' activation on one node.
    # "max" reproduces today's SQL byte for byte.
    # F105: each seed's contribution to a node is its best path there (parallel edges and cycles never count twice);
    # contributions from several seeds are combined by max (the strongest seed's, today), sat (min(1, sum)) or
    # noisy_or (1 - prod(1 - a), a hypothesis: no fetched paper uses it). sat and noisy_or stay <= 1 but can exceed
    # the winning seed's score.
    spreading_aggregation: Literal["max", "sat", "noisy_or"] = Field(
        default="max",
        description=(
            "How a result reached from several starting results is scored: by the strongest (max), "
            "the sum capped at 1 (sat) or a noisy-or blend (noisy_or)."
        ),
    )
    # F105 Task 8: spreading activation re-scores the recall candidates it
    # reaches (retrieval_pipeline._apply_spreading_rescore). Off: Stage 4
    # excludes them from the CTE as before, and its SQL is unchanged.
    # F105: when true, Stage 4 asks the spreading CTE for the activation of the existing recall candidates (not the
    # seeds) and, before the score sort, raises each one's score to min(1, score * (1 + spreading_rescore_beta *
    # activation)). It never lowers a score and never touches seeds or spreading rows.
    spreading_rescore_existing_enabled: bool = Field(
        default=False,
        description=(
            "When on, results already found are raised in score if the links also reach them; none is "
            "ever lowered."
        ),
    )
    # F105: the rescore's weight on activation; the same scale as graph_adjacency_boost_alpha (0.15).
    spreading_rescore_beta: float = Field(
        default=0.15,
        gt=0.0,
        le=1.0,
        description="How much a link raises a result already found; higher raises more.",
    )

    # F040: Graph densification — backfill
    # F044 tinyHippo-Lite v1 — STC state machine (telemetry-only slice).
    # Master switch (default OFF): gates both the reinforcement hooks and the
    # _phase_stc_consolidation sleep phase. When False, sleep + edge inserts
    # behave bit-identically to pre-F044 main.
    tinyhippo_lite_enabled: bool = Field(
        default=False, validation_alias="NOUS_TINYHIPPO_LITE_ENABLED",
        description="Count how often a link is used again and, at sleep, make a link used often enough firm. On its own it only records.",
    )
    # PRP analog: a tagged edge consolidates once ltp_count >= this threshold.
    # ge=1: a threshold of 0/negative would promote every edge on the first
    # sleep (migration 061 inits ltp_count=0), collapsing the experiment and
    # exempting the whole graph from downscale.
    tinyhippo_prp_threshold: int = Field(
        default=3, ge=1, validation_alias="NOUS_TINYHIPPO_PRP_THRESHOLD",
        description="Times a link must be used again before sleep makes it firm.",
    )
    # v1.1: reinforce edges among co-retrieved results on recall (retrieval ==
    # reactivation). Buffered (write-free read path), flushed at sleep. Only
    # active when tinyhippo_lite_enabled. Reaches the densifier-built bulk the
    # write-linker never re-derives.
    tinyhippo_recall_touch_enabled: bool = Field(
        default=True, validation_alias="NOUS_TINYHIPPO_RECALL_TOUCH_ENABLED",
        description="Count the links between results found together in a search as used again; sleep adds them up.",
    )
    # v1.1: weight consolidated edges higher in the graph adjacency boost so
    # consolidation actually influences retrieval ranking (multiplier applied to
    # a consolidated edge's contribution to a candidate's adjacency degree).
    tinyhippo_consolidated_boost_factor: float = Field(
        description="How many times more a firm link counts when a result's links are added up for the boost.",
        default=2.0, validation_alias="NOUS_TINYHIPPO_CONSOLIDATED_BOOST_FACTOR"
    )
    # Master switch for the consolidated-edge ranking boost (the active retrieval
    # mechanism that applies the factor above). Default OFF so that
    # tinyhippo_lite_enabled ALONE stays telemetry-only even when
    # graph_adjacency_boost_enabled is on — flipping the master flag for a shadow
    # run must not change ranking and contaminate the A/B baseline. Opt-in,
    # sibling to tinyhippo_downscale_enabled.
    tinyhippo_consolidated_boost_enabled: bool = Field(
        description="Count firm links for more in the linked-results boost. It needs the linked-results boost on as well.",
        default=False, validation_alias="NOUS_TINYHIPPO_CONSOLIDATED_BOOST_ENABLED"
    )
    # F044 Phase 8d spec mechanism: per-cycle multiplicative decay of TAGGED
    # edge weights (consolidated exempt). Spec-validated band [0.50, 0.90];
    # experiments run as low as 0.42. The validator below enforces only the hard
    # (0.0, 1.0] decay-factor bound so a typo (e.g. 75) or negative value fails
    # config init instead of silently corrupting every tagged edge weight when
    # tinyhippo_downscale_enabled is on.
    tinyhippo_alpha: float = Field(
        default=0.75, validation_alias="NOUS_TINYHIPPO_ALPHA",
        description="Each sleep, a link that is not yet firm keeps this share of its weight. Used only with weakening on.",
    )

    @field_validator("tinyhippo_alpha")
    @classmethod
    def _validate_tinyhippo_alpha(cls, v: float) -> float:
        if not (0.0 < v <= 1.0):
            raise ValueError(f"tinyhippo_alpha must be in (0.0, 1.0] (a multiplicative decay factor); got {v}")
        return v

    # Master switch for the Phase 8d weight downscale (the actual retrieval
    # mechanism). Default OFF: tinyhippo_lite_enabled alone stays telemetry-only
    # (promotion + counts, no weight change). Set true to apply the downscale.
    tinyhippo_downscale_enabled: bool = Field(
        default=False, validation_alias="NOUS_TINYHIPPO_DOWNSCALE_ENABLED",
        description="Each sleep, weaken the links that are not yet firm, so links never used again fade.",
    )

    graph_backfill_enabled: bool = Field(
        default=True,
        description=(
            "During sleep, link memories that have no links yet to related ones. Needs linking on save or"
            " conversation summaries on at start."
        ),
    )
    graph_backfill_max_facts: int = Field(
        default=50, description="The most unlinked facts looked at for links in one sleep."
    )
    graph_backfill_max_decisions: int = Field(
        default=30,
        description="The most unlinked decisions looked at for links in one sleep.",
    )
    graph_backfill_max_episodes: int = Field(
        default=30,
        description="The most unlinked conversations looked at for links in one sleep.",
    )
    graph_backfill_max_procedures: int = Field(
        default=20,
        description="The most unlinked procedures looked at for links in one sleep.",
    )

    # F040: Per-relation thresholds
    graph_threshold_fact_fact: float = Field(
        default=0.82,
        description=(
            "How alike (0 to 1) two facts must be to be linked in sleep while reranking is off. Also the "
            "upper likeness limit of improved same-conversation links; lowering it removes some."
        ),
    )
    graph_threshold_fact_decision: float = Field(
        default=0.72,
        description=(
            "How alike (0 to 1) a fact and a decision must be to be linked: in sleep while reranking is "
            "off, and when a decision is saved. At 1, it links almost nothing."
        ),
    )
    graph_threshold_fact_episode: float = Field(
        default=0.70,
        description=(
            "How alike (0 to 1) a fact and a conversation must be to be linked in sleep while reranking "
            "is off, and a new decision and a conversation when it is saved. At 1, it links almost "
            "nothing."
        ),
    )
    graph_threshold_decision_decision: float = Field(
        default=0.78,
        description=(
            "How alike (0 to 1) two decisions must be to be linked in sleep while reranking is off. At 1,"
            " it links almost nothing."
        ),
    )
    graph_threshold_episode_episode: float = Field(
        default=0.75,
        description=(
            "How alike (0 to 1) two conversations must be to be linked: in sleep while reranking is off, "
            "and when one is summarized. At 1, it links almost nothing."
        ),
    )
    graph_threshold_procedure_any: float = Field(
        default=0.70,
        description=(
            "How alike (0 to 1) a procedure and a memory must be to be linked: in sleep while reranking "
            "is off, and when it is saved. At 1, it links almost nothing."
        ),
    )

    # F043: CE reranking for sleep-cycle graph backfill (reuses F042 reranker)
    ce_backfill_enabled: bool = Field(
        default=False,
        description=(
            "During sleep, let the reranker check link candidates first. The reranked likeness thresholds"
            " then apply."
        ),
    )
    ce_backfill_top_k: int = Field(
        default=10,
        description="The most candidates the reranker keeps for each memory being linked.",
    )
    ce_backfill_min_score: float = Field(
        default=0.30,
        description="The reranker score (0 to 1) a candidate needs to be kept. At 1, it links almost nothing.",
    )

    # F045: CE-aware relaxed thresholds. Only apply when ce_backfill_enabled=True;
    # when CE is off, _get_threshold() falls back to the strict graph_threshold_*
    # defaults above. fact_fact originally 0.65 (2026-04-14 A/B at 80% precision).
    # F054 (2026-04-26 F053 density-eval): same-type relations were over-filtered;
    # relaxing fact_fact/decision_decision/episode_episode/procedure_any to
    # 0.55/0.50/0.50/0.45 produced +71% same-type edges at unchanged precision
    # (related_to 0.83 → 0.83 on 30-edge sample). Cross-type fact_decision and
    # fact_episode KEPT STRICT at 0.55 because precision regressed (0.57 → 0.47)
    # when loosened — corpus-quality issue (empty brain.decisions.context),
    # addressed via the new ce_backfill_min_decision_chars guard below.
    ce_backfill_threshold_fact_fact: float = Field(
        default=0.55,
        description=(
            "How alike (0 to 1) two facts must be to be linked in sleep while reranking is on. At 1, it "
            "links almost nothing."
        ),
    )  # F054: 0.65 -> 0.55
    ce_backfill_threshold_fact_decision: float = Field(
        default=0.55,
        description=(
            "How alike (0 to 1) a fact and a decision must be to be linked in sleep while reranking is "
            "on. At 1, it links almost nothing."
        ),
    )  # KEEP STRICT (F054)
    ce_backfill_threshold_fact_episode: float = Field(
        default=0.55,
        description=(
            "How alike (0 to 1) a fact and a conversation must be to be linked in sleep while reranking "
            "is on. At 1, it links almost nothing."
        ),
    )  # KEEP STRICT (F054)
    ce_backfill_threshold_decision_decision: float = Field(
        default=0.50,
        description=(
            "How alike (0 to 1) two decisions must be to be linked in sleep while reranking is on. At 1, "
            "it links almost nothing."
        ),
    )  # F054: 0.60 -> 0.50
    ce_backfill_threshold_episode_episode: float = Field(
        default=0.50,
        description=(
            "How alike (0 to 1) two conversations must be to be linked in sleep while reranking is on. At"
            " 1, it links almost nothing."
        ),
    )  # F054: 0.58 -> 0.50
    ce_backfill_threshold_procedure_any: float = Field(
        default=0.45,
        description=(
            "How alike (0 to 1) a procedure and a memory must be to be linked in sleep while reranking is"
            " on. At 1, it links almost nothing."
        ),
    )  # F054: 0.55 -> 0.45
    # 2026-11-03 memory review J-6: a floor under every orphan-backfill and
    # cluster-bridge threshold above, so an arm can stop the densifier admitting
    # edges at cosine 0.45-0.55. 0.0 (default) leaves every threshold as is.
    # Lowest cosine the densifier's orphan backfill (same-type and cross-type) and cluster discovery may admit an edge
    # at: each per-relation threshold (strict or CE mode) is raised to this when below it. 0.0 changes nothing.
    graph_backfill_min_cosine: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Sleep links between facts, decisions, conversations and procedures need at least this "
            "likeness (0 to 1); at 1, almost none are made. Not used for pieces, shared-name or "
            "same-conversation links."
        ),
    )

    # F045: content-length guard for CE backfill. Candidates whose content is
    # shorter than this (after strip) are dropped before CE inference — filters
    # URL-only / boilerplate facts that would otherwise co-score highly on
    # shared token shape with no semantic signal.
    ce_backfill_min_content_chars: int = Field(
        default=80,
        description="Candidates with less text than this are dropped before reranking.",
    )

    # F054: content-length guard specifically for brain.decisions.context.
    # 2026-04-26 F053 edge_judge audit found ~5/9 NO/WEAK verdicts on
    # evidence_for edges traced to "source content is empty" (decisions
    # routinely have null/whitespace-only context in the eval corpus).
    # Symmetric to ce_backfill_min_content_chars but applies only when the
    # candidate's entity_type == 'decision'. Default 40 chars (lower than
    # facts because decisions are naturally shorter).
    ce_backfill_min_decision_chars: int = Field(
        default=40,
        description="Decisions with less context text than this are dropped before reranking.",
    )

    # F012: Procedure Learning (K-Line auto-creation)
    procedure_learning_enabled: bool = Field(
        default=True,
        description="During sleep, turn repeated successful ways of working into procedures Nous can reuse.",
    )
    procedure_cluster_min_size: int = Field(
        default=3,
        description="How many similar cases are needed before a procedure is learned from them.",
    )
    procedure_similarity_threshold: float = Field(
        default=0.85,
        description="How alike (0 to 1) past decisions must be to count as the same way of working.",
    )
    procedure_episode_similarity: float = Field(
        default=0.80,
        description="How alike (0 to 1) lessons from conversations must be to count as the same way of working.",
    )
    procedure_success_rate_min: float = Field(
        default=0.70,
        description="The share (0 to 1) of a group's cases that must have gone well to learn a procedure.",
    )
    procedure_monitor_trigger_count: int = Field(
        default=3,
        description="After this many recoveries from tool errors in a conversation, Nous learns a procedure from them.",
    )
    procedure_max_per_sleep: int = Field(default=3, description="The most new procedures learned in one sleep.")
    procedure_max_per_session: int = Field(
        default=1,
        description="The most procedures learned from recoveries in one conversation.",
    )
    procedure_staleness_days: int = Field(
        default=30,
        description=(
            "A learned procedure not used for this many days is reviewed in sleep and may be retired. "
            "Each review is one model call, at most 50 per sleep."
        ),
    )
    procedure_weakness_threshold: float = Field(
        default=0.30,
        description=(
            "A learned procedure that succeeds less often than this (0 to 1) is reviewed in sleep, "
            "however recent. Each review is one model call, at most 50 per sleep."
        ),
    )
    # Recency gate for cluster eligibility — at least one cluster member
    # must be created within this window. Was hardcoded 7 days; sleep
    # cycle health monitor (PR #404) caught that 7 days yielded 3 of 200
    # eligible candidates, so most clusters never satisfied the gate.
    # 30 days gives ~71 of 200, making the gate meaningful instead of
    # blocking.
    procedure_recency_days: int = Field(
        default=30,
        description="A group is used only if its newest case is at most this many days old.",
    )

    # Job lessons: learn from the bad runs of recurring background jobs (lands dark)
    job_lessons_enabled: bool = Field(
        default=False,
        description=(
            "During sleep, learn lessons from the bad runs of recurring background jobs and show them to "
            "later runs."
        ),
    )
    job_lessons_per_sleep: int = Field(
        default=2, ge=0, description="The most bad job runs reviewed for a lesson in one sleep."
    )
    # Check-and-fix for a recurring job that keeps failing (lands dark)
    job_fixes_enabled: bool = False

    # F037: Utility-Boosted Procedure Retrieval
    procedure_utility_boost: bool = True
    procedure_utility_alpha: float = 0.15
    procedure_affinity_beta: float = 0.10
    procedure_min_activations_for_boost: int = 5
    # A procedure rendered in a turn is recorded a failure when any tool of the turn errored. With
    # this on, an error in none of the procedure's core_tools records "neutral" (counted in no
    # effectiveness), while a turn error or a core-tool error is still a failure. The attribution
    # label rides on every procedure_outcome event either way.
    procedure_outcome_attribution_enabled: bool = Field(
        default=False,
        description="When a turn has a tool error, count it against a procedure only if one of its own tools failed.",
    )

    # F102: create-time procedure dedupe (versioning itself is always on). With it, store()
    # merges a learned procedure into an active one of the same normalized name, or into an
    # auto-learned one whose stored embedding is this close (raw cosine), instead of inserting.
    procedure_dedupe_enabled: bool = True
    procedure_dedupe_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    # How a learned procedure's "evidence: <id> (<recorded>) — <observed>" notes enter its embedding:
    # "keep" all of each note, "drop" them, or keep only the "observed" text. Every procedure embed
    # and the learner's covered probe use it. Changing it leaves stored rows on the old text until
    # scripts/ops/reembed_write_quality.py --procedures --apply runs.
    procedure_embed_evidence: Literal["keep", "drop", "observed"] = "keep"
    # What a censor's embedding is built from: "legacy" is "<trigger_pattern> <reason>" (a regex
    # and its reason); "reason" is "<reason> <action_instruction>", without the regex. Changing it
    # leaves stored rows on the old text until scripts/ops/reembed_write_quality.py --censors --apply.
    censor_embed_text_mode: Literal["legacy", "reason"] = "legacy"

    # F023: Memory Admission Control (A-MAC)
    admission_control_enabled: bool = Field(
        default=True,
        description="Score each new fact for use, confidence and newness before it is kept.",
    )
    admission_shadow_mode: bool = Field(
        default=True,
        description="Only record the scores and keep every fact.",
    )
    admission_threshold: float = Field(
        default=0.55,
        description=(
            "The score (0 to 1) a new fact needs to be kept. Its score adds up each weight times its part, so with "
            "every weight at 0 no new fact is kept unless this is 0."
        ),
    )
    admission_w_utility: float = Field(
        default=0.25,
        description="How much usefulness counts in a fact's score.",
    )
    admission_w_confidence: float = Field(
        default=0.15,
        description="How much confidence counts in a fact's score.",
    )
    admission_w_novelty: float = Field(
        default=0.20,
        description="How much newness counts in a fact's score.",
    )
    admission_w_recency: float = Field(
        default=0.10,
        description="How much recency counts in a fact's score.",
    )
    admission_w_type_prior: float = Field(
        default=0.30,
        description="How much the kind of fact counts in a fact's score.",
    )
    admission_recency_lambda: float = 0.01
    admission_utility_model: str = ""
    admission_utility_llm_enabled: bool = True
    # Admission confidence as ROUGE-L precision of the fact against its source (the share of
    # the fact's words found there, in order) instead of F1, whose recall term divides by the
    # length of the whole session transcript and so scores every fact near 0.
    admission_confidence_precision: bool = False

    # F026: Execution Integrity
    execution_ledger_enabled: bool = True
    # Harness Phase 1b: persist side-effecting tool calls to
    # nous_system.execution_ledger (migration 074). Additive; kill switch only.
    execution_ledger_persist_enabled: bool = True
    execution_ledger_write_timeout_seconds: float = Field(default=2.0, gt=0)
    # Harness Phase 2b: bound on each ledger write for a KEYED send. A keyed
    # send fails CLOSED when its row cannot be written or its dispatch claimed
    # (a duplicate could not be ruled out), so it waits longer.
    execution_ledger_keyed_write_timeout_seconds: float = Field(default=10.0, gt=0)
    execution_ledger_retention_days: int = Field(default=90, ge=0)  # 0 disables pruning
    # Owner decision 2026-10-13 (migration 086): also keep the redacted call
    # input and tool output. Cleared after the retention below, 0 = never.
    execution_ledger_detail_enabled: bool = False
    execution_ledger_detail_retention_days: int = Field(default=30, ge=0)
    # 'pending' rows older than this are swept to 'unknown'. The effective
    # threshold is never below the longest legitimate call (see
    # ledger_store.effective_orphan_threshold).
    execution_ledger_pending_unknown_after_seconds: int = Field(default=7800, ge=60)
    execution_ledger_sweep_interval_seconds: int = Field(default=1800, ge=60)
    execution_ledger_max_tokens: int = 500

    claim_verification_enabled: bool = True
    claim_verification_mode: Literal["shadow", "warn", "enforce"] = "enforce"
    # F099 gate hardening B: check a subtask's final report and a continuation note against the calls their work
    # recorded (ClaimVerifier.verify_report). Follows claim_verification_mode: shadow logs, warn annotates, enforce
    # also withholds the arrival's progress credit. Needs claim_verification_enabled and the durable ledger.
    claim_verification_reports_enabled: bool = True

    # F111 obligation ledger (PR A): the turn-close promise gate (nous/cognitive/promise_gate.py). shadow writes
    # ledger rows and the gate log only; warn also appends one footer line to the delivered reply (never to the
    # stored text). enforce is treated as warn until PR B adds the repair re-entry. Rollback: mode off.
    promise_gate_enabled: bool = True
    promise_gate_mode: Literal["off", "shadow", "warn", "enforce"] = "shadow"
    promise_gate_default_due_minutes: int = Field(
        default=1440, ge=1, description="How long to allow when a new promise gives no clear deadline."
    )
    promise_gate_grace_seconds: int = Field(
        default=900, ge=0, description="How long to wait after a new promise is due before following up."
    )
    promise_gate_classifier_enabled: bool = False  # stage 2 (nous/cognitive/promise_classifier.py), PR B1
    # Stage 2 classifies one stored sentence. An explicit choice in Models takes precedence.
    promise_gate_classifier_model: str = Field(
        default="claude-haiku-5-5", description="Model that judges promises and whether later work covers them."
    )
    promise_gate_classifier_timeout_seconds: int = Field(default=10, ge=1)  # asyncio.wait_for around each call
    promise_gate_classifier_max_concurrency: int = Field(default=2, ge=1)  # classifier calls in flight at once
    promise_gate_log_retention_days: int = Field(default=30, ge=1)  # nous_system.promise_gate_log rows kept
    # F111 PR B1: the overdue watcher (nous/heartbeat/commitment_watcher.py). It pings the owner once, on Telegram,
    # about open rows past due + grace created at or after NOUS_PROMISE_WATCHER_SINCE (ISO 8601 with an offset;
    # required: unset, empty or unparsable, the watcher logs a WARNING and does not run). Off by default.
    promise_watcher_enabled: bool = False
    promise_watcher_interval_seconds: int = Field(
        default=300, ge=60, description="How often Nous checks for overdue promises."
    )
    promise_watcher_since: str | None = None
    promise_watcher_max_items: int = Field(
        default=10, ge=1, le=50, description="How many promises to act on or report in each check."
    )
    # F111: the most overdue promises a day (UTC) the watcher starts work on, while the owner's switch "Act on overdue
    # promises" (promise_wake_mode) is on. The host's value; the owner may change it on the Limits screen.
    promise_wake_max_per_day: int = Field(default=5, ge=0, le=20)
    # F111: the hex SHA-256 of the secret the Telegram bot sends to the owner's /drop and /done routes
    # (NOUS_OWNER_ROUTE_SECRET, set on the bot only). Only the digest lives in this process: the agent's run_python
    # runs here and could read anything else. Unset, those routes refuse every call.
    owner_route_secret_sha256: str = ""
    # The chat routes (POST /chat, POST /chat/stream, DELETE /chat/{session_id}) require the owner's or the proxy's
    # secret, and the inbound MCP server at /mcp the owner's secret or the MCP key below (nous/api/entry_gate.py).
    # off: no check. warn: calls that carry no proof are logged and counted by session class, and the owner gets one
    # Telegram line a day with the count. enforce: such a call is refused (403) before its body is read. Any other
    # value fails Settings() at start.
    owner_entry_mode: Literal["off", "warn", "enforce"] = "warn"
    # The hex SHA-256 of the key an external MCP client sends to /mcp as "Authorization: Bearer <key>" or as
    # X-Nous-Mcp-Secret. Only the digest lives in this process. The key opens /mcp only, never an owner route.
    mcp_server_secret_sha256: str = ""

    action_gating_enabled: bool = True
    action_gating_mode: Literal["shadow", "warn", "enforce"] = "enforce"
    action_gating_model: str = "claude-haiku-5-5"
    action_gating_external_only: bool = False  # True = skip Tier 2, only gate external/irreversible
    action_gating_turn_window: int = 5  # Only block duplicates within this many turns

    # F026.1: Change-aware duplicate detection
    action_gating_change_aware: bool = True  # Layer 1: check for intervening state changes
    action_gating_repeat_threshold: int = 3  # Layer 2: identical calls allowed before warning
    action_gating_hard_block_threshold: int = 5  # Layer 2/4: identical calls before hard block
    action_gating_iterative_multiplier: float = 2.0  # Layer 3: threshold multiplier for iterative commands

    # F030: MMR Diversity Re-Ranking
    mmr_enabled: bool = Field(False, description="Reorder recalled memories so near-duplicates do not crowd the top.")
    mmr_diversity_weight: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="MMR relevance vs diversity weight (1.0=pure relevance, 0.0=pure diversity)",
    )
    # F030.1: Skip MMR when cross-encoder rerank just reordered the head.
    # F051 retrieval-eval harness measured +30% MRR (0.372 -> 0.484, +190% on
    # jargon-drift) when MMR is gated off after CE fires — MMR's diversity
    # selection over CE's reordered top-20 neutralizes CE's relevance signal.
    # Default True; set False to restore pre-F030.1 behavior (chain CE then MMR).
    mmr_skip_after_ce: bool = Field(
        True,
        description="When the reranker has just reordered the top results, skip the step that spreads out similar ones.",
    )

    # F080: coherent cross-type ranking. When true, recall_deep excludes
    # censors and procedures from the ranked recall pool — they are capabilities
    # / guardrails with their own surfaces (Active Censors; Procedure Catalog +
    # get_procedure), not knowledge. The remaining facts/episodes/decisions/chunks
    # already share the normalized RRF [0,1] space, so no calibration is needed.
    # Validated 2026-06-08 on a fresh post-dedup prod snapshot: 0/12 censor+procedure
    # leak; excluding them shifts top-10 from ~40 procedure slots to knowledge.
    # Default ON; set false to restore the legacy ranked pool.
    coherent_ranking_enabled: bool = Field(
        True,
        description="Leave censors and skills out of the ranked recall results: they have their own places in the prompt.",
    )

    # F042: Cross-encoder reranking
    cross_encoder_enabled: bool = Field(
        default=False,
        description="Rerank search results with the cross-encoder model in deep recall (needs sentence-transformers).",
    )
    # BGE reranker-v2-m3 empirically beats MiniLM by +18.4pp chunks_off /
    # +3.3pp baseline hit@5 on per_haystack K=5 (LME N=60, eval runs
    # 2026-05-25T20-14-07 vs 22-34-46). Previously set via env var in
    # ad-hoc shell sessions; now persisted as the default so the win
    # doesn't silently regress when no override is supplied.
    cross_encoder_model: str = "BAAI/bge-reranker-v2-m3"
    cross_encoder_max_candidates: int = Field(30, description="How many top results the reranker reorders.")
    cross_encoder_text_limit: int = Field(
        512,
        description="Most characters of one result the reranker reads. A longer result is cut for scoring only.",
    )
    # With the CE on, heart.recall reranks the merged head BEFORE its [:limit]
    # cut, so the CE's order decides which rows are served. True: Heart selects
    # exactly the rows it would with the CE off (RRF order, MMR gate, the same
    # cut), then the CE reorders only those, each carrying its CE sigmoid score.
    # No effect with the CE off. False (default): today's behavior, unchanged.
    cross_encoder_order_only: bool = Field(
        False, description="The reranker only reorders the results it is given and never drops one."
    )

    # F024: Critic Agent
    critic_enabled: bool = True
    critic_mode: Literal["shadow", "advised", "parallel"] = "shadow"
    critic_model: str = "claude-sonnet-4-6"
    critic_max_latency_ms: int = 5000
    critic_passthrough_max_words: int = 5
    critic_skill_injection: Literal["enabled", "disabled", "log_only"] = "disabled"
    critic_skill_slots: int = Field(default=2, ge=0)  # Reserved slots for Critic-recommended skills
    embedding_skill_slots: int = Field(
        default=3, ge=0,
        description="Skill slots filled by matching the request's meaning.",
    )  # Slots for embedding similarity search

    # F110 v2 frame context. On: FrameEngine.select takes the previous assistant
    # message, and a short affirmative-led reply to an offer in its last 200
    # chars selects `task` (match_method "referent"). Off: selection unchanged.
    frame_context_enabled: bool = Field(
        False, description="Read a short request together with Nous's previous reply to pick its frame."
    )
    # A reply of at most this many whitespace-separated words is short.
    frame_short_reply_max_words: int = Field(
        default=6,
        ge=1,
        description="Used by the two frame switches above: a reply of at most this many words counts as short.",
    )
    # Keyword hits (single-word pattern 1, multi-word 2) at which a reply keeps
    # its keyword frame over the referent rule and a carried frame: a clear new
    # topic always wins.
    frame_switch_min_hits: int = Field(
        default=2,
        ge=1,
        description=(
            "Used by the two frame switches above: keyword hits at which a reply gets the frame its words point to, "
            "over the one it carries."
        ),
    )
    # F110 v2 frame carry. On: FrameEngine.select keeps a carried frame (strength > 0)
    # for a short affirmative-led or courtesy reply below frame_switch_min_hits hits,
    # or for any reply with no keyword hit (match_method "carried"). Off: unchanged.
    frame_carry_enabled: bool = Field(
        False, description="Keep the frame of the last turns for a short follow-up reply."
    )
    # F110 v2 session referent. On: the runner keeps each channel's last interactive
    # reply in process and, on a new session's first turn (empty conversation) on the
    # same channel, passes it to pre_turn with its age. Off: nothing kept or passed.
    session_referent_enabled: bool = Field(
        False,
        description="Keep each channel's last reply so a short follow-up can be read against it.",
    )
    # Only a reply from at most this many hours ago is passed.
    session_referent_max_age_hours: int = Field(default=24, ge=1)
    # The last this many characters of the reply are kept (the offer is the end).
    session_referent_max_chars: int = Field(default=1200, ge=1)

    # Email / integration credentials (used by heartbeat EmailCheck, other integrations)
    email: str = ""  # Nous agent email address
    email_user: str = ""  # IMAP login user
    email_password: str = ""  # IMAP login password
    # F078.1: Guarded send_email tool (recipient allowlist + secret scan + rate limit)
    email_allowlist: str = ""  # CSV of allowed recipients (case-insensitive exact). Empty = reject all.
    # F078.1.1: hot-reloadable allowlist file (one address per line, or CSV; '#' comments OK).
    # Read at send-time (mtime-cached), so adding an address takes effect WITHOUT a restart.
    # Effective allowlist = email_allowlist (env, static base) UNION this file's contents.
    email_allowlist_file: str = ""
    email_tool_enabled: bool = True  # Master switch for the guarded send_email tool
    email_max_per_hour: int = 5  # In-process sliding-window rate limit
    email_content_gate: str = "strict"  # strict | warn | off — content-completeness gate
    email_smtp_host: str = "smtp.gmail.com"  # SMTP host for the send_email tool
    email_smtp_port: int = 587  # SMTP STARTTLS port
    # Harness Phase 0: bound every SMTP socket operation. Without it a hung
    # server held the to_thread worker forever, and a caller-side timeout only
    # cancelled the await - the thread could still deliver afterwards.
    email_smtp_timeout_seconds: float = Field(default=30.0, gt=0)
    email_max_attachment_mb: int = 25  # F078.1.2: total attachment size cap for send_email (Gmail ~25MB)
    # Hard ceiling on a send_email body_file / html_body_file (files inside workspace_dir only). A guard against
    # reading a huge file into memory, not a style limit: Gmail clips at about 102 KB, which only warns.
    email_max_body_file_mb: int = Field(default=2, gt=0)
    google_service_account_json: str = Field("", validation_alias="GOOGLE_SERVICE_ACCOUNT_JSON")

    # DAG tick loop — decoupled from heartbeat (fix/dag-tick-own-loop)
    dag_tick_interval: int = Field(  # seconds between DAG orchestrator ticks
        default=30,
        ge=1,
        description="How often Nous moves its workflows on: starts ready steps and checks running ones. A new value takes effect after the current wait.",
    )
    dag_tick_timeout: int = Field(default=300, ge=1)  # max seconds for a single DAG tick before log+continue

    # F034: Heartbeat
    heartbeat_enabled: bool = True
    heartbeat_tick_interval: int = Field(
        default=30, description="Seconds between two rounds of the heartbeat's checks."
    )
    heartbeat_quiet_start: int = Field(default=23, description="Hour of the day (UTC) the quiet hours start.")
    heartbeat_quiet_end: int = Field(default=8, description="Hour of the day (UTC) the quiet hours end.")
    # F099: an owner-facing push is not held for the quiet hours while the owner has written on its channel
    # within this many minutes (0: held until the quiet hours end). A goal session's question or approval request
    # is due at once whatever this is (continuation.ask_push_after).
    f099_quiet_hours_active_grace_minutes: int = Field(default=60, ge=0)
    heartbeat_daily_token_budget: int = Field(
        default=500_000, description="Most tokens the heartbeat's own model calls may use in a day."
    )
    heartbeat_email_enabled: bool = False  # disabled by default — needs IMAP creds
    heartbeat_email_interval: int = 180
    heartbeat_email_imap_host: str = "imap.gmail.com"
    heartbeat_drive_enabled: bool = True
    heartbeat_drive_interval: int = 600  # every 10 minutes
    heartbeat_health_interval: int = Field(default=3600, description="Seconds between two runs of the health check.")
    heartbeat_self_initiated_interval: int = Field(
        default=1800, description="Seconds between two runs of the check for promises and schedules that are due."
    )

    # F034.1: Finding lifecycle
    heartbeat_escalation_low_to_normal_hours: int = 72
    heartbeat_escalation_normal_to_high_hours: int = 24
    heartbeat_escalation_high_realert_hours: int = 12
    heartbeat_escalation_accumulation_threshold: int = 5
    # Known-false-positive rules (JSON, editable without a code change):
    # matching findings are auto-closed at ingest instead of triaged.
    # Missing/invalid file => no rules. Empty string disables.
    heartbeat_known_fp_path: str = "/tmp/nous-workspace/heartbeat/known_false_positives.json"
    # F116: filters of the self-initiated check's pending items (nous/heartbeat/pending_filter.py). Each mode is
    # off, shadow (evaluate and record what it would hide, still emit) or on (hide). Any other text is off, so a
    # mode is plain text rather than a fixed choice. Read once when the check is built: a change needs a restart.
    heartbeat_pending_kind_mode: str = "off"  # L1: rule, preference and person facts; triage and suppression notes
    heartbeat_pending_age_mode: str = "off"  # L4: age caps and facts that read as a question
    heartbeat_pending_supersede_mode: str = "off"  # L3a: superseded or inactive facts
    # L4: how long a status line written by the enumerative extractor counts, and the cap for other facts and for
    # ongoing episodes, in hours.
    heartbeat_pending_snapshot_ttl_hours: int = Field(default=336, ge=24, le=2160)
    heartbeat_pending_fact_max_age_hours: int = Field(default=720, ge=72, le=8760)
    heartbeat_pending_episode_max_age_hours: int = Field(default=720, ge=72, le=8760)

    # F034.3: Self-tuning
    heartbeat_tuning_enabled: bool = False  # off by default until stable
    heartbeat_tuning_interval_hours: int = 168  # weekly
    heartbeat_tuning_min_samples: int = 10

    # F034.5: Dynamic heartbeat checks
    heartbeat_model: str = ""  # Empty = use background_model fallback
    heartbeat_max_dynamic_checks: int = 10
    heartbeat_default_check_timeout: int = 30  # default max seconds per check run
    heartbeat_dynamic_sync_ticks: int = Field(  # re-sync every N ticks (~30 min at 30s tick)
        default=60, description="Heartbeat rounds between two reloads of the checks Nous added itself. 0: never."
    )

    # F035.3: Behavioral drift detection
    drift_detection_enabled: bool = True
    drift_detection_interval: int = 3600

    # Precision plan P4: the hourly memory write-health check (nous/heartbeat/memory_write_health_check.py) and
    # its daily rollup. Its findings go to the dashboard only, never to Telegram.
    memory_write_health_enabled: bool = True

    # Fault detector (decision 28f021a0): detect silent failures in periodic
    # memory processes.  Master flag defaults OFF — land-dark.
    fault_detector_enabled: bool = Field(
        default=False,
        description=(
            "Enable ProcessFaultCheck + RetrievalCanaryCheck heartbeat checks. "
            "Default OFF (land-dark). Flip to true after deploying migration 077."
        ),
    )
    fault_detector_check_interval: int = Field(
        default=3600, ge=60,
        description="Seconds between ProcessFaultCheck runs.",
    )
    fault_detector_sleep_max_gap_hours: int = Field(
        default=48, ge=1,
        description=(
            "Flag if a sleep phase has not completed in this many hours. "
            "The motivating incident (stale_scan silent for 14 cycles) would "
            "have been caught at 48h with typical 3-sleeps/day cadence."
        ),
    )
    fault_detector_consecutive_error_threshold: int = Field(
        default=3, ge=2,
        description="N consecutive error rows for a phase → finding.",
    )
    fault_detector_zero_change_threshold: int = Field(
        default=5, ge=2,
        description=(
            "M consecutive finished-with-zero-changes rows for stale_scan, "
            "when the eligible-fact population is non-zero → finding."
        ),
    )
    fault_detector_ratio_collapse_threshold: float = Field(
        default=0.30, gt=0.0, le=1.0,
        description=(
            "Output/input ratio < this fraction of the 20-run trailing "
            "baseline → finding."
        ),
    )
    fault_detector_ratio_baseline_window: int = Field(
        default=20, ge=5,
        description="Number of runs used to compute the trailing ratio baseline.",
    )
    fault_detector_canary_path: str = Field(
        default="",
        description=(
            "Path to JSONL canary file for RetrievalCanaryCheck. "
            "Empty → canary check is a no-op. "
            "Format: one JSON per line with fields: query, gold_ids, min_recall_at_k."
        ),
    )
    fault_detector_canary_top_k: int = Field(
        default=10, ge=1,
        description="Top-K results checked in the retrieval canary.",
    )
    fault_detector_canary_interval: int = Field(
        default=3600, ge=60,
        description="Seconds between RetrievalCanaryCheck runs.",
    )
    fault_detector_process_log_retention_days: int = Field(
        default=90, ge=0,
        description=(
            "Days to retain process_run_log rows. "
            "0 disables pruning."
        ),
    )

    # F035.4: Context visibility
    context_log_enabled: bool = True
    # The heartbeat's forked runner shares the context logger, so check, triage and
    # callback model calls are logged. Off: forks log nothing (the pre-F107 behaviour).
    context_log_forks_enabled: bool = True
    context_log_full_payload: bool = False
    context_log_ring_size: int = 10
    context_log_max_total: int = 50
    context_log_retention_days: int = 30

    action_check_mode: Literal["off", "watch_only"] = Field(
        default="off",
        description="Watch email and file deletions without changing them and keep the check results for 60 days.",
    )

    # F108: Agent work view, Phase 1 (recording). The log writes one row per tool call (nous_system.tool_call_log)
    # and one per turn (nous_system.agent_turn_log). The reason field asks the model why it calls a tool; it works
    # with or without the log. The caps bound what a row keeps: the call's input, its result preview and the reason.
    tool_call_log_enabled: bool = False
    tool_reason_enabled: bool = False
    tool_call_retention_days: int = 30
    tool_input_max_chars: int = 2000
    tool_result_preview_chars: int = 500
    tool_reason_max_chars: int = 500
    # F108 Phase 3: tool notes. A sleep step reads the tool-call log for tool mistakes that repeat, asks one model call
    # (purpose tool_notes) for at most 8 short notes, and keeps at most 3 per tool and 40 in all. Needs the tool-call log.
    tool_notes_enabled: bool = Field(
        default=False,
        description="During sleep, tool mistakes that repeat in the tool-call log become short notes on the tool.",
    )
    # F108, the model-call numbers: one row per model call (nous_system.model_call_log) with its HTTP attempts
    # (nous_system.model_call_attempt), and one row per minute of embedding or rerank calls.
    model_call_log_enabled: bool = False
    model_call_retention_days: int = 30
    # F120 tool loading, watch only: the owner's card on the Limits and tools screen (mode, kinds of call, core set,
    # stored in nous_system.config) and, in Watch only, a record on each model_call_log row of a switched-on kind of
    # what the call would have left out. Changes no request. Off: the routes answer that it is off, nothing is recorded.
    tool_loading_enabled: bool = False
    # F108, the model-call text: each call's system blocks, messages, tool list and response, redacted, stored once per
    # agent by hash (nous_system.model_text_block) and listed per call (nous_system.model_call_block_ref). Needs the
    # numbers on (the text hangs off the model_call_log row). A block is cut at the cap. A call's refs are kept the
    # retention's days; a block goes once no call references it and no store has used it for an hour.
    model_call_text_enabled: bool = False
    model_call_text_block_max_chars: int = 200000
    model_call_text_retention_days: int = 7

    # The agent loop's numbers. GET /dashboard/loop-numbers says what a finished task, workflow step or goal session
    # costs in tokens and how many finished ones nobody outside the agent checked (nous/api/loop_numbers_dashboard.py);
    # off, it answers {"enabled": false} and reads nothing. The status line adds one short line to each model call of a
    # task, workflow step, scheduled run or continuation turn: the round, the tool calls used and the changes made so
    # far (nous/api/status_line.py). It is sent in that call only, never saved; off, every call is as before.
    loop_numbers_enabled: bool = Field(
        default=False,
        description="The dashboard shows what finished tasks cost in tokens and how many nobody outside checked.",
    )
    status_line_enabled: bool = Field(
        default=False,
        description="Each model call of a background task gets one line with its round, tool calls and changes so "
        "far. Skipped when the call asks for thinking.",
    )

    # F091: Retrieval telemetry. Master flag ships ON — header rows, leg
    # summaries and graph expansions are cheap, and a telemetry system that
    # lands dark measures nothing. The expensive part is the per-candidate
    # array on every turn, so THAT is what the sample rate governs; cost and
    # visibility are separate knobs on purpose.
    retrieval_telemetry_enabled: bool = True
    retrieval_telemetry_candidate_sample_rate: float = 0.1
    retrieval_telemetry_snippet_chars: int = 200
    # The query is a debugging LABEL, not evidence. On the context path it is
    # the raw user message, so storing it untruncated put verbatim user text
    # into a diagnostics table with 14-day retention, readable through an
    # unauthenticated endpoint — a new CLASS of content for these tables
    # (context_log stores counts and ids, never message text).
    retrieval_telemetry_query_chars: int = 500
    # Raised 300 -> 600 by C1, which registers the chunk leg's discard set —
    # the largest population on the path. The live config
    # (NOUS_EPISODE_CHUNK_RECALL_LIMIT=30 with no NOUS_CHUNK_RRF_PENALTY_LIMIT
    # in either .env) gives limit_expanded = 90 per leg, so up to
    # 2*90 - 30 = 150 discards, and that number is CONSTANT because the chunk
    # allotment is deliberately decoupled from the caller's `limit`.
    #
    # It does NOT breach at the default call. Counting real limits at
    # recall_deep's default limit=10: heart survivors <=10, heart cut <=30
    # (2 types x limit*2, since coherent_ranking_enabled strips censor +
    # procedure), 30 served chunks, brain <=10, graph <=15 one-hop or <=40
    # spreading, keyed/exemplar 0 while their flags are off — ~95 typical,
    # ~135 worst. Plus 150 => ~245/~285, under 300.
    #
    # It breaches on three live paths, which is why the value still has to
    # move:
    #   1. `limit` is LLM-chosen over 1..50. Heart and brain scale with it
    #      while the chunk 180 does not: limit=25 => ~300, limit=30 => ~345,
    #      limit=50 => ~445. A model asking for 30 results is ordinary.
    #   2. The C1 acceptance replay runs at candidate_sample_rate=1.0 — so the
    #      instrument's own validation would run on a config that truncates.
    #   3. Every land-dark leg this repo intends to flip: keyed (+8),
    #      keyed_r2 (+8), exemplar (+25), heart_graph_all_types.
    # 600 covers the limit=50 worst case with headroom.
    #
    # What a breach costs, precisely: served items are force-created past the
    # cap by `finalize`, and C1 drains the discards LAST, so the discards are
    # solely what truncates. The damage is that the capture silently becomes a
    # prefix — a gold chunk cut at the merge but past the cap is recorded
    # nowhere and still reads `never_retrieved`, the exact miscount C1 exists
    # to fix — plus `truncated` degrading from anomaly signal to routine.
    #
    # This IS a config change, not a free one, and is stated rather than
    # smuggled: raising it grows the sampled JSONB row (empty-snippet discard
    # dicts are ~300 raw bytes each, TOAST-compressed well below that).
    # `Leg.n_dropped` is exact regardless of this value, so truncation costs
    # identity, never the count.
    retrieval_telemetry_max_candidates: int = 600
    # Live-read fallback only; both dashboard endpoints read Postgres, so this
    # ring has no consumer today. Kept small deliberately — at sample_rate 1.0
    # a 100-deep ring pins 60-100 MB RSS holding candidate arrays nobody reads.
    retrieval_telemetry_ring_size: int = 20
    retrieval_telemetry_retention_days: int = 14

    # F038: DAG Orchestration
    dag_enabled: bool = True

    # F087: durable DAG result delivery. Reaching a terminal status and having
    # the result delivered are separate transitions persisted on
    # execution_dags, so the sweep resumes after a crash or restart. The bus
    # cannot carry this itself — EventBus.emit drops on QueueFull by design.
    dag_result_delivery_enabled: bool = True
    dag_delivery_bus_enabled: bool = Field(
        default=True, description="A finished workflow is also announced to the parts of Nous that listen for it."
    )
    dag_delivery_telegram_enabled: bool = True
    # Costs an LLM turn per finished DAG — opt-in. On timeout or failure the
    # delivery falls back to the deterministic template and still succeeds.
    dag_delivery_agent_summary_enabled: bool = False
    dag_delivery_agent_summary_timeout_seconds: float = Field(
        120.0,
        gt=0,
        description="Bound on the agent-authored DAG summary turn before falling back to the template.",
    )
    dag_delivery_max_attempts: int = Field(
        5,
        ge=1,
        description="Delivery attempts before a DAG is marked delivered with delivery_error set (stops looping, stays visible).",
    )
    dag_delivery_batch_size: int = Field(
        5,
        ge=1,
        description="Max terminal-but-undelivered DAGs drained per tick.",
    )

    # codex P2 round 4: _cancel_heartbeat_check / _cancel_node / skip_and_continue
    # all swallow manage_check(disable) failures with no retry, and once a
    # check-type node reaches a terminal status _poll_awaiting_checks never
    # looks at it again — a transient failure leaks the heartbeat check
    # permanently (worse with urgent=True, exempt from quiet hours). Unlike
    # F087's delivery sweep, disable has no externally-visible side effect
    # (no Telegram push), so retrying it is a harmless no-op and needs no
    # delivered_at-style column or attempt bookkeeping — only a bound on the
    # per-tick query cost, mirroring dag_delivery_batch_size.
    # Max terminal check-nodes with a still-enabled heartbeat check re-swept per tick for disable retry.
    dag_check_reconciliation_batch_size: int = Field(
        20,
        ge=1,
        description="The most finished check steps whose heartbeat check is turned off again in one workflow round.",
    )

    # F087: wall-clock backstop on running nodes. Defaults ON — a node whose
    # underlying primitive is orphaned otherwise stays 'running' forever, which
    # keeps its DAG 'running' forever and permanently consumes one of
    # MAX_ACTIVE_DAGS. Only fires past the node's own timeout plus the grace
    # below, i.e. in an already-broken state.
    dag_node_reaper_enabled: bool = True
    dag_node_timeout_grace_seconds: int = Field(
        300,
        ge=0,
        description="Grace past a node's effective timeout before the reaper fails it, so the subtask executor gets first chance to report its own richer error.",
    )

    # F090.1: execute callback nodes instead of instantly completing them with
    # their own instruction text. Default OFF — this changes the behavior of
    # an existing node type, so it lands dark and is flipped deliberately
    # rather than on deploy. Flip after reading the callback execution stats
    # from the Phase-2 signals block.
    dag_callback_execution_enabled: bool = False

    # Harness Phase 3: approval nodes (park-and-resume). Gates CREATION only —
    # a node already waiting still answers and defaults when this is off.
    dag_approval_nodes_enabled: bool = False
    dag_approval_default_wait_seconds: int = Field(
        86400,
        ge=900,
        description="Time an approval node waits for an answer when its spec sets none.",
    )
    dag_approval_max_wait_seconds: int = Field(
        604800,
        ge=900,
        description="Ceiling on an approval node's wait; clamped at insert.",
    )
    dag_approval_card_grace_seconds: int = Field(
        3600,
        ge=60,
        description=(
            "Backstop added to an approval card's expiry past the node's deadline. "
            ">= 60: a zero expiry is falsy and push_built would store expires_at NULL."
        ),
    )
    dag_max_parked_dags: int = Field(
        20,
        ge=1,
        description="Max live DAGs with an unanswered approval node (parked, or still running "
        "the steps before their question) before a DAG with an approval node is refused.",
    )

    # Harness Phase 2.8: compensation registry. Master switch for snapshot
    # capture, compensator registration, and the review.revert handler.
    compensation_enabled: bool = False
    # Push an action_review surface automatically after a compensable
    # background mutation. Requires compensation_enabled.
    compensation_auto_review_enabled: bool = False
    # Allow approval nodes to default to 'proceed' when all downstream
    # nodes are declared undoable. Requires compensation_enabled and
    # compensation_auto_review_enabled. Also read at the deadline: with it
    # off, a proceed default that is already parked is not applied and the
    # node fails with no answer recorded. The orchestrator reads the
    # settings it was built with, so turning it off takes effect at restart.
    dag_approval_proceed_default_enabled: bool = False

    # Undo journal (nous/undo_journal.py): PASSIVE before-state snapshots of
    # workspace files written by write_file, schedules, dynamic heartbeat
    # checks and runtime heartbeat config, restorable only by the owner over
    # REST. Separate from the compensation layer above: it gates nothing and
    # nothing acts on it unasked. A snapshot failure is logged, never blocks.
    undo_journal_enabled: bool = True
    undo_journal_dir: str = ""  # empty => <workspace_dir>/.nous-undo
    undo_journal_max_entries: int = Field(500, ge=1, description="Undo journal: snapshots kept; oldest pruned first.")
    undo_journal_max_bytes: int = Field(
        50 * 1024 * 1024,
        ge=1024 * 1024,
        description="Undo journal: total bytes kept on disk; oldest pruned first.",
    )

    # F087: act on tokens_consumed, which only becomes non-zero once the
    # accounting wiring lands. Dark by default because the budget branch has
    # never executed in prod — flipping it silently would start cancelling
    # DAGs for anyone who set token_budget casually.
    dag_token_budget_enforcement_enabled: bool = False

    # F064.1: DAG node stall detection. Off by default — opt-in feature flag
    # for the stall-scan + activity-ping plumbing. When false, the orchestrator
    # never reads `last_activity_at` and never marks nodes failed for stall.
    dag_stall_detection_enabled: bool = False
    dag_node_default_stall_timeout: int = Field(
        600,
        ge=0,
        description="Seconds without activity before a running node is marked stalled. 0 disables per-node.",
    )
    dag_node_max_stall_timeout: int = Field(
        3600,
        ge=1,
        description="Hard ceiling for per-DAGNodeSpec.stall_timeout_seconds.",
    )

    # F064.2: per-frame-type concurrency caps on DAG dispatch. Off by default.
    # When false, the orchestrator dispatches all ready nodes in a tick as it
    # always has. When true, `DAGCreateRequest.max_concurrent_by_frame_type`
    # is consulted, with the global env override below taking precedence.
    dag_frame_concurrency_enabled: bool = False
    dag_global_max_concurrent_by_frame: dict[str, int] = Field(
        default_factory=dict,
        description="Operator-level cap dict {frame_type: max_concurrent}. Overrides per-DAG values when set.",
    )

    # F064.3: workspace safety invariants. Off by default. When false,
    # insert-time sanitization is skipped (today's behavior). Read-time
    # containment-assert runs unconditionally as a security boundary — see
    # docs/plans/2026-05-19-f064-symphony-orchestration-adoptions.md §6.
    dag_workspace_safety_enabled: bool = False
    dag_workspace_root: Path = Field(
        default_factory=lambda: Path(tempfile.gettempdir()) / "nous-workspace" / "dag-status",
        description="Resolved-absolute root that every DAG workspace path must be inside. Platform-dependent default via tempfile.gettempdir().",
    )

    # F110: the builtin spec-writing-verify skill (nous/skills/builtin/spec-writing/SKILL.md). On: stored as an
    # active procedure at startup and re-imported when the file changes. Off: an active one is retired at startup.
    spec_skill_enabled: bool = False

    # F064.5: scheduled task continuation (v1 Episode reuse only). Off by
    # default — every fire creates a fresh session_id, today's behavior. When
    # true, schedules with continuation_turns > 0 reuse the prior fire's
    # session_id up to the cap.
    schedule_continuation_enabled: bool = False
    schedule_max_continuation_turns: int = Field(
        50,
        ge=1,
        description="Hard ceiling on Schedule.continuation_turns. Prevents unbounded Episode growth.",
    )

    # F101: per-schedule concurrency_policy / catch_up_policy (migration 091).
    # Off: the scheduler ignores both columns and keeps the F064.5 debounce
    # (a fire with an active run waits, unadvanced, until the run ends).
    schedule_policies_enabled: bool = True
    schedule_catch_up_cap: int = Field(
        3,
        ge=1,
        le=25,
        description="Runs enqueue_missed_with_cap starts for missed slots when a schedule has no catch_up_cap.",
    )
    schedule_active_run_max_age_seconds: int = Field(
        43200,
        ge=60,
        description=(
            "A pending/running DAG a schedule's run created stops counting as that schedule's "
            "active run this long after it was created (a stuck DAG cannot hold a schedule forever)."
        ),
    )
    # Run-level guard: a schedule whose metadata carries ``guard`` runs that command
    # before its run's model turn and completes the run without one when the command
    # certifies there is nothing to do. Off: guards are ignored entirely.
    schedule_guards_enabled: bool = True
    # The commands a guard may run, as a JSON map of name -> shell command
    # (NOUS_SCHEDULE_GUARD_COMMANDS='{"ledger_sweep": "bash /path/sweep.sh"}'). A
    # schedule's metadata.guard only names an entry, so the agent, which can write
    # schedule rows, can never choose what runs. Unset or empty gives no commands;
    # so does invalid JSON or a non-object, with a WARNING; never a boot failure. An
    # entry whose name or command is not a non-empty string is dropped (WARNING).
    schedule_guard_commands: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)

    @field_validator("schedule_guard_commands", mode="before")
    @classmethod
    def _parse_schedule_guard_commands(cls, v: object) -> dict[str, str]:
        """Decode the JSON env string ourselves and drop what is not a usable entry."""
        log = logging.getLogger(__name__)
        if isinstance(v, str):
            if not v.strip():
                return {}
            try:
                v = json.loads(v)
            except ValueError:
                log.warning("NOUS_SCHEDULE_GUARD_COMMANDS is not valid JSON; no guard command is allowed")
                return {}
        if v is None:
            return {}
        if not isinstance(v, dict):
            log.warning("NOUS_SCHEDULE_GUARD_COMMANDS is not a JSON object; no guard command is allowed")
            return {}
        kept = {k: c for k, c in v.items() if isinstance(k, str) and k and isinstance(c, str) and c.strip()}
        if len(kept) != len(v):
            dropped = sorted(repr(k) for k in v if k not in kept)
            log.warning("NOUS_SCHEDULE_GUARD_COMMANDS: dropped entries that are not name -> command: %s", dropped)
        return kept

    # F064.6: work-queue ingress heartbeat check. Off by default. When true,
    # a WorkQueueCheck is registered that polls the configured adapter and
    # emits DAGs for new items, reconciling terminal-state items by cancel-
    # cascading the corresponding DAG.
    work_queue_enabled: bool = False
    work_queue_source: Literal["file_jsonl", "github_issues", "linear"] = "file_jsonl"
    work_queue_interval_seconds: int = Field(
        300,
        ge=30,
        description="Seconds between WorkQueueCheck runs. Sub-30s would hammer the queue/DB.",
    )
    work_queue_file_jsonl_path: str = Field(
        "",
        description="Adapter-specific config: path to JSONL file for file_jsonl source.",
    )
    work_queue_max_dags_per_tick: int = Field(
        5,
        ge=1,
        le=5,
        description="Per-tick admission cap to avoid flooding MAX_ACTIVE_DAGS (=5).",
    )

    @field_validator("dag_global_max_concurrent_by_frame")
    @classmethod
    def _validate_frame_caps(cls, v: dict[str, int]) -> dict[str, int]:
        """F064.2: every per-frame cap must be a positive integer.

        Setting a value to 0 would silently block all DAGs of that frame
        type — exactly the silent-failure shape the reviewer P1 callout
        warned about. Fail fast at Settings init instead.
        """
        for frame, cap in v.items():
            if cap < 1:
                raise ValueError(
                    f"NOUS_DAG_GLOBAL_MAX_CONCURRENT_BY_FRAME['{frame}']={cap} is invalid; values must be >= 1"
                )
        return v

    # F039: Correction Learning Pipeline
    correction_extraction_enabled: bool = Field(
        default=True,
        description="When the owner corrects Nous, keep the lesson as a fact.",
    )

    # F024 Phase 3b: Self-Modifying Rubrics
    rubric_enabled: bool = Field(
        default=True,
        description="Keep a scored rubric of what makes a good answer, for rubric evolution and the dashboard.",
    )
    rubric_outcome_detection_enabled: bool = Field(
        default=True,
        description="When a conversation ends, record whether it went well, for the rubric.",
    )
    rubric_evolution_enabled: bool = Field(
        default=False,
        description=(
            "Adjust the rubric's weights from how conversations turned out, during sleep or when asked "
            "through the API."
        ),
    )  # Phase 1+ — start disabled
    rubric_min_episodes_for_correlation: int = Field(
        default=50,
        description="How many recorded outcomes are needed before the rubric is adjusted.",
    )
    rubric_weight_change_cap: float = Field(
        default=0.05,
        description="The most (0 to 1) one rubric weight may change in one adjustment.",
    )
    rubric_min_dimensions: int = 3
    rubric_max_dimensions: int = 7
    rubric_max_versions_per_week: int = Field(default=1, description="The most new rubric versions made in one week.")
    rubric_outcome_model: str = "claude-haiku-5-5"

    # F047: Actionability classification
    actionability_enabled: bool = True
    actionability_llm_enabled: bool = True
    actionability_model: str = "claude-haiku-5-5"
    actionability_default: bool = False  # Fail-closed on uncertain facts
    actionability_backfill_on_startup: bool = True
    actionability_backfill_token_budget: int = 10_000  # rough Haiku daily cap

    # F055 — Cross-Turn Residual Activation (spec docs/features/F055-...md)
    # Default OFF until eval gate via F051.4 multi_turn_eval validates.
    residual_activation_enabled: bool = Field(
        default=False,
        description="F055 master switch — enable session-scoped residual activation.",
    )
    # F055 — decay function: geometric (decay^t) or power_law (ACT-R style).
    residual_decay_mode: Literal["geometric", "power_law"] = Field(
        default="geometric",
        description=(
            "How carried-over memories fade: by a fixed share each turn (geometric) or along a "
            "slowing curve (power_law)."
        ),
    )
    # F055 — geometric decay base; activation drops by this factor per turn.
    residual_decay_per_turn: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="The share of its strength a carried-over memory keeps each turn when fading is geometric.",
    )
    # F055 — power-law decay exponent (ACT-R default 0.5).
    residual_power_law_alpha: float = Field(
        default=0.5,
        ge=0.0,
        le=2.0,
        description="How fast carried-over memories fade on the slowing curve; higher fades faster.",
    )
    # F055 — drop activations below this floor (prunes long tail).
    residual_activation_floor: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description="Carried-over memories weaker than this are forgotten.",
    )
    # F055 — max activations carried forward per session.
    residual_top_k_carried: int = Field(
        default=20,
        ge=1,
        description="The most memories carried from one turn to the next in a session.",
    )
    # F055 — additive boost on RRF score (applied before F042 CE rerank).
    residual_boost_weight: float = Field(
        default=0.15,
        ge=0.0,
        le=1.0,
        description="How much a carried-over memory is raised in the results.",
    )

    # F050: Multi-query expansion via Haiku (spec §Config)
    query_expansion_enabled: bool = Field(
        default=False,
        description="F050 master switch — expand recall queries via Haiku before hybrid_search.",
    )
    query_expansion_model: str = Field(
        default="claude-haiku-5-5",
        description="F050 — Haiku model used for query expansion.",
    )
    # F050 — per-call Haiku timeout. Blown timeout falls through to [query].
    query_expansion_timeout_seconds: float = Field(
        default=2.0,
        description="How long a search waits for the extra wordings before it goes ahead with the original alone.",
    )
    # F050 — total variants returned including the original.
    query_expansion_max_variants: int = Field(
        default=3,
        description="How many wordings one search tries, counting the original.",
    )
    # F050 — gate threshold; queries with fewer words skip expansion.
    query_expansion_min_words: int = Field(
        default=3,
        description="Searches shorter than this many words are not rephrased.",
    )
    # F050 — sliding-window budget cap on Haiku calls. Breach => fail open + WARN.
    query_expansion_max_per_hour: int = Field(
        default=500,
        description="The most searches rephrased in one hour; past it, searches run with the original wording alone.",
    )
    # C-4. When true, the cross-variant fusion gives the original query weight 0.5 and splits 0.5 evenly across its
    # variants, so the variants together cannot outvote it (with 3 variants and equal weights, a doc at rank 0 in the
    # original only scores below one at rank 10 in all three). False = equal weights, as before.
    query_expansion_original_weighted: bool = Field(
        default=False,
        description=(
            "When on, the original wording counts as much as all the extra wordings together; off, "
            "every wording counts the same."
        ),
    )

    # §2: Haiku-layered three-way epistemic gate (grounded / world_knowledge /
    # abstain). All default OFF (dark-launch); fail-open to softened prose.
    epistemic_gate_enabled: bool = Field(
        default=False,
        description=(
            "§2 master switch — Haiku three-way epistemic routing "
            "(grounded / world_knowledge / abstain). When true, an "
            "EpistemicClassifier tags each turn and ContextEngine injects an "
            "Epistemic Routing instruction sibling to the anti-hallucination "
            "block. Fail-open: timeout/error/budget => softened abstain prose "
            "that PERMITS base-model knowledge. Default OFF."
        ),
    )
    epistemic_gate_model: str = Field(
        default="claude-haiku-5-5",
        description="§2 — Haiku model id for epistemic classification.",
    )
    epistemic_gate_timeout_seconds: float = Field(
        default=2.0,
        description=("§2 — per-call Haiku timeout. Blown timeout fails open to softened prose."),
    )
    epistemic_gate_max_per_hour: int = Field(
        default=500,
        description=("§2 — in-process sliding-window budget cap on Haiku calls. Breach => fail open + WARN-once."),
    )

    # §1: event_date-only recency conflict resolver. Default OFF; inert until
    # NOUS_TEMPORAL_EXTRACTION_ENABLED populates event_date.
    # §1: event_date-only recency conflict resolver. After retrieval, same-subject facts that conflict on a value AND
    # both carry a non-null, DIFFERING event_date are resolved: newer => [current YYYY-MM], older => [superseded YYYY-
    # MM] + down-ranked *0.3 (never deleted). Inert until NOUS_TEMPORAL_EXTRACTION_ENABLED populates event_date.
    # Default OFF.
    recency_resolver_enabled: bool = Field(
        default=False,
        description=(
            "When two facts about the same thing disagree and carry different dates, the newer is "
            "marked current and the older is ranked lower."
        ),
    )
    # §1: difflib SequenceMatcher ratio above which two same-subject facts are treated as the SAME attribute
    # restated/changed (so a differing event_date = supersession). Below this => different attributes => no trigger.
    # Tuned to avoid 'Alice's role' vs 'Alice's city' false conflicts.
    recency_resolver_similarity_floor: float = Field(
        default=0.55,
        ge=0.0,
        le=1.0,
        description=(
            "How alike two facts about one subject must be to count as the same thing restated; lower "
            "finds more conflicts."
        ),
    )

    # F067: Episode chunks (raw transcript chunks alongside lossy fact extraction)
    # and parent episode injection in recall_deep. Both default OFF — opt-in.
    # Validated on LongMemEval per-question isolation methodology (+13pp chunks,
    # +6pp parent episodes). NOT validated on shared-corpus retrieval where
    # cross-topic noise can regress performance. See
    # memory/project_lme_methodology_dependency for details.
    episode_chunks_enabled: bool = Field(
        default=False,
        description=(
            "F067 master switch. When true, episode_summarizer also chunks the raw "
            "transcript and embeds chunks into heart.episode_chunks. Default OFF."
        ),
    )
    # F067 chunk size in chars (sliding window). At least 44.
    # nous.heart.chunking.MIN_TURN_AWARE_CHUNK_SIZE: the turn-aware chunker
    # (episode_chunk_turn_aware) rejects smaller sizes.
    episode_chunk_size: int = Field(
        default=600,
        ge=44,
        description="The size, in characters, of a conversation piece stored for search.",
    )
    # F067 chunk overlap in chars to avoid splitting key tokens.
    episode_chunk_overlap: int = Field(
        default=80,
        description="Characters two neighbouring conversation pieces share, so a word on the edge is in both.",
    )
    # H-7: chunk NEW episodes' transcripts with chunk_transcript (whole turns packed up to episode_chunk_size, a
    # question never split from the start of its answer, role label on every fragment of a long turn; overlap only at
    # hard cuts) instead of the raw chunk_text window. Changes chunk text, count and embeddings, so what the chunk leg
    # retrieves. Existing chunks are not rewritten. Default OFF until the LongMemEval and shared-corpus evals.
    episode_chunk_turn_aware: bool = Field(
        default=False,
        description="Cut a new conversation into whole turns, keeping a question with its answer.",
    )
    episode_chunk_recall_limit: int = Field(
        default=10,
        description=(
            "F067 flat per-leg allotment: the number of chunks the chunk-recall "
            "leg retrieves, independent of the caller's `limit`. Was previously "
            "clamped by min(this, limit * 2), which made values above 2x the "
            "caller's limit silently inert; that clamp is gone. Sibling legs "
            "keyed_fact_leg_k / exemplar_top_k work the same way."
        ),
    )
    heart_rrf_penalty_limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Pins the RRF missing-leg penalty base for the HEART legs "
            "(episodes / facts / procedures), the sibling of "
            "chunk_rrf_penalty_limit. Heart.recall derives its per-type limit "
            "as fetch_limit = limit * 2 (heart.py) and passes it straight to "
            "hybrid_search, where penalty_rank = limit + 1. recall_deep's "
            "`limit` is LLM-controlled over 1..50, so the heart legs' penalty "
            "base swings between 3 and 101 depending on what the model asked "
            "for — every single-leg fact/episode/procedure is rescored by a "
            "parameter that is supposed to control row count only. Set to 20 "
            "to pin it at the value recall_deep's default (limit=10 -> "
            "fetch_limit 20) produces today. Threaded through BOTH merge "
            "layers, since query expansion (ON in prod) stacks a per-variant "
            "_rrf_merge under a cross-variant _rrf_merge_n. None = coupled, "
            "as before. Validated ge=1: the value becomes a divisor term."
        ),
    )
    chunk_rrf_penalty_limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Validated ge=1 (codex P2): the value becomes penalty_rank = this "
            "+ 1, which is then a divisor term as 1/(k + penalty_rank). A "
            "negative value equal to -(k+1) — e.g. -31 at prod's "
            "NOUS_RRF_K=30 — makes that denominator zero and crashes the whole "
            "chunk-recall stage with ZeroDivisionError; other negatives yield "
            "scores outside [0,1] or silently truncate the result list via "
            "scored[:limit]. Rejected at startup instead. "
            "Pins the RRF missing-leg penalty base for the F067 chunk leg, "
            "decoupling it from episode_chunk_recall_limit. _rrf_merge scores "
            "a document absent from one leg at penalty_rank = limit + 1, so "
            "the row-count knob was also a scoring knob: raising it 20 -> 30 "
            "at NOUS_RRF_K=30 drops every single-leg chunk by ~0.029 and "
            "DEMOTED chunks (measured: -0.83 chunks in top-10 per query over "
            "60 queries; 0/60 of the newly admitted chunks reached top-10). "
            "Set to 20 for PARITY with the heart legs: Heart.recall uses "
            "fetch_limit = limit * 2 (heart.py), so at recall_deep's default "
            "limit=10 facts/episodes/procedures are scored against penalty "
            "base 20 — which is also what the chunk leg used before #579. "
            "Values below 20 give chunks an ADVANTAGE over facts, not parity "
            "(base 10 is +0.043 at k=30). None = coupled to the row limit."
        ),
    )
    chunk_hybrid_search_enabled: bool = Field(
        default=False,
        description=(
            "R2 (2026-07-02 MAB audit): RRF-fuse an FTS leg (search_tsv GIN, "
            "provisioned by migration 050 but unconsumed) with the vector leg "
            "in the F067 chunk-recall stage, via the shared "
            "heart.search.hybrid_search helper. Also moves chunk scores from "
            "raw cosine onto the 1/k-normalized RRF [0,1] scale the coherent "
            "heart legs use (F080 deviant-leg renorm). Vector-only chunk "
            "search left 4/5 CR gold chunks at ranks 16-50; the one top-10 "
            "hit was a token-only match — exactly what the FTS leg "
            "generalizes. Land dark; flip after the retrieval A/B gate."
        ),
    )
    # F067 minimum transcript length to chunk (shorter transcripts are skipped).
    episode_chunk_min_transcript_chars: int = Field(
        default=50,
        description="Transcripts shorter than this many characters are not cut into pieces.",
    )

    # ── F069: document-aware ingestion ───────────────────────────────────
    # Distinct from F067 because document bodies (arxiv papers, doc pages,
    # parsed PDF/.docx text) benefit from larger, structure-aware chunks
    # than the dialogue chunker provides. Opt-in surface: the agent calls
    # `ingest_document(content, source_ref)` with text it has already
    # extracted (e.g. via run_python + pypdf).
    # F069 master switch for the ingest_document tool. When false, the tool refuses calls; existing dialogue chunks
    # (F067) are unaffected. Default ON because the tool is opt-in at call time — no auto-classification in v1.
    document_ingest_enabled: bool = Field(
        default=True,
        description="Let Nous store the text of documents it reads, in pieces it can search later.",
    )
    # F069 target chunk size in chars (~250 words).
    document_chunk_size: int = Field(
        default=1500,
        ge=200,
        description="The size, in characters, of a stored document piece.",
    )
    # F069 overlap chars between document chunks.
    document_chunk_overlap: int = Field(
        default=200,
        ge=0,
        description="Characters two neighbouring document pieces share.",
    )
    # F069 minimum doc length to chunk (shorter ingests rejected).
    document_chunk_min_chars: int = Field(
        default=100,
        ge=10,
        description="Documents shorter than this many characters are not stored.",
    )
    recall_include_parent_episodes: bool = Field(
        default=False,
        description=(
            "F067 Phase 2. When true, recall_deep appends up to recall_max_parent_episodes "
            "parent episode summaries to its text output (deduped by source_episode_id). "
            "Validated on per-question isolation only; opt-in for prod."
        ),
    )
    # F067 cap on parent episode summaries appended (deduplicated).
    recall_max_parent_episodes: int = Field(
        default=2,
        description="The most conversations a found fact or piece can bring along with it; 0 adds none.",
    )
    # F067 per-parent-episode summary char truncation.
    recall_parent_episode_truncate: int = Field(
        default=500,
        description="The most characters shown of each added conversation summary.",
    )
    recall_merge_history_enabled: bool = Field(
        default=False,
        description=(
            "K-6. When true, recall_deep lists under each of the top 3 merged facts it returns "
            "the sources a sleep merge (F027 cluster merge, F031 MERGE) built it from, dated by "
            "learned_at. Off: the text is byte-identical."
        ),
    )
    recall_merge_history_max: int = Field(
        default=6,
        ge=1,
        description="K-6 cap on the sources listed per merged fact (newest first; the rest are counted).",
    )

    # recall_deep precision controls (precision plan P1). All off by default: the text is then byte-identical.
    # They act in run_recall_pipeline, so the in-script recall_deep (run_python) and the eval harnesses that
    # call the pipeline get them too; the pre-turn context does not use the pipeline. Unknown names raise, so a
    # typo cannot silently leave a leg or a section as it was.
    recall_deep_disabled_legs: Annotated[list[str], NoDecode] = Field(
        default_factory=list,
        description=(
            "Comma list of recall_deep legs to leave out, by trace entry-leg name (config.RECALL_DEEP_LEGS). "
            "Legs nothing else reads are not run: keyed (both keyed rounds, since round 2 hops from round-1 "
            "hits), keyed_r2, exemplar, graph_expanded (Stage 4: spreading or the 1-hop fallback) and "
            "parent_episode. heart_primary, chunk, heart_graph, heart_graph_memory and brain still run, since "
            "they seed the graph legs, but their rows are dropped before the merge and take no slot (a hidden "
            "heart_primary or chunk row still counts as served for graph_expanded; the keyed leg can still "
            "serve a hidden heart fact). The trace marks each one skip_reason='disabled' and records the hidden "
            "rows as dropped. Empty: every leg as before."
        ),
    )
    # Keep at most this many recall_deep rows (0 = off). The legs score on different scales (graph rows edge weight
    # times decay or activation, keyed rows a fixed band under keyed_fact_leg_score, heart rows RRF, chunk rows their
    # own search score, decisions normalised within the brain leg), so the cut does not re-sort by score: it keeps the
    # first k rows of the pipeline's own final order, which is the merged score sort when rerank_by_score is on
    # (recall_deep with chunks enabled) and stage order otherwise. Only rows the text shows for the call's scope
    # count; a row it hides takes no slot. Applied after the F071, own-session and spreading-budget filters and before
    # the merge-history, fact-source and reactivation steps. recall_deep's limit caps only the heart and brain legs;
    # this caps the served list. Parent episodes are not counted (recall_max_parent_episodes caps them). An empty env
    # value is 0.
    recall_deep_max_items: int = Field(
        default=0,
        ge=0,
        description="The most items a deep recall returns; 0 means no limit.",
    )
    recall_deep_type_min: Annotated[dict[str, int], NoDecode] = Field(
        default_factory=dict,
        description=(
            "Per-type floors for recall_deep_max_items, as 'decision:2,episode:2,chunk:2' (types: "
            "config.RECALL_DEEP_ITEM_TYPES). The first n shown rows of each listed type, in pipeline order, are kept "
            "whenever the cut runs and that many exist (fewer if fewer exist); the remaining slots go to the "
            "other rows in order. When the floors add up to more than max_items, the floors win. No effect "
            "with recall_deep_max_items 0. A type listed twice is an error. A per-type field below that is above 0 "
            "replaces its type's entry here."
        ),
    )
    # The screen's floors for the four types recall_deep serves most; procedure and censor stay env-only (above).
    # Read at each cut, so a change applies on the next recall. Each is 0 (off) by default.
    recall_deep_min_facts: int = Field(
        default=0,
        ge=0,
        description="Fewest facts a capped deep recall keeps, its best-ranked ones; 0 leaves it to the start-up list.",
    )
    recall_deep_min_chunks: int = Field(
        default=0,
        ge=0,
        description="Fewest conversation pieces a capped deep recall keeps, its best-ranked ones; 0 leaves it to the "
        "start-up list.",
    )
    recall_deep_min_decisions: int = Field(
        default=0,
        ge=0,
        description="Fewest decisions a capped deep recall keeps, its best-ranked ones; 0 leaves it to the start-up "
        "list.",
    )
    recall_deep_min_episodes: int = Field(
        default=0,
        ge=0,
        description="Fewest conversations a capped deep recall keeps, its best-ranked ones; 0 leaves it to the "
        "start-up list.",
    )
    recall_deep_section_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(RECALL_DEEP_SECTIONS),
        description=(
            "Order of recall_deep's ranked sections: a comma permutation of heart, graph_decisions, "
            "brain_decisions (default, today's order), or 'ranked': one numbered list in the pipeline's own "
            "order with each row in its usual line form (decision rows tagged [decision]), without session "
            "grouping or date reordering. A reordered text does not open with a blank line. Contradiction "
            "warnings, Parent Episode Context and stored examples stay after the sections."
        ),
    )
    recall_deep_chunk_per_episode_enabled: bool = Field(
        default=False,
        description="Drop a conversation piece that repeats a better-ranked piece of the same conversation in a deep "
        "recall.",
    )
    recall_deep_chunk_repeat_threshold: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="How alike two pieces of one conversation must be before the lower-ranked one counts as a repeat.",
    )
    recall_deep_chunk_per_episode_max: int = Field(
        default=5,
        ge=0,
        description="Most pieces of one conversation a deep recall shows, its best-ranked ones; 0 is no limit.",
    )
    recall_deep_source_dates_enabled: bool = Field(
        default=False,
        description="Show the conversation's date on conversation pieces and conversation summaries in a deep recall.",
    )
    recall_deep_correction_labels_enabled: bool = Field(
        default=False,
        description="Mark an older passage that repeats a replaced fact, and name the newer fact.",
    )
    recall_deep_correction_label_min_similarity: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description="How alike a passage must be to the replaced fact before it is marked as older.",
    )

    # Read at each call by retrieval_pipeline._group_decisions, before recall_deep_max_items.
    recall_deep_decision_grouping_enabled: bool = Field(
        default=False,
        description=(
            "Show a decision found twice once, and near-identical decisions as one line with a count and date range."
        ),
    )
    recall_deep_decision_grouping_threshold: float = Field(
        default=0.90,
        ge=0.5,
        le=1.0,
        description="How similar two decisions must be to share a line; higher groups fewer.",
    )

    @field_validator("recall_deep_disabled_legs", "recall_deep_section_order", mode="before")
    @classmethod
    def _split_recall_deep_list(cls, v: object) -> object:
        """Split the env string ourselves (NoDecode) into its stripped, non-empty names."""
        if isinstance(v, str):
            return [p.strip() for p in v.split(",") if p.strip()]
        return v

    @field_validator("recall_deep_disabled_legs", mode="after")
    @classmethod
    def _validate_recall_deep_disabled_legs(cls, v: list[str]) -> list[str]:
        unknown = [n for n in v if n not in RECALL_DEEP_LEGS]
        if unknown:
            raise ValueError(f"recall_deep_disabled_legs: unknown legs {unknown}; known: {', '.join(RECALL_DEEP_LEGS)}")
        return list(dict.fromkeys(v))

    @field_validator("recall_deep_type_min", mode="before")
    @classmethod
    def _parse_recall_deep_type_min(cls, v: object) -> object:
        """'decision:2,episode:2' -> {"decision": 2, "episode": 2}; a dict passes through to validation."""
        if not isinstance(v, str):
            return v
        out: dict[str, str] = {}
        for part in (p.strip() for p in v.split(",")):
            if not part:
                continue
            name, sep, count = part.partition(":")
            if not sep:
                raise ValueError(f"recall_deep_type_min: {part!r} is not type:count")
            if name.strip() in out:
                raise ValueError(f"recall_deep_type_min: {name.strip()!r} is listed twice")
            out[name.strip()] = count.strip()
        return out

    @field_validator("promise_watcher_since", mode="before")
    @classmethod
    def _empty_promise_watcher_since(cls, v: object) -> object:
        """F111: an empty value (compose's empty passthrough) is unset. Parsing is the watcher's: an unparsable value
        must not stop the process, only the watcher."""
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("promise_gate_classifier_model", "outside_judge_model", mode="before")
    @classmethod
    def _check_job_model(cls, v: object, info: ValidationInfo) -> str:
        if isinstance(v, str):
            name = v.strip()
            if not name:
                return "claude-haiku-5-5" if info.field_name == "promise_gate_classifier_model" else ""
            # A configured model identifier only. The router checks availability and plan grants at use.
            if len(name) <= 100 and re.fullmatch(
                r"claude-[A-Za-z0-9._-]+|(?:ChatGPT|[a-z][a-z0-9_-]{0,30})/[a-zA-Z0-9_][a-zA-Z0-9._:/@+-]*", name
            ):
                return name
        raise ValueError("Choose a Claude model or a server/model from Models.")

    @field_validator("outside_judge_mode", mode="before")
    @classmethod
    def _empty_outside_judge_mode(cls, v: object) -> object:
        """F118: an empty value is off. Any value other than off or shadow is refused at start."""
        return "off" if isinstance(v, str) and not v.strip() else v

    @field_validator("outside_judge_daily_calls", mode="before")
    @classmethod
    def _empty_outside_judge_daily_calls(cls, v: object) -> object:
        """F118: an empty value is the default cap."""
        return 100 if isinstance(v, str) and not v.strip() else v

    @field_validator("outside_judge_second", mode="before")
    @classmethod
    def _empty_outside_judge_second(cls, v: object) -> object:
        """F118: an empty value is no second judge. Any value other than jev is refused at start."""
        return "" if isinstance(v, str) and not v.strip() else v

    @field_validator("outside_judge_jev_model", mode="before")
    @classmethod
    def _validate_outside_judge_jev_model(cls, v: object) -> object:
        """F118: an empty value is the default; anything else must be a versioned id (jev-<major>.<minor>.<patch>),
        so one judge version is one model."""
        if isinstance(v, str) and not v.strip():
            return "jev-1.14.0"
        if not isinstance(v, str) or not re.fullmatch(r"jev-[0-9]+\.[0-9]+\.[0-9]+", v.strip()):
            raise ValueError(f"outside_judge_jev_model must be a versioned id (jev-1.14.0) or empty, got {v!r}")
        return v.strip()

    @field_validator("recall_deep_max_items", mode="before")
    @classmethod
    def _empty_recall_deep_max_items(cls, v: object) -> object:
        """An empty env value is 0 (off), as an empty value is the default for the three sibling settings."""
        return 0 if isinstance(v, str) and not v.strip() else v

    @field_validator("recall_deep_type_min", mode="after")
    @classmethod
    def _validate_recall_deep_type_min(cls, v: dict[str, int]) -> dict[str, int]:
        for name, count in v.items():
            if name not in RECALL_DEEP_ITEM_TYPES:
                raise ValueError(
                    f"recall_deep_type_min: unknown type {name!r}; known: {', '.join(RECALL_DEEP_ITEM_TYPES)}"
                )
            if count < 0:
                raise ValueError(f"recall_deep_type_min[{name!r}]={count} must be >= 0")
        return v

    @field_validator("recall_deep_section_order", mode="after")
    @classmethod
    def _validate_recall_deep_section_order(cls, v: list[str]) -> list[str]:
        if not v:  # an empty env value: today's order
            return list(RECALL_DEEP_SECTIONS)
        if v == ["ranked"] or sorted(v) == sorted(RECALL_DEEP_SECTIONS):
            return v
        raise ValueError(
            f"recall_deep_section_order: {v} is neither 'ranked' nor a permutation of {', '.join(RECALL_DEEP_SECTIONS)}"
        )

    # --- F083 Follow-up Association ---
    # F083 A1 kill-switch. When true, the 'conversation' frame gets a non-zero episode retrieval budget so semantic
    # episode recall fires for follow-ups. Set false to restore episodes=0.
    followup_episode_budget_enabled: bool = Field(
        default=True,
        description="Follow-up messages get room for recalled past conversations.",
    )
    # F083 C1 kill-switch. When true, on the FIRST turn of a new session a deictic/continuation follow-up ('continue
    # what we were doing', 'the second option you mentioned') raises temporal_recency, flipping the episode-budget
    # rescue + temporal_boost.
    followup_deictic_detection_enabled: bool = Field(
        default=True,
        description=(
            "A first message that points back, like \"continue what we were doing\", brings in recent "
            "conversations."
        ),
    )
    # Kill-switch. When true, a turn that starts with a greeting is judged by what follows the greeting, as any turn
    # is (the short-input rule): if that carries a request, the turn is classified and planned as that request alone.
    # Set false to restore the behavior from before this setting was added.
    followup_greeting_request_detection_enabled: bool = Field(
        default=True,
        description="A message that opens with a greeting is judged by the request after it.",
    )
    # F083 C2. When true, inject a static instruction to call recall_deep to resolve a referent before asking the user
    # to clarify.
    recall_before_clarify_prompt: bool = Field(
        default=True,
        description="Tells Nous to search its memory before asking you what a reference means.",
    )
    # F083 A2 (land-dark). When true, on a verified first turn of a new session the temporal tier injects the most-
    # recent episode's FULL summary (+ open_threads) instead of titles. Flip default after local-instance validation.
    followup_first_turn_episode: bool = Field(
        default=False,
        description="On the first message of a new session the latest conversation is shown in full, not by title.",
    )
    # F083 B (land-dark). When true, the episode summarizer extracts an 'open_threads' array (unfinished items / next
    # steps) into structured_summary. Flip default after validation.
    episode_open_threads: bool = Field(
        default=False,
        description="Note the unfinished items and next steps of a conversation in its summary.",
    )

    recall_exclude_context_ids: bool = Field(
        default=False,
        description=(
            "F071. When true, recall_deep filters out items already loaded "
            "into the current turn's system prompt (facts, decisions, "
            "episodes, procedures). Land dark; flip in dev for measurement."
        ),
    )
    # P1.1 (2026-05-25). When true, recall_deep groups Heart Memory section items (facts/chunks/episodes) by source
    # session_id, with section headers ('-- Session abc12345 --'). Helps the LLM synthesize across sessions for multi-
    # session questions. Validated on labeled LME eval; opt-in for prod until A/B confirms.
    session_group_heart_section: bool = Field(
        default=False,
        description="Deep recall groups the memories it finds under the session they came from.",
    )
    graph_adjacency_boost_enabled: bool = Field(
        default=False,
        description=(
            "P2 (2026-05-25). When true, retrieval applies a multiplicative "
            "score boost to candidates connected via brain.graph_edges to "
            "other candidates in the same batch. Inspired by gbrain's "
            "adjacency-aware ranking. Leverages F040 sleep-built edges."
        ),
    )
    graph_adjacency_boost_alpha: float = Field(
        default=0.15,
        description="P2: max boost as a fraction of original score (default 0.15 = +15% for the most-connected candidate).",
    )
    # N3 (2026-08-02): exclude extraction_method='deterministic' edges from the adjacency-boost degree sum, matching
    # the clause its sibling _record_recall_reactivation already carries. Measured on a 60-query prod clone across 4
    # disjoint strata: recall@10 +0.0900 (p=2.7e-5), MRR +0.0239 (p=3.3e-6), nDCG@10 +0.0709 (p=1.2e-6), all strata
    # directionally positive. Framed as removing a known regression: the gain over disabling the boost ENTIRELY is not
    # established (off / filtered / matched-control are statistically tied; only the current unfiltered boost is
    # clearly worst). The MECHANISM is NOT established — the intuitive 'structural stars dominate the degree sum'
    # account was tested and failed (degree concentration 0.511 with vs 0.497 without). Default OFF pending an A/B on
    # a second corpus; watch degree-distribution drift when flipping, since LTP reinforcement plus a degree-based
    # boost is a rich-get-richer loop no frozen-corpus eval can observe.
    graph_adjacency_boost_exclude_deterministic: bool = Field(
        default=False,
        description="When on, links made by fixed rules are left out when ranking results by how connected they are.",
    )
    # Graph fixes 2026-12-13: two results linked by several rows (refines + related_to, both directions) count once,
    # with their heaviest row, instead of the sum of the rows. Off: today's sum.
    graph_adjacency_max_per_pair_enabled: bool = Field(
        default=False,
        description="Two results joined by several links count once, by their strongest link, in the linked boost.",
    )
    # Graph fixes 2026-12-13: a pair with a contradicts edge (either direction) gets no positive link between them in
    # the adjacency boost, one-hop expansion, spreading or the recall touch; with it on, contradiction warnings are
    # checked from each shown end on its own, so a partner reached only by the vetoed link still warns. Off: today.
    graph_contradiction_veto_enabled: bool = Field(
        default=False,
        description="Memories that contradict each other never lift or lead to one another through their other links.",
    )
    # F075 — Temporal fact extraction
    # All flags default OFF for dark-launch consistency (F042/F047/F067/F071 pattern).
    temporal_extraction_enabled: bool = Field(
        default=False,
        description=(
            "F075: include date-anchored event extraction in summarizer + "
            "fact-extractor prompts. When True, the summarizer's candidate_facts "
            "schema accepts an optional event_date field and producer paths "
            "stamp event_date_classified_at on FactInput. Flip after measurement "
            "confirms no regression on existing test suite or LME baseline."
        ),
    )
    temporal_intervals_enabled: bool = Field(
        default=False,
        description=(
            "Bi-temporal facts (W): the extraction prompts also ask for valid_from/"
            "valid_to, so a month or year becomes a span and 'since X' an open "
            "state, the enumerative extractor gets the observation date, and sleep "
            "merges keep dated events verbatim and inherit their sources' interval. "
            "Exact-day dates are a separate switch, temporal_exact_day_dates_enabled. "
            "Needs temporal_extraction_enabled. Off: facts still store mentioned_at "
            "and a dated fact still gets its one-day interval."
        ),
    )
    temporal_exact_day_dates_enabled: bool = Field(
        default=False,
        description=(
            "Store a fact's date only for an exact day and keep facts that name different months or years "
            "apart; works only with the date-span setting on."
        ),
    )
    temporal_supersession_enabled: bool = Field(
        default=False,
        description=(
            "Bi-temporal facts (S): supersession reads event time. A judged conflict "
            "(classifier UPDATE/CONTRADICTION >= 0.8) is still required. Facts whose "
            "intervals share no day coexist and are never judged; when they overlap the "
            "later start wins and the loser's open interval is closed the day before; "
            "a late-arriving fact that started earlier is closed instead and both stay. "
            "Undated pairs keep today's logic, ordered by statement time "
            "(mentioned_at, else learned_at). Off: every supersession path is unchanged."
        ),
    )
    # Bi-temporal read and render (PR3). Three flags so each eval arm changes one variable.
    # Bi-temporal date leg (R): a dated query matches every fact whose valid_from..valid_to interval overlaps the
    # window (an open state matches every later window), not only facts whose event_date falls inside it.
    temporal_read_intervals_enabled: bool = Field(
        default=False,
        description=(
            "A search for a date also finds facts whose stated span overlaps it, and states that have "
            "not ended."
        ),
    )
    # Bi-temporal recency resolver (both copies): when a span or state is involved the interval relation decides (non-
    # overlapping facts coexist with no tag, an overlapping later start is current), two point facts keep the
    # statement-time rule, and statement time is COALESCE(mentioned_at, learned_at).
    temporal_resolver_intervals_enabled: bool = Field(
        default=False,
        description=(
            "When facts cover spans, the spans decide which is current, and facts that do not overlap "
            "sit side by side."
        ),
    )
    temporal_render_enabled: bool = Field(
        default=False,
        description=(
            "Bi-temporal rendering (D): recall_deep and the pre-turn Relevant Facts section show each fact's date "
            "span ([2024-03-10], [2026-02], [since 2024-01-05]) and list dated facts in date order; undated rows "
            "keep their rank order."
        ),
    )
    temporal_said_date_enabled: bool = Field(
        default=False,
        description=(
            "Said-date rendering: with temporal_render_enabled, a fact with no date of its own (no event_date, "
            "valid_from or valid_to) shows the day its conversation was said, ' [said 2026-11-03]', from mentioned_at. "
            "A fact's own date always wins; no mentioned_at, no tag; the order is unchanged. The owner changes it live "
            "on the Settings page."
        ),
    )
    # F075: per-episode cap on date-anchored candidate facts merged across chunks (before FactExtractor). Stable facts
    # stay capped at 5. Default 30 covers BEAM-100K-shaped multi-day projects with daily check-ins.
    candidate_facts_event_limit: int = Field(
        default=30,
        ge=0,
        description="The most dated facts kept from one conversation.",
    )
    # Coverage fix (2026-06-14 audit: 0.70 extraction coverage; status_state 0.54 / dated_event 0.45 / preference 0.36
    # missed). When True, the summarizer appends a coverage-expansion block that extracts queryable specifics (events,
    # status/state, personal facts, named details) beyond reusable engineering knowledge, raises the summary max_tokens,
    # and uses candidate_facts_stable_limit instead of the hardcoded 5. Land dark; flip after the coverage A/B confirms
    # a lift with no QA regression from noise.
    extraction_coverage_broadened: bool = Field(
        default=False,
        description=(
            "Also keep dated events, states and personal details from a conversation, not only lasting knowledge."
        ),
    )
    # S2 hardening (2026-07-02 MAB audit): wrap the transcript/conversation fed to the episode summarizer and knowledge
    # extractor in explicit <transcript>/<conversation> delimiters, append a DATA/INSTRUCTION boundary guard to their
    # prompts, and drop candidate facts that verbatim-echo the extraction prompt itself. Fixes instruction-like input
    # (e.g. 'Please remember the following... (part 1/9)') making the extractor LLM regurgitate its own prompt as facts
    # (observed: 11/11 prompt-echo facts, 0 content facts on a 274k-char ingest). Default ON — kill-switch only.
    extraction_input_hardening_enabled: bool = Field(
        default=True,
        description=(
            "Mark the conversation as data when facts are read from it, so instructions in it are not followed."
        ),
    )
    candidate_facts_stable_limit: int = Field(
        default=15,
        ge=1,
        description=(
            "Per-episode cap on non-dated (stable) candidate facts merged across "
            "chunks. Only consulted when extraction_coverage_broadened is True "
            "(otherwise the legacy hardcoded 5 applies). Mirrors "
            "candidate_facts_event_limit for the stable pool."
        ),
    )
    temporal_backfill_default_token_budget: int = Field(
        default=50000,
        description="F075: default Haiku token cap for backfill script when --token-budget is not supplied.",
    )
    happened_before_relatedness_threshold: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description=(
            "F075: minimum cosine similarity between two same-episode dated facts "
            "before a happened_before edge links them. Date-order alone chained "
            "unrelated events (edge-precision audit 2026-06-13: 0.27). On the prod "
            "sample 0.45 cleanly separated related sequences (>=0.50) from unrelated "
            "co-episode facts (<=0.37). 0 disables the gate (pre-fix date-order-only)."
        ),
    )
    # F075 Layer 3 — Date-window retrieval leg (land-dark; flip after A/B gate)
    date_leg_enabled: bool = Field(
        default=False,
        description="F075 Layer 3: enable the date-window retrieval leg. "
        "Off = byte-identical to today. Land-dark; flip after the A/B gate.",
    )
    date_leg_model: str = Field(
        default="claude-haiku-5-5",
        description="F075 L3: Haiku model for parsing the query's date window.",
    )
    # F075 L3: date-leg retrieval depth (validated).
    date_leg_k: int = Field(
        default=15,
        description="How many facts from the asked dates are added to a search that names a date.",
    )
    # F075 L3: +/- days padding on the parsed window (validated).
    date_leg_pad_days: int = Field(
        default=2,
        description="Days added on each side of the dates a search asks for, 0 for none.",
    )
    # F075 L3: parser timeout; breach fails open to no-date.
    date_leg_timeout_seconds: float = Field(
        default=2.0,
        description="How long a search waits for the date reading before it goes ahead without dates.",
    )
    # F075 L3: per-hour Haiku budget cap on the parser.
    date_leg_max_per_hour: int = Field(
        default=500,
        description=(
            "The most date readings in one hour; at 0 none are made, and past the limit searches go "
            "ahead without dates."
        ),
    )
    # F075 L3: parsed-window in-process cache retention.
    date_leg_cache_ttl_days: int = Field(
        default=30,
        description="How long a reading of a date phrase is kept for reuse; 0 keeps none.",
    )
    date_leg_inline_rrf: bool = Field(
        default=False,
        description=(
            "C-1. When true, the date leg is fused inside the fact search's "
            "vector/keyword RRF as a third list weighted date_leg_rrf_weight "
            "(on the expansion path, inside each variant's merge), instead of "
            "as a second RRF layer over the merged facts. The second layer "
            "caps every fact outside the window at 0.5 + 0.5*k/(k+P) while "
            "other memory types reach 1.0. False = the second layer, as before."
        ),
    )
    # C-1. Weight of the date list when date_leg_inline_rrf is on; the vector and keyword lists keep their split and
    # scores are renormalised so rank 0 in all three lists is 1.0. 0.3 is the keyword list's default share. Up to
    # 2*vector_weight - 1 (0.4 at the default 0.7), a fact outside the window that is first in the vector leg scores
    # at least the second layer's cap. Must be > 0: at 0, in-window facts that neither leg returned would still enter
    # the merge at the all-absent score, so 0 is not off; turn the list off with date_leg_inline_rrf=false.
    date_leg_rrf_weight: float = Field(
        default=0.3,
        gt=0.0,
        description=(
            "How much the date search counts against the meaning-based and word searches when they "
            "are blended."
        ),
    )
    # When true, the heart_graph_neighbors stage expands fact/episode seeds to neighbors of ALL node types (fact,
    # episode, chunk, procedure, decision) instead of decisions only. Required to activate F022 cross-type + F040
    # densification + F070 chunk edges that today have no consumer in retrieval. Opt-in until eval validates on the
    # F051 harness; ships disabled in prod.
    heart_graph_all_types_enabled: bool = Field(
        default=False,
        description="Links are followed from every kind of memory found, not only from decisions.",
    )
    # Recall quality B (2026-12-12): Stage 2 decisions linked to a fact/episode seed are weighed by their own closeness
    # to the request: the inherited score is multiplied by F105's seed_relative gate_factor (seed minimum
    # graph_associative_query_gate_seed_min) before the best path is chosen, so the adjacency boost only multiplies the
    # scaled score. A decision without an embedding keeps factor 1.0 and is counted in the trace. Off: today's scores.
    recall_deep_linked_decision_relevance_enabled: bool = Field(
        default=False,
        description="Decisions found through a link are weighed by how close they are to the request.",
    )
    # Optional hard cutoff on cos(decision, query); 0 = none. Not calibrated: Codex's MiniLM probe put an unrelated
    # linked note at -0.045..0.174 (0.20 dropped it), and F106's 0.31 was tuned on another model. Tune on positive
    # link-only controls in the served eval before raising it.
    recall_deep_linked_decision_min_similarity: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Decisions found through a link and less alike than this to the request are left out; 0 keeps all.",
    )
    # When heart_graph_all_types_enabled is true, this is the per-seed neighbor limit (vs the 2 used by the decision-
    # only path). Higher default reflects the larger candidate pool when all types are surfaced.
    heart_graph_neighbors_per_seed: int = Field(
        default=3,
        description="The most linked memories taken from each starting result when links are followed from every kind.",
    )
    # Graph-neighbor SCORING fix (eval-gated). When false (default), a Path-A graph neighbor scores edge_weight *
    # graph_recall_decay, a hard ceiling of ~0.70 that sits BELOW the vector top-k cutline (~0.72-0.83), so graph-
    # recovered items can never reach top-k and the whole association layer is invisible to recall@k (the F065 dead-
    # end, measured 2026-05-30). When true, a neighbor inherits its SEED's retrieval score discounted by edge
    # confidence (seed_score * edge_weight), putting it on the same scale as the candidate it was reached from so a
    # strong-seed+strong-edge bridge can clear the cutline. Opt-in for eval measurement (mirrors rerank_by_score);
    # prod adoption is a separate regression-gated decision.
    graph_neighbor_seed_score_enabled: bool = Field(
        default=False,
        description=(
            "When on, a memory found by a link scores from the result it came from, so it can rank "
            "among the top results; off, it scores low."
        ),
    )
    # F106 Task 1: associative edges (co_mention, co_occurred; see
    # graph_constants.is_associative) in Path A. The gate runs in Stage 2b of
    # retrieval_pipeline; the multiplier in Brain._neighbors and
    # _score_memory_neighbor. Every default reproduces today's behaviour.
    # F106: when true, Stage 2b (Path A) reads cos(neighbour, query) for each neighbour reached through an associative
    # edge and gates it by graph_associative_query_gate_mode. A missing embedding is neutral; no embedder, an empty
    # query vector or any failure leaves the neighbours ungated.
    graph_associative_query_gate_enabled: bool = Field(
        default=False,
        description="Memories found through co-mention links are weighed by how close they are to the request.",
    )
    graph_associative_query_gate_mode: Literal["raw", "seed_relative"] = Field(
        default="raw",
        description=(
            "F106: raw = drop the neighbour when cos(neighbour, query) is below "
            "graph_associative_query_gate_min_cosine, otherwise keep it unscaled; "
            "seed_relative = scale its score by min(1, max(cos_node, 0) / "
            "max(cos_seed, seed_min)) and drop it when that factor is below drop_below."
        ),
    )
    graph_associative_query_gate_min_cosine: float = Field(
        default=0.31,
        ge=0.0,
        le=1.0,
        description=(
            "F106: raw mode's cutoff on cos(neighbour, query). 0.31 was tuned offline on "
            "text-embedding-3-large at 1536 dimensions; another embedding model needs "
            "its own value."
        ),
    )
    graph_associative_query_gate_seed_min: float = Field(
        default=0.19,
        gt=0.0,
        le=1.0,
        description=(
            "F106: seed_relative mode's smallest denominator (F105's "
            "spreading_query_gate_seed_min value), so a seed with a low or negative "
            "query cosine still gates its neighbours."
        ),
    )
    graph_associative_query_gate_drop_below: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "F106: seed_relative mode drops a gated neighbour whose factor is below "
            "this; 0 scales only."
        ),
    )
    graph_associative_edge_multiplier: float = Field(
        default=1.0,
        gt=0.0,
        le=1.0,
        description=(
            "F106: multiplies an associative edge's weight in Brain._neighbors' fetch "
            "order (which neighbours fill each per-seed LIMIT) and an associative "
            "neighbour's score in _score_memory_neighbor. The stored and returned "
            "edge_weight stay raw. 1.0 leaves both unchanged."
        ),
    )
    # =========================================================================
    # F076 — Co-mention / shared-entity linking (associative graph layer)
    # =========================================================================
    # F076: during sleep, link facts that NAME the same entity (shared mention) independent of embedding cosine — the
    # associative edge the cosine-only graph misses (the Steve Hillage orphan case). Edges are relation='related_to',
    # extraction_method='co_mention'. Default ON (core capability). NOTE: retrieval effect requires the consumers
    # (heart_graph_all_types_enabled / graph_adjacency_boost / graph_neighbor_seed_score) and these edges also raise
    # global graph density (can auto-trip spreading activation).
    comention_linking_enabled: bool = Field(
        default=True,
        description="During sleep, link facts that name the same person, place or thing, even when their words differ.",
    )
    # F076: skip hub entities mentioned in > N facts (noise bound).
    comention_max_degree: int = Field(
        default=10,
        ge=2,
        description="A name found in more facts than this is too common to link on. Not used by the improved linking.",
    )
    # F076: per-fact co-mention edge fan-out cap.
    comention_max_edges_per_node: int = Field(
        default=20,
        ge=1,
        description="The most shared-name links one fact gets in one sleep; with the improved linking, in all.",
    )
    # F076: stored weight of a co-mention edge (raw INSERT, no relation multiplier). Default 0.90 (was 0.80): Path-A's
    # seed-score composition scores a recovered neighbor at seed_score x comention_weight, and the private-fact value
    # harness (scripts/diag/hippo/privfact/) showed 0.80 lands a fully-vector-missed disjoint bridge at rank 11 (one
    # short of top-10) while 0.90 clears the cutline (rank 7) with zero control displacement. Only affects retrieval
    # once the consumer flags (heart_graph_all_types_enabled, graph_neighbor_seed_score_enabled) are on.
    comention_weight: float = Field(
        default=0.90,
        ge=0.0,
        le=1.0,
        description=(
            "How strong (0 to 1) a shared-name link is when recall follows links. With the improved "
            "linking, the strongest a link can be."
        ),
    )
    # F076: minimum normalized entity-phrase length to link on.
    comention_min_entity_chars: int = Field(
        default=6,
        ge=1,
        description="Names shorter than this are not linked on.",
    )
    # F076: max active facts scanned per sleep cycle (most-recent first); safety bound on the O(corpus) pass.
    comention_max_facts_per_cycle: int = Field(
        default=5000,
        ge=1,
        description="The most recent facts scanned for shared names in one sleep. Not used by the improved linking.",
    )
    # F106: co-mention builder v2. Entity frequency and the hub gate are counted over an index of the newest
    # comention_index_max_facts active facts (not the per-cycle window), entities pass a stoplist, the per-fact cap
    # counts a fact's existing co_mention edges, edges are weighted by the rarity of their rarest shared entity, and a
    # bounded maintenance pass deletes or re-weights the builder's own edges. Off: the v1 builder, unchanged.
    comention_v2_enabled: bool = Field(
        default=False,
        description=(
            "Shared-name linking that counts names over a larger index, skips common words and tidies its"
            " own links."
        ),
    )
    # F106: v2 entity index size, the newest N active facts of the agent (replaces comention_max_facts_per_cycle under
    # v2).
    comention_index_max_facts: int = Field(
        default=50000,
        ge=1,
        description="How many of the newest facts the improved shared-name linking indexes.",
    )
    # F106: v2 maintenance bound, the most co_mention edge deletes plus re-weights per cycle. 0 disables maintenance.
    comention_prune_max_per_cycle: int = Field(
        default=2000,
        ge=0,
        description="The most shared-name links removed or reweighted in one sleep. 0 tidies none.",
    )
    # F106: the v2 hub cap, counted over the whole index. Under v2 it replaces comention_max_degree in the qualifying
    # check (so in linking, maintenance and the rarity weight's domain); v1 keeps comention_max_degree.
    comention_v2_max_degree: int = Field(
        default=20,
        ge=2,
        description="With the improved linking, a name found in more indexed facts than this is too common to link on.",
    )
    # F106: a new v2 co_mention link needs the pair's embedding cosine >= this. Inserts only: it never deletes an
    # existing edge or blocks its re-weight. A pair where either fact has no embedding passes.
    comention_min_cosine: float = Field(
        default=0.35,
        ge=0.0,
        le=1.0,
        description=(
            "How alike (0 to 1) two facts must be for the improved linking to add a shared-name link. At "
            "1, it links almost nothing."
        ),
    )
    # =========================================================================
    # Gap-1 Formation — experiential co-occurrence linking (migration 055)
    # =========================================================================
    # Gap-1 formation: during sleep, link facts learned from the SAME source episode (mentioned together in one
    # occasion) with a co-activation edge — the associative link the cosine-only graph misses when two co-experienced
    # facts share no words and aren't semantically near (no-handle case). Edges are relation='co_occurred' (carries
    # the semantics so the agent can contextualise, unlike generic related_to), extraction_method='co_occurrence'.
    # Default OFF (new, opt-in; flip after eval). Retrieval effect needs the consumers (heart_graph_all_types_enabled
    # / graph_neighbor_seed_score / adjacency_boost) AND the recall_deep Graph-Connected Memories formatter section.
    cooccurrence_linking_enabled: bool = Field(
        default=False,
        description="During sleep, link facts learned in the same conversation.",
    )
    # Stored weight of a co_occurred edge (raw INSERT). Default 0.90 mirrors comention_weight — the weight-sweep
    # showed a single co-occurrence needs ~0.8+ to clear the top-10 cutline via Path-A seed-score composition; lower
    # weights rank the neighbour too low for the agent to use. Strengthen-by-use (later) replaces this fixed weight
    # with a learned one.
    cooccurrence_weight: float = Field(
        default=0.90,
        ge=0.0,
        le=1.0,
        description="How strong (0 to 1) a same-conversation link is when recall follows links.",
    )
    # Noise gate: skip episodes that produced more than N facts. A focused conversation co-mentions a few related
    # things; a rambling one touches many unrelated topics — linking all pairs there is noise, not association.
    cooccurrence_max_episode_facts: int = Field(
        default=6,
        ge=2,
        description="Conversations that gave more facts than this are skipped. Not used by the improved linking.",
    )
    # Safety bound: max episodes scanned per sleep cycle (most-recent first).
    cooccurrence_max_episodes_per_cycle: int = Field(
        default=2000,
        ge=1,
        description="The most recent conversations scanned in one sleep.",
    )
    # F106: co-occurrence builder v2. A same-episode pair links only with a thread signal (pair cosine >=
    # cooccurrence_min_cosine, a shared fact_entity_keys key, or enumerated facts within cooccurrence_ordinal_window
    # in one transcript chunk) and cosine below graph_threshold_fact_fact; no episode-size gate, a lifetime per-fact
    # cap, and a bounded maintenance pass over the builder's own edges. Off: the v1 builder, unchanged.
    cooccurrence_v2_enabled: bool = Field(
        default=False,
        description=(
            "Same-conversation linking that links only facts with a sign they belong together, and tidies"
            " its own links."
        ),
    )
    # F106: v2 cosine signal, a same-episode pair with cosine >= this qualifies.
    cooccurrence_min_cosine: float = Field(
        default=0.30,
        ge=0.0,
        le=1.0,
        description=(
            "With the improved linking, two facts this alike (0 to 1) from one conversation are linked. "
            "Raising it removes existing links of this kind; lowering it rebuilds them. At 1, it links "
            "almost nothing."
        ),
    )
    # F106: v2 ordinal signal, two enumerated facts of one transcript chunk (same source_ordinal // 1_000_000) at most
    # this many positions apart qualify.
    cooccurrence_ordinal_window: int = Field(
        default=3,
        ge=0,
        description="With the improved linking, two listed facts at most this many places apart are linked.",
    )
    # F106: v2 lifetime cap on a fact's co_occurrence edges (existing ones count).
    cooccurrence_max_edges_per_fact: int = Field(
        default=10,
        ge=1,
        description="The most same-conversation links one fact gets with the improved linking.",
    )
    # F106: v2 maintenance bound, the most co_occurrence edge deletes plus weight restores per cycle. 0 disables
    # maintenance.
    cooccurrence_prune_max_per_cycle: int = Field(
        default=2000,
        ge=0,
        description="The most same-conversation links removed or restored in one sleep. 0 tidies none.",
    )
    # =========================================================================
    # F070 — Chunk-aware sleep consolidation (v1: edges only, no schema change)
    # =========================================================================
    # F070 (2026-05-25). When true, the sleep-cycle graph backfill (GraphDensifier.backfill_orphan_chunks + the F070.1
    # cross-episode pass) builds graph edges to/from heart.episode_chunks rows. Fixes the gap that chunks have zero
    # edges (audit 2026-05-25 found 1,775 edges, all fact↔fact / procedure↔procedure). Required for adjacency boost
    # and F022 spreading activation to reach chunks. (The EpisodeSummarizer writes chunk ROWS via F067; it never
    # writes chunk edges.)
    chunk_consolidation_enabled: bool = Field(
        default=False,
        description="During sleep, link the stored pieces of conversations to facts and to each other.",
    )
    # F070: max orphan chunks processed per sleep cycle (caps embedding/LLM cost).
    graph_backfill_max_chunks: int = Field(
        default=100,
        description="The most unlinked conversation pieces linked in one sleep.",
    )
    # F070: cosine floor for chunk→fact same-episode edges.
    graph_threshold_chunk_fact: float = Field(
        default=0.55,
        description=(
            "How alike (0 to 1) a conversation piece and a fact from that conversation must be to be "
            "linked. At 1, it links almost nothing."
        ),
    )
    # F070: cosine floor for non-adjacent intra-episode chunk↔chunk edges. Adjacent pairs always linked (sequential
    # edge_type, weight=1.0).
    graph_threshold_chunk_chunk_intra: float = Field(
        default=0.70,
        description=(
            "How alike (0 to 1) two pieces of one conversation must be to be linked, when not next to "
            "each other. At 1, it links almost nothing."
        ),
    )
    graph_threshold_chunk_chunk_cross: float = Field(
        default=0.85,
        description="F070: cosine floor for cross-episode chunk↔chunk dedup edges.",
    )
    # =========================================================================
    # F070.1 — Cross-episode chunk graph edges (extends F070 v1 same-episode)
    # =========================================================================
    graph_threshold_chunk_fact_cross: float = Field(
        default=0.75,
        description=(
            "F070.1: cosine floor for chunk → fact summarized_by edges ACROSS "
            "episodes. Stricter than same-episode (0.55) because cross-episode "
            "is a noisier candidate pool — only strong semantic matches should "
            "bridge sessions."
        ),
    )
    graph_backfill_max_chunks_cross_episode: int = Field(
        default=2000,
        description=(
            "F070.1: per-cycle cap on chunks processed by the cross-episode "
            "backfill (mirrors graph_backfill_max_chunks for v1's same-episode "
            "pass)."
        ),
    )
    # F070.1: HNSW-bounded LIMIT for the cross-episode cosine scan per chunk. Higher = more candidates to threshold-
    # gate; lower = tighter. 20 lands ~5 surviving neighbors per chunk in eval.
    chunk_cross_episode_top_k: int = Field(
        default=20,
        ge=1,
        description=(
            "How many similar pieces of other conversations are looked at for each new piece before "
            "the match cut-off."
        ),
    )
    # J-3: run the F070.1 cross-episode chunk pass in every sleep cycle's graph backfill
    # (GraphDensifier.run_backfill_cycle), not only from scripts/backfill_f070_chunks.py. Also needs
    # chunk_consolidation_enabled and graph_backfill_enabled. Lands dark: the new edges enter Path A at full weight.
    chunk_cross_episode_live_enabled: bool = Field(
        default=False,
        description=(
            "Each sleep links new conversation pieces to similar pieces of other conversations; it "
            "also needs chunk consolidation and the graph backfill, switched on at the server."
        ),
    )
    chunk_cross_episode_live_max: int = Field(
        default=200,
        ge=1,
        description=(
            "J-3: chunks the live cross-episode pass visits per sleep cycle "
            "(the script keeps graph_backfill_max_chunks_cross_episode)."
        ),
    )

    # --- F092 A2UI Companion ---
    # Master flag ships ON, deviating from land-dark convention deliberately:
    # the surface is purely additive (new tables, new routes, one new tool) on
    # a REST layer that is already unauthenticated-behind-oauth2-proxy, and a
    # push surface that lands dark demonstrates nothing — there is no
    # measurement to gate a flip on. Kill switch only.
    a2ui_enabled: bool = Field(
        default=True,
        description=(
            "F092 master switch. Gates the /a2ui routes, the SSE stream, and "
            "push_surface tool registration. When false the routes return 503 "
            "and the tool is not registered."
        ),
    )
    companion_proof_required: bool = Field(
        False,
        description=(
            "On: cards and phone alerts need a paired phone or your sign-in, and other calls are refused. "
            "Off: such calls are answered and noted in the server log."
        ),
    )
    companion_chat_enabled: bool = Field(
        False,
        description=(
            "Chat and Updates in the app. If you use a private Telegram chat, both share one conversation. "
            "Messages older than a year are deleted every day, also while it is off."
        ),
    )
    companion_updates_telegram: bool = Field(
        True,
        description=(
            "Off skips Telegram for reports and results saved in Updates while chat is on. "
            "Warnings still go to Telegram until the app can alert you. Questions and approvals always go to Telegram."
        ),
    )
    # F092: max outbox rows replayed on SSE reconnect before the server gives up and sends a resync control event
    # (client then re-hydrates from snapshots).
    a2ui_outbox_replay_window: int = Field(
        default=500,
        ge=1,
        description=(
            "The most missed updates the companion app gets when it reconnects; past this it reloads every card."
        ),
    )
    a2ui_action_rate_per_minute: int = Field(
        default=30,
        ge=1,
        description=(
            "F092: in-process 60-second sliding window per caller on POST "
            "/a2ui/action (owner, proxy, each paired device, and one shared by "
            "every other caller); POST /a2ui/call counts in the shared one. The "
            "process as a whole is held to four times it. Beyond it: 429."
        ),
    )
    # F092: days a resolved/expired surface row is kept before the sweep deletes it (presentation tier — evidence rows
    # are permanent per spec 6.2). 0 disables deletion.
    a2ui_surface_retention_days: int = Field(
        default=30,
        ge=0,
        description="Days a closed or expired card is kept before it is deleted. 0 keeps it.",
    )
    # F092: hours outbox rows for non-live surfaces are kept before the sweep deletes them (they are undeliverable —
    # reconnect is hydration-first and only live surfaces replay).
    a2ui_outbox_nonlive_retention_hours: int = Field(
        default=24,
        ge=1,
        description="Hours the updates of a card that is no longer open are kept before they are deleted.",
    )
    a2ui_sweep_interval_seconds: int = Field(
        default=900,
        ge=60,
        description=(
            "F092: seconds between surface expiry sweeps (records an "
            "'expired_unanswered' row, expires overdue surfaces, prunes old "
            "rows). The sweep must run unobserved — 'nobody answered' is an "
            "audit fact even when no client ever connects, and it is never "
            "recorded as consent."
        ),
    )
    a2ui_public_base_url: str = Field(
        default="",
        description=(
            "F092: externally reachable base URL (e.g. https://nous.example.com) "
            "prefixed to companion deep links in Telegram notifications. Empty "
            "= links sent as a relative path (visible but not tappable)."
        ),
    )
    a2ui_trust_forwarded_identity: bool = Field(
        default=False,
        description=(
            "F092: record X-Forwarded-User/-Email as the audit actor. Default "
            "OFF — on a directly reachable port ANY caller can set those "
            "headers and forge attribution, which is worse than "
            "'unattributed'. Flip ONLY when an authenticating proxy "
            "(oauth2-proxy) fronts the port and strips client-supplied "
            "forwarding headers."
        ),
    )
    a2ui_compose_enabled: bool = Field(
        default=True,
        description=(
            "F092.1: register the compose_surface tool (ephemeral micro-apps). "
            "Ships ON with the same rationale as a2ui_enabled — a compose path "
            "that lands dark demonstrates nothing, and every output is "
            "validated + grammar-linted before it reaches a client. Kill "
            "switch only."
        ),
    )
    a2ui_compose_model: str = Field(
        default="",
        description=("F092.1: model for the compose_surface LLM call. Empty = fall back to NOUS_BACKGROUND_MODEL."),
    )
    # F092.1: per-round timeout on the compose LLM call. A round runs inside a synchronous /a2ui/call or tool dispatch
    # bounded by NOUS_TOOL_TIMEOUT — keep (repairs+1)*this under that, or the outer cancel swallows the real error.
    # Timeout is terminal (markdown fallback), never a repair round.
    a2ui_compose_timeout_seconds: int = Field(
        default=60,
        ge=5,
        description=(
            "How long one model call may take to compose an app screen. Keep three times this under the tool time "
            "limit."
        ),
    )
    a2ui_compose_max_per_hour: int = Field(
        default=60,
        ge=1,
        description=(
            "F092.1: hourly in-process cap on compose LLM rounds (initial "
            "compose + repairs + every app.refine). Breach is the caller's "
            "error (422/tool error), not a silent fallback. Mirrors the "
            "F050 budget pattern."
        ),
    )
    # F092.1: seconds after composed_at before a micro-app's freshness stamp degrades to amber client-side. Rendering
    # only — nothing server-side fires on this.
    a2ui_app_stale_after_s: int = Field(
        default=3600,
        ge=60,
        description=(
            "How old an app's data may be before the app shows it as stale. Applies to apps composed or refreshed "
            "after the change."
        ),
    )
    a2ui_agent_script_source_enabled: bool = Field(
        default=False,
        description=(
            "F095: register the `agent_script` dashboard source — the agent "
            "writes the code that produces an app's data, it is stored in "
            "app_spec, and refresh re-runs it. This is what makes a dashboard "
            "for a domain with no first-party fetcher LIVE rather than a "
            "compose-time snapshot, with no new code and no new env var. "
            "**Default OFF, land-dark.** The other A2UI switches ship ON as "
            "kill switches because they gate a rendering surface; this one "
            "opens a new EXPOSURE WINDOW — code stored now and re-executed "
            "later on refresh, with nobody in the loop. By the same reasoning "
            "as `NOUS_DAG_CALLBACK_EXECUTION_ENABLED`, a change of that kind "
            "is flipped deliberately by an operator rather than acquired on "
            "deploy, and no measurement of real usage exists yet to size the "
            "impact. The capability argument (the same agent already holds "
            "unrestricted `run_python` and `bash`) is why this is SAFE to "
            "flip, not a reason to flip it for you. Separate from "
            "`NOUS_PROGRAMMATIC_TOOLS_ENABLED` so an operator can stop stored "
            "scripts from re-running without losing interactive `run_python` "
            "— different exposure windows. Memory writes are disabled on this "
            "path regardless of the flag. **Operator note:** source resolution "
            "is budgeted PER PATH. Compose reserves every round the composer "
            "may run (`MAX_REPAIRS + 1`), so at the default 120s tool timeout "
            "there is no room and compose-time scripts fall to a 5s floor — "
            "raise `NOUS_TOOL_TIMEOUT` if you want long ones (prod runs 2000). "
            "`app.refresh` reserves NO LLM time (it re-runs fetchers only) and "
            "keeps the full 45s cap, so a live dashboard that gathers its data "
            "on refresh is unaffected by that squeeze."
        ),
    )
    a2ui_health_db_path: str = Field(
        default="",
        description=(
            "F094: path to the external health SQLite db backing the "
            "`health_series` chart source. Empty ⇒ the source is not "
            "registered (deployments without the health integration simply "
            "lack it). The db + schema are owned by the health integration, "
            "not this repo; the reader is defensive (missing db/table ⇒ an "
            "explicit empty series, never a blank box)."
        ),
    )
    # F092.1: max live micro-app surfaces. On overflow the least-recently-touched app (updated_at — refresh/refine bump
    # it) is resolved with a deleteSurface and a server log line. 'Until you close it' is honored for everything
    # plausibly still in use; it does not mean unbounded accumulation.
    a2ui_page_cards_enabled: bool = Field(
        default=False, description="Let Nous publish and display self-contained HTML pages in the companion.",
    )
    a2ui_page_cards_ask_first: bool = Field(
        default=True, description="Ask before opening a new page, but allow updates to an open page.",
    )
    a2ui_max_live_pages: int = Field(
        default=3, ge=1, le=50, description="Close the least recently updated page when this limit is exceeded.",
    )
    a2ui_page_max_bytes: int = Field(
        default=5_000_000, ge=1, le=5_000_000, description="The largest HTML file Nous may publish, in bytes.",
    )
    a2ui_page_publish_timeout_seconds: int = Field(
        default=300, ge=10, le=900, description="How long Nous can spend checking and publishing a page.",
    )

    a2ui_max_live_apps: int = Field(
        default=8,
        ge=1,
        description="The most apps kept open at once. Past this, the one used least recently is closed.",
    )
    a2ui_agent_actions_enabled: bool = Field(
        default=False,
        description=(
            "F092.2: allow compose_surface to declare agent_actions — footer "
            "buttons that spawn a background agent turn (subtask) which acts "
            "on the stored instruction and updates the app in place via "
            "compose_surface(dedup_key). Default OFF — land-dark: a UI tap "
            "becomes an LLM turn holding tools, executing an instruction "
            "stored earlier with nobody in the loop (same exposure-window "
            "reasoning as NOUS_A2UI_AGENT_SCRIPT_SOURCE_ENABLED and "
            "NOUS_DAG_CALLBACK_EXECUTION_ENABLED: flipped deliberately by an "
            "operator, never acquired on deploy). Actions enter ONLY via the "
            "agent's own tool call — the inner compose LLM cannot author "
            "them, and the footer renders what the SERVER stamped."
        ),
    )
    a2ui_agent_action_timeout_seconds: int = Field(
        default=300,
        ge=30,
        description=(
            "F092.2: seconds an app.act subtask may run before the watcher "
            "marks the action failed on the surface (/meta/actionError) and "
            "clears the pending state. Also the freshness window for the "
            "server-side double-tap guard — a second tap inside it is "
            "rejected, because each tap spawns an LLM turn and "
            "NOUS_SUBTASK_WORKERS is small."
        ),
    )

    a2ui_assets_dir: str = Field(
        default="",
        description=(
            "Persistent directory for agent-hosted companion assets, served "
            "under the existing /dashboard/v2 mount AFTER the image's own "
            "static directory. Empty = <workspace_dir>/companion-assets, "
            "which is inside the workspace volume. It exists because the "
            "only served directory an agent had was the image's dist, and "
            "anything written there is deleted when the container is "
            "recreated — the Italy app lost its photos that way on "
            "2026-09-28. The app's own files always win a name clash, and "
            "this directory serves an ALLOWLIST of media types only (images, "
            "mp4/webm video): it is "
            "agent-writable, persistent and same-origin with /a2ui/action, "
            "so HTML or script from it is refused outright."
        ),
    )

    # --- F097: FCM push for the Android companion -------------------------
    a2ui_push_enabled: bool = Field(
        default=True,
        description=(
            "F097 kill switch for the FCM push leg. Ships ON but is INERT "
            "until both file settings below point at real files — an "
            "unconfigured push service reports itself unconfigured and sends "
            "nothing, so there is nothing to land dark. Push carries a "
            "pointer to a surface that is already durable, so the failure "
            "mode of the whole leg is a missed notification, never lost "
            "state. Whether a pushed card also sends its Telegram message at "
            "once is NOUS_A2UI_TELEGRAM_NOTIFY_ENABLED."
        ),
    )
    a2ui_telegram_notify_enabled: bool = Field(
        default=True,
        description=(
            "F097 follow-up: send the one-line '[companion]' Telegram ping "
            "for notifying cards. Set false once the Android push leg is "
            "proven, to stop duplicate alerts. Telegram is still used as a "
            "FALLBACK for any card that would not be pushed (push disabled "
            "or unconfigured) and for one whose push no phone accepted, so "
            "turning this off never silences a card that is still open. "
            "Scope: only the card ping — chat replies, files, heartbeat and "
            "DAG deliveries are unaffected."
        ),
    )
    a2ui_fcm_service_account_file: str = Field(
        default="",
        description=(
            "F097: path INSIDE THE CONTAINER to the Firebase service-account "
            "JSON used to mint FCM OAuth tokens. Empty = push not configured "
            "(the config endpoint reports why and the send path is a no-op). "
            "Mount it read-only; it is a credential and never leaves the "
            "server — the app is served only the four public client values."
        ),
    )
    a2ui_fcm_google_services_file: str = Field(
        default="",
        description=(
            "F097: path INSIDE THE CONTAINER to the console's "
            "google-services.json. The server selects the client matching "
            "NOUS_A2UI_ANDROID_PACKAGE and serves its four public values to "
            "the app at GET /a2ui/push/config, so one generic APK works "
            "against any Firebase project and the public repo ships no "
            "project config. Changing projects takes effect on the app's "
            "next process start."
        ),
    )
    a2ui_android_package: str = Field(
        default="us.fatykhov.nous.companion",
        description=(
            "F097: the Android applicationId. Must equal the app's, or the "
            "google-services.json client lookup finds nothing and FCM's "
            "restricted_package_name rejects every send."
        ),
    )
    # F097: overall bound on one push fan-out across all registered installations. One unreachable phone must not hold
    # the others.
    a2ui_push_timeout_seconds: int = Field(
        default=10,
        ge=1,
        description=(
            "How long one round of phone notifications may take, so one phone that does not answer does not hold the "
            "others."
        ),
    )
    browser_task_enabled: bool = Field(
        default=False,
        description="F100: register the browser_task tool (isolated browser-use loop on headless Chromium).",
    )
    browser_task_model: str = Field(
        default="claude-sonnet-5-6",
        description=(
            "F100: the browser loop's own model, never the caller's. Must support browser_toolset_20260801 "
            "(nous/browser/loop.py SUPPORTED_MODELS); any other value makes every call fail with that message."
        ),
    )
    browser_task_max_steps: int = Field(
        default=30, ge=1, description="F100: cap on model turns per browser_task call."
    )
    browser_task_timeout_seconds: float = Field(
        default=110,
        gt=0,
        description="F100: wall-clock limit per call; clamped to NOUS_TOOL_TIMEOUT minus 25s (teardown room: 4 close steps of 5s, plus 5s), which cancels any tool.",
    )
    # Task scoring v4 (read by the scoring job, python -m nous.observability.task_score_job, not by the agent)
    scorer_agent_logins: str = Field(
        default="",
        description=(
            "Comma-separated GitHub logins the agent opens pull requests as. The scoring job verifies a node's PR "
            "check against GitHub: credit needs a PR opened by one of these logins and merged by one of "
            "NOUS_SCORER_MERGER_LOGINS. Empty turns that verification off."
        ),
    )
    scorer_merger_logins: str = Field(
        default="",
        description=(
            "Comma-separated GitHub logins whose merge confirms the agent's pull request (the owner). An allowlist: "
            "a merge by the agent, by any [bot] login or by anyone else earns nothing. Empty turns PR verification off."
        ),
    )
    scorer_github_token: str = Field(
        default="",
        description=(
            "Optional read-only GitHub token for the scoring job's PR verification (higher rate limit). Empty reads "
            "anonymously, which works for public repositories. Give it to the scorer service only, never the agent."
        ),
    )
    # The owner's weekly spot check of completion checks (nous/audits/check_audit.py)
    check_audit_enabled: bool = Field(
        default=False,
        description=(
            "Push one companion card a week (Mondays, from 09:00 UTC) listing a random sample of subtasks finished "
            "in the last 7 days whose own DAG node check passed, for the owner to mark Right or Wrong. Needs the "
            "companion (NOUS_A2UI_ENABLED)."
        ),
    )
    check_audit_size: int = Field(
        default=5,
        ge=1,
        description="Most items on the weekly spot-check card; fewer when fewer subtasks qualify.",
    )
    browser_task_proxy_port: int = Field(
        default=18181,
        gt=1024,
        le=65535,
        description=(
            "F100: fixed 127.0.0.1 port of the browser egress proxy when Chromium runs as nous-browser; the "
            "kernel egress rule lets that user connect only here. One browser task runs at a time."
        ),
    )
    browser_task_require_egress_firewall: bool = Field(
        default=True,
        description=(
            "F100: refuse to start the browser unless the iptables owner-match egress filter for nous-browser is "
            "installed and verified (needs cap_add NET_ADMIN). False runs without it."
        ),
    )
    a2ui_push_max_installations: int = Field(
        default=10,
        ge=1,
        description=(
            "F097: registered installations per agent. A bound on accidental "
            "growth, not access control — that is `companion_proof_required`. "
            "An installation without a token (new, or its token was cleared) "
            "gets 409 beyond the cap."
        ),
    )

    @model_validator(mode="after")
    def _detect_explicit_overrides(self) -> "Settings":
        object.__setattr__(self, "_compaction_threshold_explicit", "compaction_threshold" in self.model_fields_set)
        object.__setattr__(self, "_keep_recent_explicit", "keep_recent_tokens" in self.model_fields_set)
        return self

    @model_validator(mode="after")
    def _resolve_lineage_write_dirs(self) -> "Settings":
        """Drop, with a WARNING, a NOUS_F099_LINEAGE_WRITE_DIRS entry that already resolves out of place at load
        (``lineage_write_dir_resolved``); tool_policy resolves the rest again at every call."""
        kept = []
        for entry in self.f099_lineage_write_dirs:
            _, problem = lineage_write_dir_resolved(self.workspace_dir, entry)
            if problem is None:
                kept.append(entry)
            else:
                logging.getLogger(__name__).warning("NOUS_F099_LINEAGE_WRITE_DIRS: dropped %r: %s", entry, problem)
        object.__setattr__(self, "f099_lineage_write_dirs", kept)
        return self

    @model_validator(mode="after")
    def _validate_intentions_dependency(self) -> "Settings":
        """F099 §5: intentions close through the F098 inbox writers and
        reconciler. Without the inbox they would never leave 'pending', so the
        flag is forced off, loudly."""
        if self.intentions_enabled and not self.result_inbox_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_INTENTIONS_ENABLED=true needs NOUS_RESULT_INBOX_ENABLED=true; intentions stay OFF."
            )
            object.__setattr__(self, "intentions_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_temporal_intervals_dependency(self) -> "Settings":
        """Bi-temporal facts: W extends the F075 prompts, which are only sent with
        temporal_extraction_enabled, so W alone would do nothing. Forced off, loudly."""
        if self.temporal_intervals_enabled and not self.temporal_extraction_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_TEMPORAL_INTERVALS_ENABLED=true needs NOUS_TEMPORAL_EXTRACTION_ENABLED=true; "
                "temporal intervals stay OFF."
            )
            object.__setattr__(self, "temporal_intervals_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_temporal_supersession_dependency(self) -> "Settings":
        """Bi-temporal facts: under S a late-arriving fact is closed and both facts
        stay, so the reader sees two values for one slot; only D's date labels tell
        them apart. Forced off, loudly, without D."""
        if self.temporal_supersession_enabled and not self.temporal_render_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_TEMPORAL_SUPERSESSION_ENABLED=true needs NOUS_TEMPORAL_RENDER_ENABLED=true; "
                "temporal supersession stays OFF."
            )
            object.__setattr__(self, "temporal_supersession_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_continuation_dependency(self) -> "Settings":
        """F099 §5: a continuation needs the intentions its results belong to.
        Runs after _validate_intentions_dependency, so an intentions flag forced
        off by a missing inbox forces this off too."""
        if self.continuation_enabled and not self.intentions_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_CONTINUATION_ENABLED=true needs NOUS_INTENTIONS_ENABLED=true; continuation stays OFF."
            )
            object.__setattr__(self, "continuation_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_intention_cards_dependency(self) -> "Settings":
        """F099 Phase 3a: the cards are companion surfaces of a running continuation."""
        if self.intention_cards_enabled and not (self.continuation_enabled and self.a2ui_enabled):
            logging.getLogger(__name__).warning(
                "NOUS_INTENTION_CARDS_ENABLED=true needs NOUS_CONTINUATION_ENABLED=true and NOUS_A2UI_ENABLED=true; "
                "the intention cards stay OFF."
            )
            object.__setattr__(self, "intention_cards_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_intention_calibration_dependency(self) -> "Settings":
        """F099 Phase 3d: grading an arrival needs the arrivals a continuation writes."""
        if self.intention_calibration_enabled and not self.continuation_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_INTENTION_CALIBRATION_ENABLED=true needs NOUS_CONTINUATION_ENABLED=true; calibration stays OFF."
            )
            object.__setattr__(self, "intention_calibration_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_goals_dependency(self) -> "Settings":
        """F114: a goal session is a continuation chain whose first step is a subtask. Runs after the
        continuation validator, so a continuation flag forced off forces this off too."""
        if not self.goals_enabled:
            return self
        needed = {
            "NOUS_CONTINUATION_ENABLED": self.continuation_enabled,
            "NOUS_INTENTIONS_ENABLED": self.intentions_enabled,
            "NOUS_RESULT_INBOX_ENABLED": self.result_inbox_enabled,
            "NOUS_SUBTASK_ENABLED": self.subtask_enabled,
        }
        missing = [f"{name}=true" for name, on in needed.items() if not on]
        if missing:
            logging.getLogger(__name__).warning(
                "NOUS_GOALS_ENABLED=true needs %s; goals stay OFF.", " and ".join(missing)
            )
            object.__setattr__(self, "goals_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_goals_pacing_dependency(self) -> "Settings":
        """Goal pacing counts a once-a-day goal's sessions by the day of one time zone: it needs goals and a zone that
        loads. Runs after the goals validator, so goals forced off force this off too. The zone is not read while the
        flag is off."""
        if not self.goals_pacing_enabled:
            return self
        # The zone is checked here as nous.goals.pacing.zone reads it (this module does not import the goals package).
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            known = bool(self.goals_timezone) and ZoneInfo(self.goals_timezone) is not None
        except (ZoneInfoNotFoundError, ValueError, OSError):  # not a zone, a malformed name, or a directory of zones
            known = False
        needed = {
            "NOUS_GOALS_ENABLED=true": self.goals_enabled,
            "NOUS_GOALS_TIMEZONE (a time zone such as America/New_York)": known,
        }
        missing = [name for name, on in needed.items() if not on]
        if missing:
            logging.getLogger(__name__).warning(
                "NOUS_GOALS_PACING_ENABLED=true needs %s; goal pacing stays OFF.", " and ".join(missing)
            )
            object.__setattr__(self, "goals_pacing_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_tool_guard_dependency(self) -> "Settings":
        """F115: the tool guard is part of the autonomy settings."""
        if self.tool_guard_enabled and not self.autonomy_settings_enabled:
            logging.getLogger(__name__).warning(
                "NOUS_TOOL_GUARD_ENABLED=true needs NOUS_AUTONOMY_SETTINGS_ENABLED=true; the tool guard stays OFF."
            )
            object.__setattr__(self, "tool_guard_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_goal_tool_grants_dependency(self) -> "Settings":
        """F115 per-goal tools: a grant is for a goal's sessions, and the tool guard's holds are what keep a granted
        tool off when the owner switches it off or the host locks it. Runs after the goals and tool guard
        validators, so a flag they forced off forces this off too."""
        if not self.goal_tool_grants_enabled:
            return self
        needed = {
            "NOUS_GOALS_ENABLED": self.goals_enabled,
            "NOUS_AUTONOMY_SETTINGS_ENABLED": self.autonomy_settings_enabled,
            "NOUS_TOOL_GUARD_ENABLED": self.tool_guard_enabled,
        }
        missing = [f"{name}=true" for name, on in needed.items() if not on]
        if missing:
            logging.getLogger(__name__).warning(
                "NOUS_GOAL_TOOL_GRANTS_ENABLED=true needs %s; goal tool grants stay OFF.", " and ".join(missing)
            )
            object.__setattr__(self, "goal_tool_grants_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_goal_commands_dependency(self) -> "Settings":
        """The owner lets a goal run any command through the owner's routes: it needs what per-goal tool grants need,
        the grants themselves, the chat routes refusing a call that carries no proof (``enforce``), and both owner
        digests. Runs after the goal tool grants validator, so a flag it forced off forces this off too. One warning
        names everything missing."""
        if not self.goal_commands_enabled:
            return self
        from nous.api.owner_guard import secret_digest

        needed = {
            "NOUS_GOALS_ENABLED=true": self.goals_enabled,
            "NOUS_AUTONOMY_SETTINGS_ENABLED=true": self.autonomy_settings_enabled,
            "NOUS_TOOL_GUARD_ENABLED=true": self.tool_guard_enabled,
            "NOUS_GOAL_TOOL_GRANTS_ENABLED=true": self.goal_tool_grants_enabled,
            "NOUS_OWNER_ENTRY_MODE=enforce": self.owner_entry_mode == "enforce",
            "NOUS_OWNER_ROUTE_SECRET_SHA256 (a SHA-256 digest)": secret_digest(self.owner_route_secret_sha256) != "",
            "NOUS_MCP_CLIENT_UI_SECRET_SHA256 (a SHA-256 digest)": secret_digest(self.mcp_client_ui_secret_sha256)
            != "",
        }
        missing = [name for name, on in needed.items() if not on]
        if missing:
            logging.getLogger(__name__).warning(
                "NOUS_GOAL_COMMANDS_ENABLED=true needs %s; running any command stays OFF.", " and ".join(missing)
            )
            object.__setattr__(self, "goal_commands_enabled", False)
        return self

    @model_validator(mode="after")
    def _validate_skip_unchanged_query_mode(self) -> "Settings":
        """A keyword bag is shared by distinct questions ("what did we decide
        about X?" and "... about Y?" both bag to ``decide``), so skipping on an
        unchanged bag would drop the memory of a new question."""
        if self.context_skip_unchanged_query and self.context_query_mode != "conditional":
            logging.getLogger(__name__).warning(
                "NOUS_CONTEXT_SKIP_UNCHANGED_QUERY=true needs NOUS_CONTEXT_QUERY_MODE=conditional; the skip stays OFF."
            )
            object.__setattr__(self, "context_skip_unchanged_query", False)
        return self

    @model_validator(mode="after")
    def _validate_continuation_timing(self) -> "Settings":
        """A lease shorter than the turn would release a claim under a live
        turn, and a max wait below the debounce could never be reached. Hard
        errors at any flag value (like _validate_keepalive): both are cheap to
        get right and unsafe to get wrong."""
        if self.continuation_turn_timeout_seconds > self.continuation_lease_seconds - 60:
            raise ValueError(
                "NOUS_CONTINUATION_TURN_TIMEOUT_SECONDS must be at least 60 s below NOUS_CONTINUATION_LEASE_SECONDS "
                f"({self.continuation_turn_timeout_seconds} > {self.continuation_lease_seconds} - 60)"
            )
        if self.continuation_max_wait_seconds < self.continuation_debounce_seconds:
            raise ValueError(
                "NOUS_CONTINUATION_MAX_WAIT_SECONDS must not be below NOUS_CONTINUATION_DEBOUNCE_SECONDS "
                f"({self.continuation_max_wait_seconds} < {self.continuation_debounce_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _validate_query_gate_anchors(self) -> "Settings":
        """F105: quantile mode divides by q_hi - q_lo."""
        if self.spreading_query_gate_q_lo >= self.spreading_query_gate_q_hi:
            raise ValueError(
                "NOUS_SPREADING_QUERY_GATE_Q_LO must be below NOUS_SPREADING_QUERY_GATE_Q_HI "
                f"({self.spreading_query_gate_q_lo} >= {self.spreading_query_gate_q_hi})"
            )
        return self

    @model_validator(mode="after")
    def _validate_keepalive(self) -> "Settings":
        if self.keepalive_interval >= self.tool_timeout:
            raise ValueError(
                f"keepalive_interval ({self.keepalive_interval}) must be < tool_timeout ({self.tool_timeout})"
            )
        return self

    @model_validator(mode="after")
    def _validate_programmatic_tools_timeout(self) -> "Settings":
        """run_python's own deadline must expire before the dispatcher's.

        `_dispatch_with_keepalive` wraps EVERY tool in
        `asyncio.wait_for(..., tool_timeout)`. If the inner deadline is not
        strictly smaller, the outer cancel fires first: the model gets a generic
        tool timeout instead of the script's own error.

        A cross-field validator, not a test on the defaults — the defaults are
        90 and 120, but an operator setting only `NOUS_TOOL_TIMEOUT=60` would
        otherwise invert the pair with no error anywhere.

        Raises ONLY when the operator explicitly asked for both values, i.e.
        asked for something incoherent. When `programmatic_tools_timeout` is
        still the default it is CLAMPED instead, because raising would turn
        `NOUS_TOOL_TIMEOUT=60` — a valid setting before this field ever grew a
        90s default, and one nobody paired with a run_python override — into a
        refusal to boot on upgrade. A hard startup break is far worse than the
        silent inversion this guard exists to prevent. Deliberately unlike
        `_validate_keepalive` above, whose default (10) sits below any plausible
        `tool_timeout` and so cannot trip accidentally; 90 can.

        Clamping degrades to LESS script budget, never to a wrong reading, and
        says so at WARNING.
        """
        # `run_python` answers up to GRACE after its own limit. Validating the
        # nominal value alone would pass `programmatic_tools_timeout=119,
        # tool_timeout=120`, where the outer cancel can still win.
        # With run_python disabled the invariant has no runtime consumer, so
        # enforcing it would refuse startup — or clamp — over a dormant field.
        # A guard is only worth a boot failure where the thing it guards runs.
        if not self.programmatic_tools_enabled:
            return self

        grace = PROGRAMMATIC_TOOLS_TIMEOUT_GRACE_SECONDS
        if self.programmatic_tools_timeout + grace < self.tool_timeout:
            return self

        if "programmatic_tools_timeout" in self.model_fields_set:
            raise ValueError(
                f"programmatic_tools_timeout ({self.programmatic_tools_timeout}) "
                f"plus the {grace}s dispatch grace must be < tool_timeout "
                f"({self.tool_timeout}); otherwise the dispatcher cancels "
                "run_python before its own deadline fires"
            )

        clamped = int(self.tool_timeout - grace - 1)
        if clamped < 1:
            # Degenerate: the field floor is ge=1, so with tool_timeout <= 1
            # there is no value satisfying both bounds. Refuse rather than
            # clamp to a value that still violates the invariant — a clamp that
            # does not restore the property it exists to enforce is worse than
            # an error, because everything downstream then trusts it.
            raise ValueError(
                f"tool_timeout ({self.tool_timeout}) leaves no room for "
                f"programmatic_tools_timeout, which must be >= 1 and, with the "
                f"{grace}s dispatch grace, strictly less than tool_timeout"
            )
        logging.getLogger(__name__).warning(
            "programmatic_tools_timeout default (%d) >= tool_timeout (%d); "
            "clamping to %d so the dispatcher cannot cancel run_python before "
            "its own deadline. Set NOUS_PROGRAMMATIC_TOOLS_TIMEOUT explicitly "
            "to silence this, or raise NOUS_TOOL_TIMEOUT.",
            self.programmatic_tools_timeout,
            self.tool_timeout,
            clamped,
        )
        object.__setattr__(self, "programmatic_tools_timeout", clamped)
        return self

    @model_validator(mode="after")
    def _validate_compaction(self) -> "Settings":
        if self.tool_soft_trim_head + self.tool_soft_trim_tail >= self.tool_soft_trim_chars:
            raise ValueError(
                f"tool_soft_trim_head ({self.tool_soft_trim_head}) + "
                f"tool_soft_trim_tail ({self.tool_soft_trim_tail}) must be < "
                f"tool_soft_trim_chars ({self.tool_soft_trim_chars})"
            )
        return self

    @model_validator(mode="after")
    def _validate_pruning_tiers(self) -> "Settings":
        if self.tool_metadata_degrade_after >= self.tool_hard_clear_after:
            raise ValueError(
                f"tool_metadata_degrade_after ({self.tool_metadata_degrade_after}) "
                f"must be < tool_hard_clear_after ({self.tool_hard_clear_after})"
            )
        return self

    @model_validator(mode="after")
    def _validate_thinking(self) -> "Settings":
        if self.thinking_mode == "manual":
            if self.thinking_budget < 1024:
                raise ValueError("thinking_budget must be >= 1024 (API minimum)")
            if self.thinking_budget >= self.max_tokens:
                raise ValueError(
                    f"thinking_budget ({self.thinking_budget}) must be < "
                    f"max_tokens ({self.max_tokens}). Increase max_tokens."
                )
        return self

    @model_validator(mode="after")
    def _validate_dag_timeouts(self) -> "Settings":
        if self.dag_node_default_timeout > self.dag_node_max_timeout:
            raise ValueError(
                f"dag_node_default_timeout ({self.dag_node_default_timeout}) must be <= "
                f"dag_node_max_timeout ({self.dag_node_max_timeout})"
            )
        return self

    @model_validator(mode="after")
    def _validate_dag_approval_waits(self) -> "Settings":
        if self.dag_approval_default_wait_seconds > self.dag_approval_max_wait_seconds:
            raise ValueError(
                f"dag_approval_default_wait_seconds ({self.dag_approval_default_wait_seconds}) "
                f"must be <= dag_approval_max_wait_seconds ({self.dag_approval_max_wait_seconds})"
            )
        return self

    @model_validator(mode="after")
    def _validate_compensation_dependencies(self) -> "Settings":
        """Phase 2.8: proceed-default and auto-review require compensation to be wired.

        An unanswered approval silently proceeding is only safe when every
        downstream side effect can be reverted — which requires compensation_enabled.
        Refusing here prevents shipping a flag that claims undo safety it doesn't have.
        """
        if self.dag_approval_proceed_default_enabled and not self.compensation_enabled:
            raise ValueError(
                "dag_approval_proceed_default_enabled=True requires compensation_enabled=True "
                "(an unanswered approval may only proceed when side effects are revertible)"
            )
        if self.compensation_enabled and not (self.execution_ledger_persist_enabled and self.a2ui_enabled):
            # A snapshot is keyed by its durable ledger row, and the only way
            # to revert is the A2UI review.revert action: without either,
            # compensation captures nothing reversible, and a proceed-default
            # approval would let "undoable" mutations through with no undo.
            raise ValueError(
                "compensation_enabled=True requires execution_ledger_persist_enabled=True "
                "(snapshots are linked to ledger entry IDs) and a2ui_enabled=True "
                "(review.revert is the revert path)"
            )
        if self.compensation_auto_review_enabled and not self.compensation_enabled:
            raise ValueError("compensation_auto_review_enabled=True requires compensation_enabled=True")
        if self.dag_approval_proceed_default_enabled and not self.compensation_auto_review_enabled:
            # The auto action_review card is the only surface that offers
            # review.revert for a background mutation: without it an approval
            # that proceeded by default leaves nothing the user can undo from.
            raise ValueError(
                "dag_approval_proceed_default_enabled=True requires compensation_auto_review_enabled=True "
                "(the review card is how a user reverts what a proceed-default let through)"
            )
        return self

    @model_validator(mode="after")
    def _validate_dag_stall_timeouts(self) -> "Settings":
        """F064.1: stall ≤ wall-clock invariant.

        Only enforced when stall detection is opted in. Today's default
        (stall=600, wall=600, max_stall=3600, max_wall=7200) is mutually
        consistent so a fresh-DB startup with defaults passes.
        """
        if not self.dag_stall_detection_enabled:
            return self
        if self.dag_node_default_stall_timeout > self.dag_node_default_timeout:
            raise ValueError(
                f"dag_node_default_stall_timeout ({self.dag_node_default_stall_timeout}) must be <= "
                f"dag_node_default_timeout ({self.dag_node_default_timeout})"
            )
        if self.dag_node_max_stall_timeout > self.dag_node_max_timeout:
            raise ValueError(
                f"dag_node_max_stall_timeout ({self.dag_node_max_stall_timeout}) must be <= "
                f"dag_node_max_timeout ({self.dag_node_max_timeout})"
            )
        return self

    @property
    def attachments_root(self) -> str:
        """Resolved attachments directory (defaults under workspace_dir)."""
        import os

        return self.attachments_dir or os.path.join(self.workspace_dir, "attachments")

    @property
    def companion_assets_root(self) -> str:
        """Resolved companion-assets directory (defaults under workspace_dir)."""
        import os
        return self.a2ui_assets_dir or os.path.join(self.workspace_dir, "companion-assets")

    @property
    def db_url(self) -> str:
        return f"postgresql+asyncpg://{self.db_user}:{self.db_password}@{self.db_host}:{self.db_port}/{self.db_name}"

    def _get_context_window(self, model: str) -> int:
        if "/" in model and self._model_providers is not None:
            selected = self._model_providers.profile.model(model)
            if selected and selected.context:
                return min(self.context_window or selected.context, selected.context)
        if self.context_window > 0:
            return self.context_window
        return self._model_window(model) if "/" not in model else 200_000

    @staticmethod
    def _model_window(model: str) -> int:
        """The context window of ``model`` itself (MODEL_CONTEXT_WINDOWS), 200,000 for one not listed."""
        from nous.cognitive.schemas import MODEL_CONTEXT_WINDOWS

        for key in sorted(MODEL_CONTEXT_WINDOWS, key=len, reverse=True):
            if key in model:
                return MODEL_CONTEXT_WINDOWS[key]
        return 200_000

    @property
    def owner_sends_mode(self) -> str:
        """``on``: background work may send files and mail to the owner without asking; else ``off``."""
        return self._owner_sends_mode

    @property
    def promise_reports_mode(self) -> str:
        return self._promise_reports_mode

    @property
    def promise_tidy_mode(self) -> str:
        return self._promise_tidy_mode

    @property
    def promise_wake_mode(self) -> str:
        """``on``: the promise watcher starts work on an overdue promise (F111); else ``off``."""
        return self._promise_wake_mode

    @property
    def owner_addresses(self) -> tuple[str, ...]:
        """The owner's own addresses, lowercase, as the owner saved them."""
        return self._owner_addresses

    @property
    def auto_approval_mode(self) -> str:
        return self._auto_approval_mode

    @property
    def request_checks_mode(self) -> str:
        """``on``: a proposed call is checked that it can run before the owner is asked; else ``off``."""
        return self._request_checks_mode

    @property
    def worker_options_mode(self) -> str:
        """``on``: a task may take a role, a model of the owner's list and a tool list (F123); else ``off``."""
        return self._worker_options_mode

    @property
    def worker_models(self) -> tuple[str, ...]:
        """The owner's model list; empty: the two configured models (``worker_options.model_list``)."""
        return self._worker_models

    @property
    def worker_tool_sets(self) -> Mapping[str, tuple[str, ...]]:
        """The tool sets by name, the default ones until the owner changes them."""
        return MappingProxyType(self._worker_tool_sets)

    @property
    def worker_personas(self) -> Mapping[str, int]:
        """The skills the owner approved as roles: the skill's id and the approved version."""
        return MappingProxyType(self._worker_personas)

    @property
    def worker_member_types(self) -> Mapping[str, Mapping[str, Any]]:
        """The owner's member types by name: ``about``, ``tools``, and optionally ``role`` (a role's name) and
        ``model``; null hides a built-in type. ``worker_options.member_types`` lays them over the built-in ones."""
        return MappingProxyType(self._worker_member_types)

    @property
    def coordinator_mode(self) -> str:
        """``on``: a goal may be worked on with a team; else ``off``."""
        return self._coordinator_mode

    @property
    def goal_resource_mode(self) -> str:
        return self._goal_resource_mode

    @property
    def team_formation_mode(self) -> str:
        """Standing owner authorization to form a team for an eligible new goal."""
        return self._team_formation_mode

    @property
    def team_task_extension_mode(self) -> str:
        return self._team_task_extension_mode

    @property
    def brief_check_mode(self) -> str:
        """What happens before a task of a team whose tools go online starts: ``refuse``, ``check`` or ``skip``."""
        return self._brief_check_mode

    @property
    def brief_check_model(self) -> str:
        """The Claude model of that check."""
        return self._brief_check_model

    @property
    def team_online_shared_mode(self) -> str:
        """``on``: an online member given out now writes and reads its session's shared/out folder; else ``off``."""
        return self._team_online_shared_mode

    @property
    def team_read_only_tools(self) -> tuple[str, ...]:
        """The connected tools (``mcp__...``) a team's waiting plan step does not hold, as the owner says they only
        read."""
        return self._team_read_only_tools

    @property
    def team_private_skills(self) -> tuple[str, ...]:
        """The names of skills members of a team may not read, as the owner wrote them (match them by ``casefold``)."""
        return self._team_private_skills

    @property
    def team_public_facts(self) -> tuple[str, ...]:
        """The owner's public facts (name, work email, handles, profile links) the brief check treats as public."""
        return self._team_public_facts

    @property
    def team_shareable_folders(self) -> tuple[str, ...]:
        """Workspace folders, relative and checked by ``worker_options.folders_problem``, whose files a member that
        can go online may be given or read."""
        return self._team_shareable_folders

    @property
    def team_closed_folders(self) -> tuple[str, ...]:
        """Workspace folders, checked by ``worker_options.closed_folders_problem``, whose files a member that can go
        online is never given or read, besides ``worker_options.CLOSED_FOLDERS``, even when the shareable list is *."""
        return self._team_closed_folders

    @property
    def file_analysis_model(self) -> str:
        """The Claude model that answers read_file's question about a file when the call names no model."""
        return self._file_analysis_model

    @property
    def goal_auto_finish_mode(self) -> str:
        """``on``: a team's done claim that the check confirms finishes its goal; else it waits for the owner."""
        return self._goal_auto_finish_mode

    @property
    def goal_review_enabled(self) -> bool:
        """True: a team goal is marked done only after a reviewer passed its work; False: as before, no review."""
        return self._goal_review_enabled

    @property
    def goal_review_model(self) -> str:
        """``auto`` (picked from the candidate's size) or the Claude model that reviews a team's finished work."""
        return self._goal_review_model

    @property
    def team_repositories_mode(self) -> str:
        """``on``: the team of a goal that says nothing of its own may make private repositories
        (nous/autonomy/sandbox)."""
        return self._team_repositories_mode

    @property
    def outside_judge_reports_mode(self) -> str:
        """``on``: a task report the outside judge finds not backed (``nous/judge/service.py``) flags the report's
        finish check and tells the owner; ``off``: verdicts are only recorded (shadow)."""
        return self._outside_judge_reports_mode

    @property
    def outside_judge_decisions_mode(self) -> str:
        """``on``: calibration (``nous/brain/calibration.py``) reads the outside judge's sure grade of a decision in
        place of its own outcome; ``off``: decision verdicts are only recorded (shadow)."""
        return self._outside_judge_decisions_mode

    @property
    def box_mode(self) -> str:
        """``on``: the teams of the goals the owner allowed may run commands in the sandbox; else ``off``."""
        return self._box_mode

    @property
    def box_net_default(self) -> str:
        return self._box_net_default

    @property
    def box_home_mode(self) -> str:
        """``open``: a command in the box reaches the home network; else ``closed``."""
        return self._box_home_mode

    @property
    def effective_compaction_threshold(self) -> int:
        if getattr(self, "_compaction_threshold_explicit", False):
            return self.compaction_threshold
        from nous.cognitive.schemas import COMPACTION_THRESHOLD_RATIO

        return int(self._get_context_window(self.model) * COMPACTION_THRESHOLD_RATIO)

    @property
    def effective_keep_recent(self) -> int:
        if getattr(self, "_keep_recent_explicit", False):
            return self.keep_recent_tokens
        from nous.cognitive.schemas import KEEP_RECENT_RATIO

        return int(self._get_context_window(self.model) * KEEP_RECENT_RATIO)


# The one Settings the app runs on, registered by ``create_components``. A reader that is not handed it (the search
# resolvers, a pydantic validator) takes it from here, so a value set on it reaches that reader too. Evals, CLIs and
# tests that register nothing keep their own fresh ``Settings()``.
_shared: Settings | None = None


def register_shared_settings(settings: Settings | None) -> None:
    """Register (or with None, clear) the app's shared Settings."""
    global _shared
    _shared = settings


def shared_settings() -> Settings | None:
    """The app's shared Settings, or None when nothing registered one."""
    return _shared
