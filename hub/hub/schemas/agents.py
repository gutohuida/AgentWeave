"""Agent monitor schemas."""

import contextlib
import json
import time
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from .common import RequestModel

StreamEventKind = Literal[
    "text",
    "thinking",
    "tool_use",
    "tool_result",
    "status",
    "diagnostic",
    "error",
]

MAX_STREAM_PAYLOAD_BYTES = 64 * 1024
# Matches the CLI's `stream_events.MAX_PAYLOAD_BYTES` content bound. The CLI
# truncates to 64 KiB of UTF-8, which is never more than 64 Ki characters, so
# anything it emits fits. A lower limit here silently 422s long text/thinking
# events, which are the only kinds not already bounded to 8 KiB.
MAX_STREAM_CONTENT_CHARS = 64 * 1024
CONTEXT_BREAKDOWN_FIELDS = {
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "reasoning_tokens",
    "cached_input_tokens",
}

# The legacy context-usage vocabulary, hoisted so `normalize_legacy` can subtract the
# WHOLE of it from a body rather than only the alias it happened to read.
#
# `next(...)` picks first-wins, so a rolling upgrade that emits two names for one operand
# — `tokens_used` *and* `input_tokens`, both named by `agent-context-usage`'s "Legacy
# context compatibility" — leaves the loser behind. Subtracting only the winner would
# hand that survivor to `extra="forbid"` and 422 a body the shipped requirement says the
# Hub SHALL normalize. Subtract the vocabulary, not the reading.
_USED = ("context_tokens", "tokens_used", "input_tokens")
_LIMIT = ("limit_tokens", "tokens_limit", "context_limit", "max_context_tokens")
_RATIO = ("context_usage", "context_usage_ratio")
_WHEN = ("observed_at", "updated_at")
# `source`, `model`, `session_id` and `percent` are read straight across rather than
# through an alias, so they are consumed too.
_CARRIED = ("source", "model", "session_id", "percent")
# And three the validator never reads, which is why enumerating the vocabulary from what
# it *reads* missed them: the deleted watchdog computed `warning`/`critical` from the
# percentage and pushed them with every sample, and the body repeated the agent's own name
# alongside the one already in the path. They are retired names, not missing fields —
# nothing here should start honouring them — but a body carrying them is the shape
# `agent-context-usage`'s "Legacy data claims zero without a limit" scenario is written
# about, and it SHALL degrade to `unavailable`, not 422.
_RETIRED = ("agent", "warning", "critical")
LEGACY_CONTEXT_VOCABULARY = frozenset(_USED + _LIMIT + _RATIO + _WHEN + _CARRIED + _RETIRED)


class AgentPoolEntryOut(BaseModel):
    """One entry of a profile's pool, shaped as `hub/ui/src/api/agentPool.ts`'s `AgentPoolEntry`
    (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-1)."""

    id: str = Field(max_length=64)
    runner_id: str = Field(max_length=64)
    # The runner's own name, as Settings -> Runners lists it.
    runner_name: str = Field(max_length=256)
    cli: str = Field(max_length=16)
    # The runner's model; null runs the CLI's own default.
    model: Optional[str] = Field(default=None, max_length=256)
    # The catalog's effort value; null leaves it to the CLI.
    effort: Optional[str] = Field(default=None, max_length=32)
    default: bool = False


class QuietNotice(BaseModel):
    """A running Codex or Copilot turn the harness has sent nothing for in an hour
    (`quiet_turns`, `a-long-command-does-not-kill-a-codex-or-copilot-turn` FR-3). It keeps
    running; this says so until the harness sends something, the turn ends or Stop is pressed."""

    run_id: str = Field(max_length=64)
    agent: str = Field(max_length=64)
    task_id: Optional[str] = Field(default=None, max_length=64)
    build_id: Optional[str] = Field(default=None, max_length=64)
    #: How long it had been quiet when the notice was raised, and since when.
    quiet_seconds: int
    quiet_since: str
    raised_at: str


class RunningRun(BaseModel):
    """One of an agent's running runs, with what it is working on (FR-11). A profile running in
    parallel can have several, and the roster lists every one rather than the newest."""

    run_id: str = Field(max_length=64)
    # Null for a run that belongs to no conversation, or works no task.
    conversation_id: Optional[str] = Field(default=None, max_length=64)
    task_id: Optional[str] = Field(default=None, max_length=64)
    started_at: Optional[datetime] = None
    #: Shown while the run's turn is quiet, else null.
    quiet: Optional[QuietNotice] = None


class AgentSummary(BaseModel):
    name: str = Field(max_length=64)
    # What this agent is for, in the operator's words. Absent, not empty, when unset — it is
    # normalized to NULL on write, so a caller never has to treat "" and null as the same thing.
    description: Optional[str] = Field(default=None, max_length=256)
    status: str = Field(max_length=64)
    latest_status_msg: Optional[str] = Field(default=None, max_length=10000)
    # The last moment the Hub observed this agent doing anything: a run starting or ending, a
    # line of output, or a heartbeat. Not heartbeats alone — only a self-registered agent posts
    # those, so a heartbeat-only reading was permanently NULL for every Hub-spawned agent and the
    # rail said "No activity yet" about an agent mid-run (F17). See `hub/hub/agent_activity.py`.
    last_seen: Optional[datetime] = None
    message_count: int
    active_task_count: int
    # "open" or "archived". An agent is archived, never deleted; the default listing excludes
    # archived ones, so this is only ever "archived" for a caller that asked for them.
    lifecycle: str = Field(default="open", max_length=16)
    # The profile this agent was folded into, or None (`fold-duplicate-agents-into-one-profile-
    # with-their-history-kept`, FR-4). A folded agent is also archived, so it is listed only under
    # `lifecycle=archived` and `all`.
    folded_into: Optional[str] = Field(default=None, max_length=64)
    # The CLI this agent runs as. Free-form, not an enum: a Runner record supplies its own `cli`
    # and any value the registry accepts can appear here. "native" is the no-binding fallback.
    runner: str = Field(default="native", max_length=64)
    display_model: Optional[str] = Field(
        default=None, max_length=128
    )  # e.g. "Claude", "Kimi", "Minimax" — derived from runner
    context_usage: Optional[Dict[str, Any]] = (
        None  # {percent, warning, model, threshold_warning, updated_at}
    )
    session_started_at: Optional[datetime] = None  # When the current session started
    # The conversation the agent's live run belongs to, when it has one running. `status` is the
    # agent's, not a conversation's; a screen on another conversation reads this to tell the
    # turn is elsewhere (F844). Null with no run, or a run that belongs to no conversation.
    running_conversation_id: Optional[str] = Field(default=None, max_length=64)
    # Every running run of this agent, oldest first: with profiles running in parallel there can
    # be several, each in its own conversation (FR-11). `running_conversation_id` is the newest's.
    running_runs: List[RunningRun] = Field(default_factory=list)
    # The posture this agent's next run gets when nobody chose one, and what clearing its default
    # would give (the same with `yolo` off). Null with no runner bound: there is no run to describe.
    permission_mode_at_rest: Optional[str] = Field(default=None, max_length=32)
    permission_mode_built_in: Optional[str] = Field(default=None, max_length=32)
    # Whether that built-in posture is the project's default (reach-1019) rather than the runner's.
    permission_mode_from_project: bool = False
    runner_options: Optional[Dict[str, Any]] = (
        None  # Runner-specific options (e.g., memory for Codex)
    )
    color_index: Optional[int] = None  # Stable palette index, assigned once at registration
    runner_id: Optional[str] = Field(default=None, max_length=64)  # Bound Runner record, if any
    # The runners this profile may run on, in the operator's order; exactly one is the default,
    # and `runner_id` names its runner. Empty for an agent with no runner.
    pool: List[AgentPoolEntryOut] = Field(default_factory=list)
    charter_id: Optional[str] = Field(default=None, max_length=64)  # Bound Charter record, if any
    # How long this agent waits on the operator. None means the built-in default.
    permission_timeout_seconds: Optional[int] = None
    question_timeout_seconds: Optional[int] = None
    # What this agent may do when the conversation has not said. One of the catalog's postures,
    # or None for the built-in default. The composer reads it so its Permissions pill shows what
    # will actually happen rather than the catalog default.
    default_permission_mode: Optional[str] = Field(default=None, max_length=32)
    # This agent's own reach grants (reach-1019), replacing the project's; None inherits them.
    reach_grants: Optional[Dict[str, Any]] = None
    # The project's grants, which the agent has when `reach_grants` is None.
    project_reach_grants: Optional[Dict[str, Any]] = None
    # Per-agent checkpoint overrides. All None means this agent inherits the project's policy;
    # a stated threshold replaces the project's whole threshold, mode and value together.
    checkpoint_mode: Optional[str] = Field(default=None, max_length=16)
    checkpoint_threshold_mode: Optional[str] = Field(default=None, max_length=8)
    checkpoint_threshold_value: Optional[int] = None
    checkpoint_notes_value: Optional[int] = None
    # The runner's own compaction point (e.g. 80 for Copilot), read from its bound adapter. Null
    # with no runner bound — there is no adapter to ask.
    checkpoint_compaction_percent: Optional[int] = None
    # Two independent grants, both closed by default: reading a peer's checkpoint is not the same
    # permission as recalling the raw output behind it.
    can_read_checkpoints: bool = False
    can_recall: bool = False
    # Authority over what ships, not a widening of what can be read — accepted evidence is what
    # lets approval merge an agent's work. Closed by default; a project that grants no agent still
    # has the operator, who can always accept.
    can_accept_evidence: bool = False
    # Whether this agent may tidy the specs (`spec_tidy`). Only the operator turns it on; it never
    # reaches approving, archiving, holding or deciding evidence.
    can_admin_specs: bool = False
    # The agent's stored config, e.g. `{"read_only": true}` — which decides where it works
    # (`worktrees.is_writing_agent`). Absent from the roster before F244, so an agent moved off
    # isolation read the same as every other one. Empty for an agent with no row.
    config: Dict[str, Any] = Field(default_factory=dict)

    model_config = {"from_attributes": True}


class AgentTimelineEvent(BaseModel):
    id: str = Field(max_length=128)
    event_type: str = Field(max_length=64)
    timestamp: datetime
    summary: str = Field(max_length=10000)
    data: Dict[str, Any]

    model_config = {"from_attributes": True}


RUN_FACTS_ERROR_CHARS = 500


def fit_run_error(error: Optional[str]) -> Optional[str]:
    """Fit `Run.error` to `RunFacts.error`'s bound.

    Fitted, not redacted: `str(exc)` is already broadcast unredacted as `run_failed.error`
    (`_transport_failure_fields`), so redacting only here would make the two disagree. Truncation
    stops an over-long value (a stack-free exception repr) from turning the route into a
    response-validation 500 — the same reason `JobRun.error_summary` is fitted.
    """
    if not error:
        return None
    return error[:RUN_FACTS_ERROR_CHARS]


class RunFacts(BaseModel):
    """What a run's own row records about how it went.

    Read from `Run`, never derived from the names or timestamps of the lifecycle events that
    happen to be in the window. `status` is the run's status renamed at the boundary — `Run.status`
    is `{running, completed, failed, stopped, interrupted}` and the client's `RunLifecycleStatus`
    is the same set with `running` spelled `started` (design D5).
    """

    status: str = Field(max_length=32)
    exit_code: Optional[int] = None
    started_at: datetime
    ended_at: Optional[datetime] = None
    # `Run.error`, fitted through `fit_run_error`. `None` where the run recorded none — a
    # completed run carries no error, and a failed run that recorded none carries none either
    # (`an-undelivered-message-says-how-its-last-attempt-ended`, D1).
    error: Optional[str] = Field(default=None, max_length=RUN_FACTS_ERROR_CHARS)
    # What this run wrote outside its own workspace, `Run.outside_workspace_writes` verbatim
    # (task 4.7). Carried here so a reader has somewhere to read it: without this the column is
    # written on every run and served to nobody.
    #
    # `None` and `[]` are different answers and both are meaningful, which is why this is not
    # `Field(default_factory=list)` — `None` is *this run was never observed*, `[]` is *observed,
    # and nothing left its workspace*. A default that turned the first into the second would
    # claim every run predating the detector was watched and found clean.
    #
    # `List[Dict[str, Any]]` rather than a per-entry model, deliberately: the list holds
    # destination entries and, beyond the bound, one overflow sentinel of a different shape
    # (`hub.outside_write_record.OutsideWriteRecorder`), and a schema naming only the first would
    # drop the second on the floor at serialisation time. Every element carries `kind`, which is
    # what a reader dispatches on.
    outside_workspace_writes: Optional[List[Dict[str, Any]]] = None
    # How this run reached the Hub (`a-run-reaches-the-hub-without-mcp`, D1/D12), the row's own
    # values: whether its harness started the tool server it was given (`connected`, `failed`,
    # `absent`, or None for never tested), and what it was told to use (`mcp` or `shim`, None for a
    # run that predates the record). No defaults beyond None, for `outside_workspace_writes`'s
    # reason: an invented value would be indistinguishable from a recorded one.
    harness_mcp_status: Optional[str] = Field(default=None, max_length=16)
    plane_surface: Optional[str] = Field(default=None, max_length=8)
    # What the run launched with (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-
    # pool`, FR-12), the row's own values: the runner record, the model it was given and the
    # reasoning effort. None where the CLI chose, or for a run that predates the record.
    runner_id: Optional[str] = Field(default=None, max_length=64)
    model: Optional[str] = Field(default=None, max_length=256)
    effort: Optional[str] = Field(default=None, max_length=32)

    model_config = {"from_attributes": True}


class RunRead(RunFacts):
    """One run as `GET /runs/{run_id}` answers it: its facts, and what it belongs to."""

    id: str = Field(max_length=64)
    agent: str = Field(max_length=64)
    conversation_id: Optional[str] = Field(default=None, max_length=64)
    task_id: Optional[str] = Field(default=None, max_length=64)
    initiator: str = Field(max_length=16)
    # The runner's CLI and name, read from the runner record now; None where it has been deleted.
    cli: Optional[str] = Field(default=None, max_length=64)
    runner_name: Optional[str] = Field(default=None, max_length=256)


class AgentTimeline(BaseModel):
    """The timeline response: the events, and the facts of the runs those events name.

    Keyed by `run_id` rather than listed because every consumer is a lookup or an unordered scan;
    a list would make the client build the index, which is the client-side reduction over run
    state that `a-turn-says-how-it-ended` exists to delete. Precedent: `jobs.py`'s
    `queue: Dict[str, int]`.
    """

    events: List[AgentTimelineEvent]
    runs: Dict[str, RunFacts] = Field(default_factory=dict)


class AgentHeartbeatCreate(RequestModel):
    status: str = Field(default="active", max_length=64)
    message: Optional[str] = Field(default=None, max_length=10000)


class ContextUsageCreate(RequestModel):
    status: Literal["measured", "estimated", "unsupported", "unavailable"]
    source: str = Field(min_length=1, max_length=64)
    basis: Optional[
        Literal[
            "provider_context",
            "latest_request_input",
            "provider_reported_ratio",
            "cumulative_delta",
        ]
    ] = None
    context_tokens: Optional[int] = Field(default=None, ge=0)
    limit_tokens: Optional[int] = Field(default=None, gt=0)
    percent: Optional[float] = Field(default=None, ge=0, le=100)
    model: Optional[str] = Field(default=None, max_length=256)
    session_id: Optional[str] = Field(default=None, max_length=128)
    observed_at: float = Field(ge=0)
    breakdown: Optional[Dict[str, int]] = None

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy(cls, value: Any) -> Any:
        if not isinstance(value, dict) or "status" in value:
            return value
        data = dict(value)
        used = next((data[key] for key in _USED if key in data), None)
        limit = next((data[key] for key in _LIMIT if key in data), None)
        ratio = next((data[key] for key in _RATIO if key in data), None)
        percent = data.get("percent")
        if ratio is not None:
            percent = ratio * 100 if isinstance(ratio, (int, float)) else ratio
        observed_at = next((data[key] for key in _WHEN if key in data), time.time())
        if isinstance(observed_at, str):
            with contextlib.suppress(ValueError):
                observed_at = datetime.fromisoformat(observed_at.replace("Z", "+00:00")).timestamp()
        # Start from the residue — everything this validator did not consume — so a field
        # the legacy vocabulary does not name reaches `extra="forbid"` and is refused by
        # name, instead of vanishing into a dict built only from keys we knew about. Same
        # shape as `tasks.normalize_assignee_aliases`. One deliberate consequence: a
        # declared field the old fresh-dict dropped (`breakdown`) now survives the legacy
        # path, which is what a declared field should do.
        normalized = {
            key: item for key, item in data.items() if key not in LEGACY_CONTEXT_VOCABULARY
        }
        normalized.update(
            {
                "status": "measured",
                "source": data.get("source") or "legacy",
                "basis": "provider_context",
                "context_tokens": used,
                "limit_tokens": limit,
                "model": data.get("model"),
                "session_id": data.get("session_id"),
                "observed_at": observed_at,
            }
        )

        def degrade_to_unavailable() -> Dict[str, Any]:
            normalized.update(
                status="unavailable",
                basis=None,
                context_tokens=None,
                limit_tokens=None,
            )
            normalized.pop("percent", None)
            return normalized

        if used is None:
            # A legacy zero or absent percentage is not a measurement. Older
            # CLIs wrote `{"percent": 0}` on every session reset/compaction, so
            # trusting it here would paint a 0% bar for an unmeasured session.
            if isinstance(percent, (int, float)) and not isinstance(percent, bool) and percent > 0:
                normalized.update(basis="provider_reported_ratio", percent=percent)
            else:
                return degrade_to_unavailable()
        elif used == 0 and limit is None:
            return degrade_to_unavailable()
        elif (
            isinstance(used, (int, float))
            and not isinstance(used, bool)
            and isinstance(limit, (int, float))
            and not isinstance(limit, bool)
            and limit > 0
            and isinstance(percent, (int, float))
            and not isinstance(percent, bool)
        ):
            derived = min(100.0, (used / limit) * 100)
            if abs(float(percent) - derived) > 1:
                normalized["limit_tokens"] = None
        return normalized

    @field_validator("breakdown")
    @classmethod
    def validate_breakdown(cls, value: Optional[Dict[str, int]]) -> Optional[Dict[str, int]]:
        if value is None:
            return None
        if not set(value) <= CONTEXT_BREAKDOWN_FIELDS:
            raise ValueError("breakdown contains unsupported fields")
        if any(isinstance(item, bool) or item < 0 for item in value.values()):
            raise ValueError("breakdown values must be non-negative integers")
        return value

    @model_validator(mode="after")
    def validate_relationships(self) -> "ContextUsageCreate":
        if self.status in ("unsupported", "unavailable"):
            if any(
                value is not None
                for value in (self.basis, self.context_tokens, self.limit_tokens, self.percent)
            ):
                raise ValueError("unavailable/unsupported samples cannot contain usage operands")
            return self
        if self.basis is None:
            raise ValueError("measured/estimated samples require a basis")
        if self.basis == "provider_reported_ratio":
            if self.percent is None:
                raise ValueError("provider-reported ratio samples require percent")
            return self
        if self.context_tokens is None:
            raise ValueError("measured/estimated token samples require context_tokens")
        if self.limit_tokens is not None:
            derived = round(min(100.0, (self.context_tokens / self.limit_tokens) * 100), 2)
            if self.percent is not None and abs(self.percent - derived) > 0.01:
                raise ValueError("percent contradicts context_tokens and limit_tokens")
            self.percent = derived
        elif self.percent is not None:
            raise ValueError("percent requires a known limit")
        return self


class AgentOutputCreate(RequestModel):
    content: str = Field(max_length=MAX_STREAM_CONTENT_CHARS)
    session_id: Optional[str] = Field(default=None, max_length=128)
    kind: Optional[StreamEventKind] = None
    payload: Optional[Dict[str, Any]] = None
    run_id: Optional[str] = Field(default=None, max_length=64)
    sequence: Optional[int] = Field(default=None, ge=0, le=2_147_483_647)

    @field_validator("payload")
    @classmethod
    def validate_payload_size(cls, payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if payload is None:
            return None
        try:
            serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValueError("payload must be JSON serializable") from exc
        if len(serialized.encode("utf-8")) > MAX_STREAM_PAYLOAD_BYTES:
            raise ValueError(f"serialized payload must be at most {MAX_STREAM_PAYLOAD_BYTES} bytes")
        return payload


class AgentOutputResponse(BaseModel):
    id: str = Field(max_length=128)
    agent: str = Field(max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=128)
    content: str = Field(max_length=MAX_STREAM_CONTENT_CHARS)
    kind: Optional[StreamEventKind] = None
    payload: Optional[Dict[str, Any]] = None
    run_id: Optional[str] = Field(default=None, max_length=64)
    sequence: Optional[int] = Field(default=None, ge=0, le=2_147_483_647)
    timestamp: datetime

    model_config = {"from_attributes": True}
