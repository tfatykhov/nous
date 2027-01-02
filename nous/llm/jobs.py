"""The recorder's purpose is the job id. A named setting stays the source for its existing callers."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from nous.llm.openai_compat import home, validate_address

GROUPS = {
    "Conversation": "chat mcp reflection compaction a2ui_compose",
    "Work": "subtask team_lead goal_help goal_review continuation heartbeat background_check "
    "dag_summary dag_fix job_fix",
    "Checks": "action_gate critic epistemic_gate promise_gate_classifier promise_repeat_check promise_backing_check "
    "outside_judge brief_judge outcome_detector",
    "Memory": "admission_utility contradiction fact_dedup actionability profile_card entity_profile episode_summarizer "
    "fact_extractor knowledge_extractor enumerative_extractor correction_extractor procedure_learner "
    "procedure_coverage strategy_card sleep_reflection sleep_contradiction sleep_merge tool_notes share_candidates",
    "Reading": "query_expansion date_window email_classify file_analysis pdf_transcription",
}
JOBS = {job: group for group, jobs in GROUPS.items() for job in jobs.split()}
LOOPS = set(
    "chat mcp subtask team_lead goal_review continuation heartbeat background_check "
    "dag_summary file_analysis pdf_transcription".split()
)
MEDIA_JOBS = {"file_analysis", "pdf_transcription"}
TOOL_JOBS = LOOPS - MEDIA_JOBS - {"dag_summary"}
STRUCTURED = set(
    "epistemic_gate promise_gate_classifier promise_repeat_check promise_backing_check "
    "goal_help outside_judge brief_judge query_expansion date_window actionability contradiction fact_dedup "
    "dag_fix job_fix sleep_merge sleep_contradiction strategy_card sleep_reflection "
    "profile_card entity_profile enumerative_extractor share_candidates".split()
)
# These checks can receive private records. Only an explicit job or group backup may see them.
EXPLICIT_BACKUP = {
    "share_candidates", "promise_gate_classifier", "promise_repeat_check", "promise_backing_check", "outside_judge"
}
SETTING = {
    "goal_review": "goal_review_model",
    "chat": "model",
    "subtask": "background_model",
    "heartbeat": "heartbeat_model",
    "action_gate": "action_gating_model",
    "critic": "critic_model",
    "epistemic_gate": "epistemic_gate_model",
    "promise_gate_classifier": "promise_gate_classifier_model",
    "outside_judge": "outside_judge_model",
    "brief_judge": "brief_check_model",
    "outcome_detector": "rubric_outcome_model",
    "query_expansion": "query_expansion_model",
    "date_window": "date_leg_model",
    "file_analysis": "file_analysis_model",
    "pdf_transcription": "attachments_pdf_transcription_model",
    "contradiction": "contradiction_model",
    "admission_utility": "admission_utility_model",
    "actionability": "actionability_model",
    "a2ui_compose": "a2ui_compose_model",
    "dag_fix": "dag_fix_llm_model",
}
INHERIT = {
    "goal_help": "chat",
    "promise_repeat_check": "promise_gate_classifier",
    "promise_backing_check": "promise_gate_classifier",
    "fact_dedup": "contradiction",
    "email_classify": "heartbeat",
    "background_check": "heartbeat",
}
LIMITS = {
    "action_gate": "action_gating_timeout_seconds",
    "critic": "critic_max_latency_ms",
    "epistemic_gate": "epistemic_gate_timeout_seconds",
    "promise_gate_classifier": "promise_gate_classifier_timeout_seconds",
    "date_window": "date_leg_timeout_seconds",
    "a2ui_compose": "a2ui_compose_timeout_seconds",
    "query_expansion": "query_expansion_timeout_seconds",
    "dag_fix": "dag_fix_llm_timeout_seconds",
}
STOPS = {
    "chat": "The reply stops. Tools that already ran stay completed.",
    "mcp": "The connected client receives no answer.",
    "team_lead": "The team cannot decide its next step.",
    "goal_help": "The lead continues independent work without advice.",
    "subtask": "The worker cannot finish the task.",
    "goal_review": "The goal goes without a review.",
    "heartbeat": "The check stops until its next run.",
    "background_check": "This background check stops without a result.",
    "dag_summary": "The workflow has no generated summary.",
    "continuation": "The follow-up stops without a reply.",
    "file_analysis": "The file question goes unanswered.",
    "pdf_transcription": "The scanned PDF stays out of searchable memory.",
    "action_gate": "If the check fails or times out, the action goes ahead.",
    "epistemic_gate": "If the check fails, the conversation continues without this classification.",
    "critic": "If the check fails, the usual rules choose the frame.",
    "promise_gate_classifier": "A failure retries once. An unchecked promise can still trigger a reminder.",
    "promise_repeat_check": "Without an answer, repeated promises can still trigger reminders.",
    "promise_backing_check": "Without an answer, a reminder can still go out.",
    "actionability": "Without an answer, uncertain facts do not trigger an alert.",
    "admission_utility": "Without an answer, rules estimate usefulness.",
    "brief_judge": "If the required check fails, the task stays on hold.",
    "outside_judge": "A failed check leaves the record without an outside grade.",
    "outcome_detector": "Without an answer, rules look for outcome signals in the summary.",
    "reflection": "This conversation ends without a model reflection.",
    "compaction": "A long conversation may lose detail when the history is shortened.",
    "a2ui_compose": "The interactive answer may be unavailable.",
    "episode_summarizer": "The episode stays without a new summary until recovery.",
    "fact_extractor": "No facts are extracted by this request.",
    "knowledge_extractor": "This request adds no knowledge from the text.",
    "enumerative_extractor": "This part is skipped and extraction is marked incomplete.",
    "correction_extractor": "This correction is skipped. The original memory can remain wrong.",
    "procedure_learner": "The lesson is skipped this time.",
    "procedure_coverage": "A procedure already covered can be saved again.",
    "strategy_card": "No strategy card is made for this decision.",
    "sleep_reflection": "This sleep run adds no reflection from this call.",
    "share_candidates": "Outgoing messages need approval. Incoming messages stay in the list.",
    "tool_notes": "Unresolved patterns are offered again next sleep.",
    "email_classify": "The email gets no model classification.",
    "sleep_contradiction": "Without an answer, both memories stay.",
    "contradiction": "Without an answer, both facts stay.",
    "fact_dedup": "Without an answer, both facts stay.",
    "query_expansion": "Search continues with the original words.",
    "date_window": "Search continues without the model’s date filter.",
    "profile_card": "The current profile stays in place.",
    "entity_profile": "The current profile stays in place.",
    "job_fix": "Without a review the proposed change cannot go ahead.",
    "sleep_merge": "The memories stay separate.",
    "dag_fix": "The failed step stays unresolved.",
}
LABELS = {
    "share_candidates": "Private exchanges",
    "mcp": "Connected tools",
    "critic": "Conversation review",
    "epistemic_gate": "Evidence check",
    "dag_summary": "Workflow summary",
    "dag_fix": "Workflow repair",
    "fact_dedup": "Duplicate facts",
    "action_gate": "Action safety check",
    "a2ui_compose": "Interactive answers",
    "pdf_transcription": "Scanned PDF reading",
    "promise_gate_classifier": "Promise detection",
    "admission_utility": "Memory usefulness",
    "outcome_detector": "Decision outcomes",
    "subtask": "Workers and background default",
    "chat": "Your chat",
    "team_lead": "Team lead",
    "goal_help": "Help for goals",
    "brief_judge": "Team instructions check",
    "sleep_contradiction": "Conflicting memories",
}


def plan_group(job, origin=None):
    """Required plan access for a job. None means the plan cannot run it."""
    if job in {"dream_night", "wide_picker"}:
        return "memory"
    if job not in JOBS or job == "mcp" or job in MEDIA_JOBS:
        return None
    if origin == "team" or job in ("team_lead", "goal_help", "brief_judge", "outside_judge"):
        return "team"
    if job == "chat" and origin != "agent_action":
        return "chat"
    if job in ("heartbeat", "background_check", "email_classify") or JOBS[job] == "Checks":
        return "checks"
    if JOBS[job] == "Work":
        return "scheduled"
    return "checks" if origin == "agent_action" else "memory"


def plan_groups(job):
    """Show every grant this job can require. The runtime still checks just the current origin."""
    groups = [plan_group(job)]
    if job in ("subtask", "goal_review"):
        groups.append(plan_group("subtask", "team"))
    if job == "subtask":
        groups.append(plan_group("chat", "agent_action"))
    return [group for group in groups if group]


def requirements(job):
    if job in MEDIA_JOBS:
        return ("images",)
    if job in TOOL_JOBS:
        return ("tools",)
    if job in STRUCTURED:
        return ("schema",)
    return ()


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)


class Server(Entry):
    name: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,30}$")
    address: str = Field(max_length=512)
    enabled: bool = True
    free: bool = False

    @field_validator("address")
    @classmethod
    def valid(cls, value):
        return validate_address(value)


class Model(Entry):
    server: str
    name: str = Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9._:/@+-]{0,98}$")
    enabled: bool = True
    context: int | None = Field(None, gt=0, le=100_000_000)
    output: int | None = Field(None, gt=0, le=100_000_000)
    input_price: float | None = Field(None, ge=0)
    output_price: float | None = Field(None, ge=0)

    @property
    def id(self):
        return self.server + "/" + self.name


Effort = Literal["", "low", "medium", "high", "xhigh", "max"]


class Choice(Entry):
    effort: Effort = ""
    model: str = ""
    fallback: str = ""  # empty inherits, 'stop' explicitly stops
    local_only: bool = False
    timeout: float | None = Field(None, gt=0, le=600)


class Profile(Entry):
    # Loaded only from the owner's protected, server-listed catalog.
    _plan: tuple[str, ...] = PrivateAttr(default=())
    default: str = ""
    effort: Effort = ""
    claude: bool | None = True  # None detaches the host sign-in from the page.
    chatgpt: bool = True
    servers: list[Server] = Field(default_factory=list, max_length=32)
    models: list[Model] = Field(default_factory=list, max_length=256)
    choices: dict[str, Choice] = {}

    def server(self, name):
        return next((s for s in self.servers if s.name == name), None)

    def model(self, target):
        return next((m for m in self.models if m.id == target), None)

    def local(self, target):
        server = self.server(target.partition("/")[0])
        return bool(server and home(server.address))

    def available(self, target, claude):
        if target.startswith("ChatGPT/"):
            return self.chatgpt and target in self._plan
        if "/" not in target:
            return bool(claude and self.claude and target.startswith("claude-"))
        model = self.model(target)
        server = self.server(target.partition("/")[0])
        return bool(model and server and model.enabled and server.enabled)

    def effort_for(self, job):
        # Model inheritance (group, workers, etc.) never copies another job's effort.
        return self.choice(job).effort or self.effort or ("low" if job == "goal_help" else "")

    def choice(self, job):
        return self.choices.get(job, Choice())


def override(settings, job: str, default: str | None) -> str | None:
    """At a job's default only. Per-work choices are already more specific."""
    directory = getattr(settings, "_model_providers", None)
    if directory is not None and isinstance(directory.profile, Profile):
        if job in JOBS and directory.revision:
            return directory.selected(job)
        return directory.profile.choice(job).model or default
    return default
