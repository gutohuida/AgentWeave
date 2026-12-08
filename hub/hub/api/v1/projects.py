"""Instance-operator project collection and project resource endpoints."""

from __future__ import annotations

import contextlib
import copy
import logging
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, NoReturn, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    create_model,
    field_validator,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError
from pydantic.fields import FieldInfo
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ... import manager, project_checks
from ...agent_activity import latest_activity_by_agent
from ...agent_status import effective_heartbeat_status
from ...auth import get_operator, get_operator_project
from ...checkpoint_policy import agent_window, threshold_error
from ...db.engine import get_session
from ...db.models import (
    Agent,
    AgentHeartbeat,
    OperatorCredential,
    Project,
    Run,
    Runner,
    SetupDismissal,
)
from ...model_catalog import permission_mode_values, undeclared_model_reason
from ...project_checks import FAST_CHECK_MAX_SECONDS
from ...project_lifecycle import ProjectLifecycleService, RepositoryOfferError
from ...project_setup import (
    ProjectSetup,
    dismiss,
    project_setup,
    project_setups,
    publish_setup_changed,
    show_again,
)
from ...project_test_paths import DEFAULT_TEST_PATHS
from ...project_workspace import (
    ProjectPathError,
    ProjectWorkspaceError,
    raise_workspace_http_error,
    resolve_project_workspace,
)
from ...reach import ReachGrants
from ...runner_provider import has_provider, provider_model_problem
from ...schemas.common import RequestModel
from ...sse import sse_manager
from ...usage_accounting import MAX_TOKEN_BUDGET
from ...utils import persist_event
from ...worker import model_is_declared

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])


class ProjectAgentSummary(BaseModel):
    id: str
    name: str
    color_index: Optional[int]
    status: str
    # Last observed activity, not last heartbeat — see `hub/hub/agent_activity.py` and F17.
    last_seen: Optional[datetime]


class ProjectSummary(BaseModel):
    id: str
    name: str
    working_directory: Optional[str]
    path_display: Optional[str]
    directory_state: str
    last_opened_at: Optional[datetime]
    last_seen_at: Optional[datetime]
    hop_budget: int
    turn_delivery_cap: int
    agent_budget: int
    token_budget: Optional[int]
    allow_agent_jobs: bool
    agents: List[ProjectAgentSummary]
    # What the project still needs before it can work (`a-project-says-what-it-still-needs`).
    setup: ProjectSetup = ProjectSetup()


class ProjectPathRequest(RequestModel):
    path: str = Field(min_length=1, max_length=4096)
    name: Optional[str] = Field(default=None, min_length=1, max_length=256)
    register_copy_as_new: bool = False
    # F736: set by a bare `agentweave` start registering the folder it was run from. Such a start
    # never overwrites a marker naming a project this Hub deleted (it may be another database's
    # binding); an open the operator asks for in the app re-registers it (F609).
    implicit: bool = False


class ProjectRelocateRequest(RequestModel):
    path: str = Field(min_length=1, max_length=4096)


class ProjectCheck(BaseModel):
    """One of a project's checks (`approval-runs-the-projects-checks`): a shell command the Hub runs
    on the work a task's approval would merge. The operator's, and only the operator's."""

    name: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=2000)
    timeout_seconds: int = Field(default=900, ge=10, le=3600)
    # The paths the check covers, as globs over repository-relative paths (`hub/**`,
    # `constraints-dev.txt`). Empty runs it for every task, as before; otherwise it is skipped, and
    # passes, where the merged work changes no file matching one (`checks-wait-less`, FR-6/FR-7).
    paths: List[str] = Field(default_factory=list, max_length=50)
    # Cheap enough to make a builder wait for (`checks-run-before-anyone-reviews`, FR-1): an agent's
    # completion runs the fast checks first and is refused with their output when one fails. A
    # fact about the command, so it is the operator's, beside paths and timeout. Off by default.
    fast: bool = False
    # When the check runs (`checks-know-their-phase-and-give-way-to-the-user`, FR-1): in a task's
    # run before review, in a landing batch's run, or both. A check saved before this reads both.
    phase: Literal["review", "landing", "both"] = "both"
    # The JUnit XML report the check writes, relative to the directory it runs in, and a command
    # that re-runs named tests, its `{tests}` replaced by their ids
    # (`checks-report-which-tests-failed-in-any-language`, FR-1). A check without a report is
    # judged as a whole; one saved before these existed has neither.
    report_path: Optional[str] = Field(default=None, max_length=255)
    rerun_command: Optional[str] = Field(default=None, max_length=2000)
    # How many named tests failing in one run, all passing when re-run, make that run disturbed
    # (`a-disturbed-check-run-is-not-a-pile-of-flaky-tests`, FR-7). `None` is the default, 3.
    disturbed_threshold: Optional[int] = Field(
        default=None,
        ge=project_checks.MIN_DISTURBED_THRESHOLD,
        le=10000,
        description="a whole number of at least 2: how many tests failing at once make a disturbed run",
    )
    # The command a task's pre-review run uses instead of `command` when the Hub knows the files
    # the task changed, its `{changed_files}` replaced by the path of a file listing them
    # (`a-check-can-run-only-the-tests-for-what-a-task-changed`, FR-1, FR-7). Never used at
    # landing, on main, or to confirm a failure (FR-3).
    change_command: Optional[str] = Field(default=None, max_length=2000)

    model_config = {"extra": "forbid"}

    @field_validator("report_path")
    @classmethod
    def relative_report(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        path = value.strip().replace("\\", "/")
        if path.startswith("/") or ":" in path or ".." in path.split("/"):
            raise ValueError(
                f"report_path is relative to the directory the check runs in: {value!r}"
            )
        return path

    @field_validator("rerun_command")
    @classmethod
    def names_the_tests(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        if project_checks.TESTS_PLACEHOLDER not in value:
            raise ValueError(
                f"rerun_command must contain {project_checks.TESTS_PLACEHOLDER}, where the Hub "
                f"puts the ids of the tests to re-run"
            )
        return value.strip()

    @field_validator("change_command")
    @classmethod
    def names_the_changed_files(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        if project_checks.CHANGED_FILES_PLACEHOLDER not in value:
            raise ValueError(
                f"change_command must contain {project_checks.CHANGED_FILES_PLACEHOLDER}, where "
                f"the Hub puts the path of a file listing the files the task changed"
            )
        return value.strip()

    @model_validator(mode="after")
    def fast_is_bounded(self) -> "ProjectCheck":
        if self.fast and self.timeout_seconds > FAST_CHECK_MAX_SECONDS:
            raise ValueError(
                f"a fast check's timeout_seconds is at most {FAST_CHECK_MAX_SECONDS} seconds "
                f"(a completion waits for it); {self.name!r} has {self.timeout_seconds}. Lower "
                f"its timeout or leave it not fast."
            )
        if self.fast and self.phase == "landing":
            # FR-4: a fast check is what an agent's completion waits for, before any review.
            raise ValueError(
                f"{self.name!r} is fast, and a fast check gates an agent's completion before "
                f"review, so it cannot be landing-only. Leave it not fast, or let it run before "
                f"review too."
            )
        return self

    @field_validator("name", "command")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()

    @field_validator("paths")
    @classmethod
    def clean_paths(cls, value: List[str]) -> List[str]:
        cleaned = []
        for pattern in value:
            pattern = pattern.strip().replace("\\", "/")
            if not pattern:
                continue
            if len(pattern) > 255:
                raise ValueError("a path pattern is at most 255 characters")
            if pattern.startswith("/") or ".." in pattern.split("/"):
                raise ValueError(f"paths are relative to the repository root: {pattern!r}")
            if pattern not in cleaned:
                cleaned.append(pattern)
        return cleaned


class GeneratedFiles(BaseModel):
    """The files a command rebuilds from other files, and that command
    (`generated-files-are-rebuilt-when-work-lands-instead-of-sending-it-back`, FR-1). The
    operator's, and only the operator's."""

    paths: List[str] = Field(min_length=1, max_length=50)
    command: str = Field(min_length=1, max_length=2000)
    timeout_seconds: int = Field(default=600, ge=1, le=3600)

    model_config = {"extra": "forbid"}

    @field_validator("command")
    @classmethod
    def command_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()

    @field_validator("paths")
    @classmethod
    def clean_paths(cls, value: List[str]) -> List[str]:
        cleaned: List[str] = []
        for pattern in value:
            pattern = pattern.strip().replace("\\", "/")
            if not pattern:
                continue
            if len(pattern) > 255:
                raise ValueError("a path pattern is at most 255 characters")
            if pattern.startswith("/") or ".." in pattern.split("/"):
                raise ValueError(f"paths are relative to the repository root: {pattern!r}")
            if pattern not in cleaned:
                cleaned.append(pattern)
        if not cleaned:
            raise ValueError("name at least one generated path")
        return cleaned


#: The interval between asks while CI is pending, and the cutoff after which asking on the interval
#: stops, in whole minutes (`the-pr-s-ci-is-the-full-check`, FR-10).
CI_INTERVAL_MINUTES = (1, 60)
CI_CUTOFF_MINUTES = (5, 1440)

#: One test-file pattern (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`,
#: FR-13): a repository-relative glob.
TestPathPattern = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
]

#: One name in the project's list of the CI checks that count (FR-3), as GitHub names a check.
CheckName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


def ci_timing_problems(interval: int, cutoff: int) -> List[str]:
    """Each rule an interval and cutoff break, in words naming it (FR-10); empty when none."""
    problems = []
    low, high = CI_INTERVAL_MINUTES
    if not low <= interval <= high:
        problems.append(
            f"pr_ci_interval_minutes must be whole minutes from {low} to {high}; {interval} is not"
        )
    low, high = CI_CUTOFF_MINUTES
    if not low <= cutoff <= high:
        problems.append(
            f"pr_ci_cutoff_minutes must be whole minutes from {low} to {high}; {cutoff} is not"
        )
    if cutoff < interval:
        problems.append(
            f"pr_ci_cutoff_minutes ({cutoff}) must not be shorter than pr_ci_interval_minutes "
            f"({interval}): asking would stop before the first ask"
        )
    return problems


class ProjectSettings(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    hop_budget: int = Field(ge=1, le=1000)
    turn_delivery_cap: int = Field(ge=1, le=1000)
    agent_budget: int = Field(ge=1, le=1000)
    # Bounded by what the database stores; past it the save answered 500 (F670).
    token_budget: Optional[int] = Field(default=None, gt=0, le=MAX_TOKEN_BUDGET)
    allow_agent_jobs: bool
    # How conversations are named. `truncate` costs nothing and is the default; `generate`
    # spends the operator's tokens on a one-shot spawn, which is their choice to make.
    # Defaulted rather than required so a client written before this field still round-trips.
    conversation_title_mode: Literal["truncate", "generate"] = "truncate"
    # Which of the project's runners does the titling. Null falls back to the agent's own.
    conversation_title_runner_id: Optional[str] = Field(default=None, max_length=64)

    # --- Checkpointing ---
    # `off` by default. `offered` generates a checkpoint at the threshold and leaves the cutover
    # to the operator; `automatic` also opens the successor and archives the predecessor.
    # Generation happens under both, because the offer is "I made one, cut over?" rather than
    # "shall I make one?" — there is nothing to ask permission for, and asking would mean
    # generating later from a context that has degraded in the meantime.
    checkpoint_mode: Literal["off", "offered", "automatic"] = "off"
    checkpoint_threshold_mode: Optional[Literal["percent", "tokens"]] = None
    # Canonical units: 0-100 under `percent`, an actual token count under `tokens`. A surface
    # collecting thousands converts before sending.
    checkpoint_threshold_value: Optional[int] = Field(default=None, gt=0)
    checkpoint_notes_value: Optional[int] = Field(default=None, gt=0)
    checkpoint_runner_id: Optional[str] = Field(default=None, max_length=64)
    checkpoint_model: Optional[str] = Field(default=None, max_length=256)
    # Whether a successor starts working the moment it is handed its checkpoint. Off means an
    # explicit Continue button, not "type a message to get it moving".
    checkpoint_auto_continue: bool = False

    # --- Integration ---
    # The branch approval merges into. Null means "not chosen", and nothing merges. Deliberately
    # not defaulted from a detected name: guessing is safe for a report and unsafe for a write, so
    # a detected branch is offered as a suggestion and takes effect only once it is submitted here.
    main_branch: Optional[str] = Field(default=None, max_length=255)

    # --- Checks ---
    # Run on main plus a task's would-merge commit when the task completes; approval reads the
    # result. Null means no checks, and approval is unchanged.
    checks: Optional[List[ProjectCheck]] = Field(default=None, max_length=20)
    # 'The Hub may override checks' is gone: the known-failing list replaced what it governed
    # (`failures-already-known-are-on-a-list-not-re-argued`, FR-15, migration 0167), and with
    # `extra="forbid"` a request that still sends it is refused.
    # Whether every process a check run starts runs below normal scheduling priority, beneath the
    # operator's own work (`checks-know-their-phase-and-give-way-to-the-user`, FR-5). Off by
    # default, for new and existing projects alike (FR-6).
    checks_give_way: bool = False
    # The path patterns of the project's test files (`evidence-is-shown-to-fail-without-the-change-
    # and-test-edits-are-visible`, FR-13, D8): globs as a check's `paths` take them, which the
    # fails-on-base probe and the test-edit list read. Read as `DEFAULT_TEST_PATHS` where the
    # project stores none, and sent as null to go back to them; stored null while they are the
    # defaults (`write_project_settings`), so a later change of defaults reaches the project.
    test_paths: List[TestPathPattern] = Field(
        default_factory=lambda: list(DEFAULT_TEST_PATHS), min_length=1, max_length=50
    )
    # Quarantine (`the-slow-checks-run-once-per-landing-not-once-per-task-and-flaky-tests-are-
    # quarantined`, FR-9): a test whose flake rate, counting a flip just recorded, is above the
    # threshold is quarantined; it leaves after this many consecutive passes. Read at each decision,
    # so a change applies without a restart and releases or admits nothing by itself.
    quarantine_threshold: float = Field(default=0.05, gt=0, le=1)
    quarantine_exit_passes: int = Field(default=20, ge=1, le=1000)

    # --- Parallel runs (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-15) ---
    # Whether one profile may run several turns at once on different work. Off by default, for new
    # and existing projects alike; read at each start, so a change applies without a restart.
    profiles_run_in_parallel: bool = False
    # The files a command rebuilds, which landing rebuilds instead of sending a conflict back. Null
    # is none, and every conflict sends the task back as before (FR-1, FR-2). Operator only.
    generated_files: Optional[GeneratedFiles] = None

    # --- PR landing (`a-build-lands-as-one-pull-request`) ---
    # Whether a build may land as one GitHub pull request. Off until the operator turns it on, for
    # new and existing projects (FR-1): pushing publishes the work. Turning it on is refused without
    # a GitHub remote and a logged-in GitHub CLI (FR-2).
    pr_landing: bool = False
    # 'One commit per build at push time' is gone: one commit per build comes from the host's own
    # squash merge (`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-
    # what-landed`, FR-2, D1). The column is left unread; the request still accepts the field and
    # ignores it (`ProjectSettingsUpdate`).
    # Whether the Hub keeps the local main and the remote's main at one commit (`local-and-github-
    # main-stay-in-sync`, D9): on by default exactly where PR landing is on; turning PR landing on
    # turns it on too, unless the operator set it here themselves (`main_sync.apply_setting`).
    main_sync: bool = False
    # Which pull-request host the project's PRs are on (`the-pull-request-host-is-one-interface`,
    # FR-4): `auto` (every project until the operator changes it) or `github`, the values of
    # `pr_hosts.HOST_SETTING_VALUES`. Another value is refused 422 `unknown_pr_host` (FR-5), and a
    # change while a pull-request build is open 409 `pr_build_open` (FR-13).
    pr_host: str = Field(default="auto", max_length=32)

    # --- The PR's CI is the full check (`the-pr-s-ci-is-the-full-check`) ---
    # With PR landing on, whether a PR build's approved tasks are pushed without the local
    # landing-phase checks, its CI deciding instead. Off until the operator turns it on; refused
    # while PR landing is off, and turned off with it (FR-1); refused where nothing would be waited
    # for: GitHub marks no check required on main and `pr_ci_check_names` is empty (FR-3).
    pr_ci_full_check: bool = False
    # The check names that count when GitHub marks none required on the PR's base (FR-3).
    pr_ci_check_names: List[CheckName] = Field(default_factory=list, max_length=50)
    # Minutes between asks while a counted check is pending, and after which asking on the interval
    # stops (FR-10). Ranges are judged by `validate_ci_timing`, which names the rule broken.
    pr_ci_interval_minutes: int = 2
    pr_ci_cutoff_minutes: int = 60

    # --- Reach (reach-1019, `hub/hub/reach.py`) ---
    # The posture every agent's run gets when neither its conversation nor the agent states one.
    # Null is the runner's built-in posture; an agent's own default wins over it either way.
    default_permission_mode: Optional[str] = Field(default=None, max_length=32)
    # Roots and hosts the workspace judge allows beyond the workspace; an agent's own replace them.
    reach_grants: Optional[ReachGrants] = None
    # Whether the repository's own OpenCode configuration (its opencode.json and .opencode/)
    # applies to this project's OpenCode agent runs (`opencode-is-a-fourth-runner`, FR-13, D7).
    # `ignored` until the operator says otherwise; any other value is refused with 422.
    opencode_repo_config: Literal["ignored", "honoured"] = "ignored"

    model_config = {"extra": "forbid"}

    @field_validator("default_permission_mode")
    @classmethod
    def known_posture(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        permitted = {item.id for item in permission_mode_values()}
        if value not in permitted:
            raise ValueError(
                "default_permission_mode must be null or one of: " + ", ".join(sorted(permitted))
            )
        return value

    @field_validator("checks")
    @classmethod
    def unique_check_names(cls, value: Optional[List[ProjectCheck]]):
        if value:
            names = [check.name for check in value]
            if len(set(names)) != len(names):
                raise ValueError("check names must be unique within a project")
        return value

    @field_validator("test_paths", mode="before")
    @classmethod
    def default_test_paths(cls, value: Any) -> Any:
        return list(DEFAULT_TEST_PATHS) if value is None else value

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must not be blank")
        return stripped

    @model_validator(mode="after")
    def validate_threshold(self) -> "ProjectSettings":
        """A threshold is a mode and a value together, or neither.

        Half a threshold is not a partial setting to be completed from elsewhere — a value of
        `150` inheriting `percent` reads as 150% and never fires.
        """
        if (self.checkpoint_threshold_mode is None) != (self.checkpoint_threshold_value is None):
            raise ValueError(
                "checkpoint_threshold_mode and checkpoint_threshold_value must be set together"
            )
        if self.checkpoint_threshold_mode is not None:
            # No window here. A threshold is judged against the model of each agent it governs,
            # which a settings body cannot see; the handler warns per agent (F541). The
            # checkpoint worker's `checkpoint_model` is not that window.
            error = threshold_error(self.checkpoint_threshold_mode, self.checkpoint_threshold_value)
            if error:
                raise ValueError(error)
        ci_rules = ci_timing_problems(self.pr_ci_interval_minutes, self.pr_ci_cutoff_minutes)
        if ci_rules:
            raise ValueError("; ".join(ci_rules))
        if self.checkpoint_notes_value is not None:
            if self.checkpoint_threshold_value is None:
                raise ValueError("a notes point needs a threshold to sit below")
            if self.checkpoint_notes_value >= self.checkpoint_threshold_value:
                raise ValueError(
                    "the notes point must be below the checkpoint threshold, or notes are "
                    "written from the context the checkpoint exists to escape"
                )
        return self


#: The body of a settings change: every field of `ProjectSettings`, all optional.
#:
#: The handler has always merged onto what is stored, so that omitting a field means "unchanged".
#: That merge was unreachable — `ProjectSettings` has five required fields, so a body naming only
#: what it wanted to change was refused by request validation before the handler ever ran, and the
#: comment promising otherwise described behaviour nothing could reach.
#:
#: **Derived from `ProjectSettings`, not retyped.** The handler writes back with `setattr` over the
#: merged model's fields, so a field present here and absent there would validate, merge, and
#: silently write nothing. Deriving makes that impossible rather than merely unlikely.
#:
#: Per-field constraints **are** carried over, so that a body with several bad values is answered
#: with all of them rather than with whichever one request validation reached first. Cross-field
#: rules are **not**: `validate_threshold` judges a whole settings object, and a lone notes value is
#: valid when the project already stores the threshold it sits below. Those are re-checked against
#: the merged object at the point of use, which is the only place they can be judged at all.
def _as_optional(field: FieldInfo) -> FieldInfo:
    """The same field, its constraints intact, no longer required."""
    relaxed = copy.deepcopy(field)
    relaxed.default = None
    relaxed.default_factory = None
    return relaxed


ProjectSettingsUpdate = create_model(  # type: ignore[call-overload]
    "ProjectSettingsUpdate",
    __base__=RequestModel,
    **{
        name: (Optional[field.annotation], _as_optional(field))
        for name, field in ProjectSettings.model_fields.items()
    },
    # Retired, accepted and ignored (FR-2, D1): an app window still on the old bundle sends its
    # whole settings object, and refusing the field would fail every save there until it reloads.
    # Dropped from the submission before the merge, so it is never stored or answered.
    pr_single_commit=(Optional[bool], None),
)

#: Fields the settings body accepts and the handler drops unread.
_IGNORED_FIELDS = ("pr_single_commit",)


async def _project_summary(
    session: AsyncSession,
    project: Project,
    *,
    verdicts: Optional[Dict[str, dict]] = None,
    setup: Optional[ProjectSetup] = None,
) -> ProjectSummary:
    # The second roster, and the one the navigation rail actually draws from — `Sidebar` reads
    # `useProjects()`, not `useAgents()`. Archived agents are excluded here as well as in
    # `list_agents`; filtering only that one endpoint left an archived agent still listed in the
    # rail and counted in the project's agent total.
    agents = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.project_id == project.id, Agent.lifecycle == "open")
                .order_by(Agent.name)
            )
        )
        .scalars()
        .all()
    )
    heartbeat_rows = (
        (
            await session.execute(
                select(AgentHeartbeat)
                .where(AgentHeartbeat.project_id == project.id)
                .order_by(AgentHeartbeat.agent, AgentHeartbeat.timestamp.desc())
            )
        )
        .scalars()
        .all()
    )
    latest: dict[str, AgentHeartbeat] = {}
    for heartbeat in heartbeat_rows:
        latest.setdefault(heartbeat.agent, heartbeat)
    # Agents with a direct-spawn run in progress. A Hub-triggered run
    # (agent_trigger.py) never posts a heartbeat, and nothing else in the
    # Hub-native runtime does either, so a heartbeat-only status would leave
    # the rail dot grey for the whole duration of a live run. This mirrors
    # agents.py's `agents_with_active_run`; the two must agree, or the rail
    # and the panels disagree about the same agent.
    running_run_rows = await session.execute(
        select(Run.agent).where(
            Run.project_id == project.id,
            Run.status == "running",
        )
    )
    agents_with_active_run = {name for (name,) in running_run_rows}
    # F17: the rail's "Seen …"/"No activity yet" line reads this. Heartbeats alone never populate
    # it for a Hub-spawned agent, so it is derived from runs and output as well — the same
    # `agent_activity` helper `agents.py` uses, because the rail and the agent panels must not
    # disagree about when the same agent was last busy.
    activity_by_agent = await latest_activity_by_agent(
        session, project.id, [agent.name for agent in agents], heartbeats=latest
    )
    agent_summaries = []
    for agent in agents:
        heartbeat = latest.get(agent.name)
        effective_status, _ = effective_heartbeat_status(heartbeat)
        if agent.name in agents_with_active_run:
            effective_status = "running"
        agent_summaries.append(
            ProjectAgentSummary(
                id=agent.id,
                name=agent.name,
                color_index=agent.color_index,
                status=effective_status,
                last_seen=activity_by_agent.get(agent.name),
            )
        )
    return ProjectSummary(
        id=project.id,
        name=project.name,
        working_directory=project.working_directory,
        path_display=project.working_directory,
        directory_state=project.directory_state,
        last_opened_at=project.last_opened_at,
        last_seen_at=project.last_seen_at,
        hop_budget=project.hop_budget,
        turn_delivery_cap=project.turn_delivery_cap,
        agent_budget=project.agent_budget,
        token_budget=project.token_budget,
        allow_agent_jobs=project.allow_agent_jobs,
        agents=agent_summaries,
        setup=setup or await project_setup(session, project, verdicts=verdicts),
    )


async def _refresh_project_observation(session: AsyncSession, project: Project) -> None:
    """Refresh directory state without making collection reads fail.

    Missing and conflicting projects remain listable so the operator can reach their
    repair action. The workspace resolver records the typed state before raising.
    """
    with contextlib.suppress(ProjectWorkspaceError):
        await resolve_project_workspace(session, project.id)


@router.get("", response_model=List[ProjectSummary])
async def list_projects(
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
) -> List[ProjectSummary]:
    del operator
    projects = (
        (await session.execute(select(Project).order_by(Project.last_opened_at.desc(), Project.id)))
        .scalars()
        .all()
    )
    for project in projects:
        await _refresh_project_observation(session, project)
    await session.commit()
    # One launchability probe per runner for the whole list, not one per project that shares it,
    # and every project's set-up items worked out together (BWYCS-8: ~200 projects took ~25 s).
    verdicts: Dict[str, dict] = {}
    setups = await project_setups(session, projects, verdicts=verdicts)
    return [
        await _project_summary(session, project, verdicts=verdicts, setup=setups[project.id])
        for project in projects
    ]


@router.post("/open", response_model=ProjectSummary)
async def open_project(
    body: ProjectPathRequest,
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    del operator
    try:
        project = await ProjectLifecycleService(session).open_existing(
            body.path,
            name=body.name,
            register_copy_as_new=body.register_copy_as_new,
            implicit=body.implicit,
        )
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)

    await _adopt_detected_main_branch(session, project)

    from ...turn_scheduler import redrain_queued_agents

    await redrain_queued_agents(project.id)
    await sse_manager.broadcast(
        project.id,
        "project_opened",
        {"id": project.id, "name": project.name, "directory_state": project.directory_state},
    )
    return await _project_summary(session, project)


def _detected_main_branch(root) -> Optional[str]:  # noqa: ANN001 -- a workspace root
    """The repository's main branch, or None for a folder that is not a repository. Runs git."""
    from ... import task_integration

    if not task_integration.is_repository(root):
        return None
    return task_integration.detect_main_branch(root)


async def _adopt_detected_main_branch(session: AsyncSession, project: Project) -> None:
    """Take the branch the repository already names, where the project has not chosen one.

    `GET /projects/{id}/main-branch-suggestion` could answer `"master"` the instant a repository was
    opened, and `POST /projects/open` still returned `main_branch: null` — so everything that needs
    a base branch (worktree isolation, conflict detection, evidence footprint re-stamping) stayed
    degraded until the operator went and confirmed in settings the same answer the Hub had already
    computed, with nothing on screen saying so (`scripts/drive/FINDINGS.md`, F4).

    Only into a null. A project that has chosen a branch has made a statement, and re-opening it —
    which is the ordinary way a project is reached after the first time — must not overwrite that
    with whatever `detect_main_branch` currently prefers.

    **And only a null nobody put there** (F1016). An operator who emptied the field meant "nothing
    merges", and an empty value alone cannot say that from "never chosen"; the settings events do:
    a project whose main branch any event ever set or cleared is left alone. Adoption is recorded
    as an event of its own below, so a later clearing is told apart from it the same way.

    Then drains what was waiting on a branch, for the same reason
    `update_project_settings` does: approved work that skipped for want of one cannot be re-approved
    into a merge, because restating a status is a no-op.

    Never fatal. A repository the Hub cannot read is a project that opens with no branch chosen,
    which is exactly where this started; failing the open instead would make a git problem look like
    an unopenable project.
    """
    if project.main_branch:
        return
    if await _main_branch_was_decided(session, project.id):
        return

    from ... import blocking, project_workspace

    try:
        workspace = await project_workspace.resolve_project_workspace(session, project.id)
        # Git, so off the loop: one to three `git rev-parse` on every open held the whole Hub (F1131).
        detected = await blocking.run(_detected_main_branch, workspace.root)
    except Exception:  # noqa: BLE001 - a branch that cannot be detected is not a failure to open
        logger.warning("Could not detect a main branch for %s", project.id, exc_info=True)
        return

    if not detected:
        return

    project.main_branch = detected
    await session.commit()
    # Recorded the way an operator's change is (`update_project_settings`), so the history shows
    # who set the branch and a later clearing is told apart from "never chosen".
    await persist_event(
        session,
        project.id,
        "project_settings_updated",
        {"changed": {"main_branch": {"was": None, "now": detected}}, "by": "hub"},
    )
    await _integrate_what_was_waiting_for_a_branch(session, project.id)


async def _main_branch_was_decided(session: AsyncSession, project_id: str) -> bool:
    """Whether a settings event ever set or cleared this project's main branch."""
    from ...db.models import EventLog

    events = (
        await session.execute(
            select(EventLog.data).where(
                EventLog.project_id == project_id,
                EventLog.event_type == "project_settings_updated",
            )
        )
    ).scalars()
    return any(
        isinstance(data, dict) and "main_branch" in (data.get("changed") or {}) for data in events
    )


@router.post("/create", response_model=ProjectSummary, status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectPathRequest,
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    del operator
    try:
        project = await ProjectLifecycleService(session).create_new(body.path, name=body.name)
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)
    await sse_manager.broadcast(
        project.id,
        "project_created",
        {"id": project.id, "name": project.name, "directory_state": project.directory_state},
    )
    return await _project_summary(session, project)


async def _operator_project_row(project_id: str, session: AsyncSession) -> Project:
    project = await session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return project


@router.get("/{project_id}", response_model=ProjectSummary)
async def get_project_detail(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    project = await _operator_project_row(project_identity[0], session)
    await _refresh_project_observation(session, project)
    await session.commit()
    # The operator opening the project asks GitHub about its builds' open PRs, in the background
    # (`a-build-lands-as-one-pull-request`, FR-9).
    from ... import pull_requests

    pull_requests.notice(project.id, "the operator opened the project")
    return await _project_summary(session, project)


# Kept on the settings body, backed by the conversation-titles job row since 0123
# (`the-hubs-background-jobs-are-configured-on-a-manager-page` D3): the body forbids unknown fields,
# so removing them would break every settings save from an app window still on the old bundle. The
# project columns of the same names are no longer read or written; the downgrade restores them.
_TITLE_FIELDS = ("conversation_title_mode", "conversation_title_runner_id")


async def _project_settings(session: AsyncSession, project: Project) -> ProjectSettings:
    stored = ProjectSettings.model_validate(project, from_attributes=True)
    job = await manager.get_job_row(session, project.id, manager.TITLES)
    return stored.model_copy(
        update={
            "conversation_title_mode": (
                "generate" if job is not None and job.enabled else "truncate"
            ),
            "conversation_title_runner_id": job.runner_id if job is not None else None,
        }
    )


@router.get("/{project_id}/settings", response_model=ProjectSettings)
async def get_project_settings(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSettings:
    project = await _operator_project_row(project_identity[0], session)
    return await _project_settings(session, project)


class CheckUsualDuration(BaseModel):
    """How long a check usually takes here: its last passing results' median and longest."""

    median_seconds: float
    longest_seconds: float
    passes: int


@router.get("/{project_id}/checks/usual-durations")
async def get_check_usual_durations(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Optional[CheckUsualDuration]]:
    """Each configured check's usual duration, by name, shown beside its time limit
    (`checks-know-their-phase-and-give-way-to-the-user`, FR-11). Null for a check with no
    passing result yet."""
    project = await _operator_project_row(project_identity[0], session)
    names = [check["name"] for check in project_checks.configured_checks(project)]
    found = await project_checks.usual_durations(session, project.id, names)
    return {
        name: CheckUsualDuration(**usual) if usual is not None else None
        for name, usual in found.items()
    }


@router.get("/{project_id}/main-branch-suggestion")
async def suggest_main_branch(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """A branch the operator might mean, and the one this project has.

    Still a suggestion and never an assignment — this route changes nothing. It used to be the *only*
    way `main_branch` ever became non-null, which meant a project opened on a repository sat degraded
    until the operator confirmed in settings the answer the Hub had already computed. Since
    2026-08-24 `POST /projects/open` adopts that answer itself (`_adopt_detected_main_branch`), so on
    a git project `chosen` is normally already set by the time anyone asks here, and this route's job
    is the remaining one: showing what the repository suggests next to what the project holds, so the
    operator can change it.
    """
    from ... import blocking, project_workspace, task_integration

    project = await _operator_project_row(project_identity[0], session)
    try:
        workspace = await project_workspace.resolve_project_workspace(session, project.id)
    except project_workspace.ProjectWorkspaceError:
        return {"suggestion": None, "chosen": project.main_branch, "is_repository": False}

    # Git, so off the loop (F1131).
    suggestion = await blocking.run(task_integration.detect_main_branch, workspace.root)
    is_repository = await blocking.run(task_integration.is_repository, workspace.root)
    return {
        "suggestion": suggestion,
        "chosen": project.main_branch,
        "is_repository": is_repository,
    }


class RepositoryPreviewOut(BaseModel):
    """What 'Make this a git repository' would commit (`a-new-project-starts-as-a-git-repository-
    with-an-agents-md`, FR-6): every file, ignored ones left out, and whether AGENTS.md is added."""

    files: List[str]
    agents_md: bool


class RepositoryConfirm(RequestModel):
    #: The list the operator was shown; refused when the folder no longer matches it.
    files: List[str]


#: How each refusal of the offer answers. `preview_stale` and `already_repository` are the
#: folder having moved on from what the operator saw; no git is the Hub's own lack.
_REPOSITORY_OFFER_STATUS = {
    "already_repository": status.HTTP_409_CONFLICT,
    "preview_stale": status.HTTP_409_CONFLICT,
    "git_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "repository_failed": status.HTTP_500_INTERNAL_SERVER_ERROR,
}


def _raise_repository_offer_error(exc: RepositoryOfferError) -> NoReturn:
    raise HTTPException(
        status_code=_REPOSITORY_OFFER_STATUS.get(exc.code, status.HTTP_409_CONFLICT),
        detail={"code": exc.code, "message": str(exc)},
    ) from exc


@router.get("/{project_id}/repository/preview", response_model=RepositoryPreviewOut)
async def preview_repository(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> RepositoryPreviewOut:
    """Every file a first commit of the project's folder would hold. Creates nothing (FR-6)."""
    try:
        preview = await ProjectLifecycleService(session).preview_repository(project_identity[0])
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)
    except RepositoryOfferError as exc:
        _raise_repository_offer_error(exc)
    return RepositoryPreviewOut(files=preview.files, agents_md=preview.agents_md)


@router.post("/{project_id}/repository", response_model=ProjectSettings)
async def make_repository(
    body: RepositoryConfirm,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSettings:
    """The operator confirmed the preview: make the folder a repository with that first commit."""
    project_id = project_identity[0]
    try:
        project = await ProjectLifecycleService(session).make_repository(project_id, body.files)
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)
    except RepositoryOfferError as exc:
        _raise_repository_offer_error(exc)
    # Approved work that skipped for want of a branch can merge now, as on any branch adoption.
    await _integrate_what_was_waiting_for_a_branch(session, project_id)
    settings_now = await _project_settings(session, project)
    await sse_manager.broadcast(project_id, "project_settings_updated", settings_now.model_dump())
    await publish_setup_changed(project_id)
    return settings_now


class ProjectSettingsSaved(ProjectSettings):
    """What a settings save answers: the stored settings, and what the operator should know.

    `warnings` is an answer only. It is never accepted (`ProjectSettingsUpdate` is derived from
    `ProjectSettings`, not from this) and never stored.
    """

    warnings: List[str] = []


async def _threshold_warnings(
    session: AsyncSession, project_id: str, merged: ProjectSettings
) -> List[str]:
    """Agents the project's token threshold cannot fire for (F541, decided: warn, not refuse).

    Only agents that inherit it: one with a threshold of its own is judged when that is set.
    """
    if merged.checkpoint_threshold_mode != "tokens" or merged.checkpoint_threshold_value is None:
        return []
    rows = (
        await session.execute(
            select(Agent, Runner)
            .outerjoin(Runner, Runner.id == Agent.runner_id)
            .where(Agent.project_id == project_id, Agent.lifecycle == "open")
            .order_by(Agent.name)
        )
    ).all()
    warnings = []
    for agent, runner in rows:
        if agent.checkpoint_threshold_mode is not None:
            continue
        window = agent_window(agent, runner)
        error = threshold_error("tokens", merged.checkpoint_threshold_value, context_window=window)
        if error:
            warnings.append(f"{agent.name}: {error}")
    return warnings


async def _agent_budget_warnings(
    session: AsyncSession, project_id: str, merged: ProjectSettings
) -> List[str]:
    """An agent budget set below the agents already open (F728; warn, not refuse: the open
    agents keep working, and only creating another is refused until enough are archived)."""
    open_count = await session.scalar(
        select(func.count())
        .select_from(Agent)
        .where(Agent.project_id == project_id, Agent.lifecycle != "archived")
    )
    if not open_count or open_count <= merged.agent_budget:
        return []
    to_archive = open_count - merged.agent_budget + 1
    return [
        f"The agent budget is now {merged.agent_budget}, but {open_count} agents are open. They "
        f"keep working; no new agent can be created until {to_archive} "
        f"{'is' if to_archive == 1 else 'are'} archived, or the budget is raised."
    ]


#: Refused (422): a pull-request host setting that is not one of `pr_hosts.HOST_SETTING_VALUES`
#: (`the-pull-request-host-is-one-interface`, FR-5).
UNKNOWN_PR_HOST = "unknown_pr_host"
#: Refused (409): changing the host while a pull-request build is open (FR-13).
PR_BUILD_OPEN = "pr_build_open"


async def _refuse_pr_host_change(session: AsyncSession, project_id: str, value: Any) -> None:
    """Refuse a change of the project's pull-request host to *value*: 422 `unknown_pr_host` naming
    the allowed values where it is none of them (FR-5); 409 `pr_build_open` naming the open builds
    while any of the project's pull-request builds is still running, or has a PR neither merged
    nor closed (FR-13). Answers None where the change may be stored."""
    from ... import pr_hosts
    from ...builds import LANDING_PULL_REQUEST, RUNNING
    from ...db.models import Build

    allowed = list(pr_hosts.HOST_SETTING_VALUES)
    if value not in allowed:
        raise HTTPException(
            status_code=422,
            detail={
                "code": UNKNOWN_PR_HOST,
                "allowed": allowed,
                "message": (
                    f"{value!r} is not a pull-request host this Hub knows: the host setting is "
                    f"one of {', '.join(allowed)}"
                ),
            },
        )
    open_builds = (
        (
            await session.execute(
                select(Build.id)
                .where(
                    Build.project_id == project_id,
                    Build.landing == LANDING_PULL_REQUEST,
                    or_(
                        Build.state == RUNNING,
                        and_(
                            Build.pr_number.is_not(None),
                            or_(
                                Build.pr_state.is_(None),
                                Build.pr_state.not_in((pr_hosts.base.MERGED, pr_hosts.base.CLOSED)),
                            ),
                        ),
                    ),
                )
                .order_by(Build.created_at, Build.id)
            )
        )
        .scalars()
        .all()
    )
    if open_builds:
        raise HTTPException(
            status_code=409,
            detail={
                "code": PR_BUILD_OPEN,
                "builds": list(open_builds),
                "message": (
                    "the pull-request host cannot be changed while a pull-request build is open "
                    f"({', '.join(open_builds)}): its pull request's number means nothing on "
                    "another host. Change it once each of them is stopped or finished and its "
                    "pull request merged or closed."
                ),
            },
        )


@dataclass
class ProjectSettingsChange:
    """A project settings save that `validate_project_settings` accepted: what was submitted, the
    stored settings it merges onto and the merged result. `write_project_settings` fills `changed`
    and `settings_now`, which `after_project_settings_commit` reports."""

    project_id: str
    submitted: Dict[str, Any]
    current: ProjectSettings
    merged: ProjectSettings
    main_branch_newly_named: bool
    changed: Dict[str, Any] = dataclass_field(default_factory=dict)
    settings_now: Dict[str, Any] = dataclass_field(default_factory=dict)


@router.put("/{project_id}/settings", response_model=ProjectSettingsSaved)
async def update_project_settings(
    body: ProjectSettingsUpdate,  # type: ignore[valid-type]
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSettingsSaved:
    """Save the project's settings: validated whole, written, committed, then followed up. The three
    steps are separate functions so a settings proposal's Apply runs exactly the same ones
    (`agents-propose-settings-changes-the-operator-edits-and-applies`, D3)."""
    resolved_project_id = project_identity[0]
    project = await _operator_project_row(resolved_project_id, session)
    change = await validate_project_settings(session, project, body.model_dump(exclude_unset=True))
    await write_project_settings(session, project, change)
    await session.commit()
    warnings = await after_project_settings_commit(session, change)
    return ProjectSettingsSaved(**change.merged.model_dump(), warnings=warnings)


async def validate_project_settings(
    session: AsyncSession, project: Project, submitted: Dict[str, Any]
) -> ProjectSettingsChange:
    """Judge a settings save of *project*: *submitted* is the fields sent, as
    `ProjectSettingsUpdate.model_dump(exclude_unset=True)` gives them. Raises `HTTPException` with
    the refusal the Settings screen shows, having written nothing; answers the merged change."""
    resolved_project_id = project.id

    # Merge onto what is stored, rather than replacing from the model's defaults.
    #
    # Every field here carries a default, so a client submitting only the fields it knows about
    # used to reset the rest — silently, with a 200. Observed: a settings save clearing a
    # project's entire checkpoint configuration, because the panel's `ProjectSettingsInput` is a
    # `Pick` of `ProjectSummary` and cannot see those fields at all. The note on
    # `conversation_title_mode` — "defaulted so a client written before this field still
    # round-trips" — was reaching for exactly this and did not achieve it.
    #
    # `exclude_unset` distinguishes "not sent" from "sent as null", so omission means unchanged
    # and a deliberate clear is still expressible.
    current = await _project_settings(session, project)
    submitted = dict(submitted)
    for ignored in _IGNORED_FIELDS:
        submitted.pop(ignored, None)
    # Turning PR landing off turns 'the PR's CI is the full check' off with it (FR-1); naming both,
    # the CI setting on, is refused below.
    if submitted.get("pr_landing") is False and "pr_ci_full_check" not in submitted:
        submitted["pr_ci_full_check"] = False
    # The pull-request host (`the-pull-request-host-is-one-interface`): one of the known values
    # (FR-5), and not changed while a pull-request build is open (FR-13), since a PR's number means
    # nothing on another host. Both refusals leave the stored setting as it was.
    if "pr_host" in submitted and submitted["pr_host"] != project.pr_host:
        await _refuse_pr_host_change(session, resolved_project_id, submitted["pr_host"])
    try:
        # Validated against the *merged* state, not the fragment. Validating the fragment would
        # refuse a lone notes value for wanting a threshold the project already has.
        merged = ProjectSettings.model_validate({**current.model_dump(), **submitted})
    except PydanticValidationError as exc:
        # `include_context=False` because a `model_validator` failure carries the raised
        # `ValueError` itself in `ctx`, which cannot be JSON-encoded — FastAPI turns the 422 into a
        # 500 while serialising the refusal. Latent until a partial body made cross-field rules
        # reachable here at all; every earlier failure was a field error that request validation
        # had already caught and rendered.
        raise HTTPException(
            status_code=422, detail=exc.errors(include_url=False, include_context=False)
        ) from exc

    # Not ForeignKeys — `runners.project_id` already points at `projects`, and closing the loop
    # would make the two unsortable for DDL. Checked here instead, which is also where a
    # cross-project runner id has to be refused anyway.
    for field_name in ("conversation_title_runner_id", "checkpoint_runner_id"):
        runner_id = getattr(merged, field_name)
        if not runner_id:
            continue
        runner = await session.get(Runner, runner_id)
        if runner is None or runner.project_id != resolved_project_id:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unknown runner '{runner_id}': no runner by that id belongs to this project"
                ),
            )
        # A checkpoint runner on a model provider sends `checkpoint_model` to that provider's API
        # as is, so it must be a Claude API model id (a-copilot-agent-uses-hooks-and-its-own-agents
        # design D7, review finding 1). Judged only when the pair is newly set: one stored before
        # the runner gained a provider is ignored at generation instead, and must not block every
        # unrelated settings save.
        pair_changed = (merged.checkpoint_runner_id, merged.checkpoint_model) != (
            project.checkpoint_runner_id,
            project.checkpoint_model,
        )
        if (
            field_name == "checkpoint_runner_id"
            and pair_changed
            and merged.checkpoint_model is not None
            and has_provider(runner.provider_config)
        ):
            problem = provider_model_problem(merged.checkpoint_model, runner.provider_config)
            if problem is not None:
                raise HTTPException(status_code=400, detail=f"checkpoint_model: {problem}")
        # A newly set checkpoint model is one the runner's catalog declares; one stored before it
        # left the catalog keeps working at run (`the-copilot-catalog-tracks-the-cli`, fix-D5
        # wpc3-f), so only a change is judged.
        if (
            field_name == "checkpoint_runner_id"
            and pair_changed
            and merged.checkpoint_model is not None
            and not has_provider(runner.provider_config)
            and not model_is_declared(runner.cli, merged.checkpoint_model)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "checkpoint_model: "
                    f"{undeclared_model_reason(runner.cli, merged.checkpoint_model)}"
                ),
            )
    # A merge target that does not exist would fail silently at approval time, recorded as a skip
    # nobody expected. Refused here instead, where the operator is looking at the field.
    main_branch_newly_named = bool(merged.main_branch) and merged.main_branch != project.main_branch
    if main_branch_newly_named:
        from ... import project_workspace, task_integration

        try:
            workspace = await project_workspace.resolve_project_workspace(
                session, resolved_project_id
            )
        except project_workspace.ProjectWorkspaceError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Project workspace is unavailable, so a branch cannot be checked: {exc}",
            ) from exc
        if not task_integration.branch_exists(workspace.root, merged.main_branch):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"This project has no branch named '{merged.main_branch}'. "
                    "Approval merges into it, so it has to exist first."
                ),
            )

    # PR landing pushes to GitHub through the user's CLI login: turning it on is refused where that
    # cannot work, naming what is missing (`a-build-lands-as-one-pull-request`, FR-2).
    if merged.pr_landing and not project.pr_landing:
        from ... import blocking, pr_hosts, project_workspace

        try:
            workspace = await project_workspace.resolve_project_workspace(
                session, resolved_project_id
            )
        except project_workspace.ProjectWorkspaceError as exc:
            raise HTTPException(
                status_code=409,
                detail=f"Project workspace is unavailable, so its pull-request host remote cannot be checked: {exc}",
            ) from exc
        problem = await blocking.run(pr_hosts.readiness, workspace.root, merged.pr_host)
        if problem is not None:
            raise HTTPException(
                status_code=400,
                detail=problem.detail(f"PR landing cannot be turned on: {problem.message}"),
            )

    # 'The PR's CI is the full check' needs PR landing on (`the-pr-s-ci-is-the-full-check`, FR-1),
    # and something to wait for: a check GitHub marks required on main, or a listed name (FR-3).
    from ... import pull_requests

    if merged.pr_ci_full_check and not merged.pr_landing:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "pr_landing_off",
                "message": (
                    f"'The PR's CI is the full check' ({pull_requests.CI_SETTING}) cannot be "
                    f"turned on while PR landing ({pull_requests.SETTING}) is off: only a "
                    "build landing as a pull request has a PR whose CI could decide. Turn PR "
                    "landing on first."
                ),
            },
        )
    if merged.pr_ci_full_check and (
        not project.pr_ci_full_check
        or list(merged.pr_ci_check_names) != list(project.pr_ci_check_names or [])
    ):
        from ... import blocking, project_workspace

        try:
            workspace = await project_workspace.resolve_project_workspace(
                session, resolved_project_id
            )
        except project_workspace.ProjectWorkspaceError as exc:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Project workspace is unavailable, so GitHub's required checks cannot be "
                    f"read: {exc}"
                ),
            ) from exc
        problem = await blocking.run(
            pull_requests.wait_problem,
            workspace.root,
            merged.main_branch,
            merged.pr_ci_check_names,
            merged.pr_host,
        )
        if problem is not None:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": pull_requests.NOTHING_TO_WAIT_FOR,
                    "message": f"'The PR's CI is the full check' cannot be turned on: {problem}",
                },
            )

    return ProjectSettingsChange(
        project_id=resolved_project_id,
        submitted=submitted,
        current=current,
        merged=merged,
        main_branch_newly_named=main_branch_newly_named,
    )


async def write_project_settings(
    session: AsyncSession, project: Project, change: ProjectSettingsChange
) -> None:
    """Write a validated change to *project* (and the titles job it drives), without committing."""
    from ... import main_sync

    merged = change.merged
    merged.main_sync = main_sync.apply_setting(
        project, change.submitted, pr_landing_now=merged.pr_landing, main_sync_now=merged.main_sync
    )
    settings_now = merged.model_dump()
    before = change.current.model_dump()
    changed = {
        field: {"was": before[field], "now": value}
        for field, value in settings_now.items()
        if before[field] != value
    }
    for field, value in settings_now.items():
        if field not in _TITLE_FIELDS:
            setattr(project, field, value)
    if list(merged.test_paths) == list(DEFAULT_TEST_PATHS):
        project.test_paths = None  # the defaults, read as whatever they are at the time
    if any(field in changed for field in _TITLE_FIELDS):
        await manager.set_job(
            session,
            change.project_id,
            manager.TITLES,
            enabled=merged.conversation_title_mode == "generate",
            runner_id=merged.conversation_title_runner_id,
        )
    change.changed = changed
    change.settings_now = settings_now


async def after_project_settings_commit(
    session: AsyncSession, change: ProjectSettingsChange
) -> List[str]:
    """What a committed settings save sets off: work waiting for a main branch, the scheduled-work
    question, the redrain, the history row and the broadcast. Answers the save's warnings."""
    resolved_project_id = change.project_id
    merged, changed, settings_now = change.merged, change.changed, change.settings_now
    if change.main_branch_newly_named:
        await _integrate_what_was_waiting_for_a_branch(session, resolved_project_id)
    if changed.get("allow_agent_jobs", {}).get("now") is True:
        await _settle_the_scheduled_work_question(session, resolved_project_id)

    from ...turn_scheduler import redrain_queued_agents

    await redrain_queued_agents(resolved_project_id)
    # F238: recorded, not only broadcast. The accounting route persists its budget writes, so a
    # budget changed there reached the project's history and the same budget changed here did not.
    # `changed` is what the history is for; a save that changed nothing records nothing.
    if changed:
        await persist_event(
            session,
            resolved_project_id,
            "project_settings_updated",
            {"changed": changed, "settings": settings_now},
        )
    await sse_manager.broadcast(resolved_project_id, "project_settings_updated", settings_now)
    return await _agent_budget_warnings(
        session, resolved_project_id, merged
    ) + await _threshold_warnings(session, resolved_project_id, merged)


@router.get("/{project_id}/main-notices")
async def list_main_notices(
    include_seen: bool = Query(False),
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The project's main notices (`main_watch`): the open one, if any, or every one newest first
    with `include_seen`. A notice names each commit that moved main outside the Hub's own
    integration, with the old and new tip; nothing was blocked because of it."""
    from ... import main_watch
    from ...db.models import MainNotice

    project_id = project_identity[0]
    await _operator_project_row(project_id, session)
    query = select(MainNotice).where(MainNotice.project_id == project_id)
    if not include_seen:
        query = query.where(MainNotice.seen_at.is_(None))
    rows = (await session.execute(query.order_by(MainNotice.created_at.desc()))).scalars().all()
    return {"notices": [main_watch.view(row) for row in rows]}


@router.get("/{project_id}/check-notices")
async def list_check_notices(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Checks whose latest run ended 'could not run' (`project_checks.could_not_run_notices`):
    landing is waiting on each. There is nothing to dismiss; the check's next run clears it."""
    from ... import project_checks

    project_id = project_identity[0]
    await _operator_project_row(project_id, session)
    return {"notices": await project_checks.could_not_run_notices(session, project_id)}


@router.post("/{project_id}/main-notices/{notice_id}/seen")
async def mark_main_notice_seen(
    notice_id: str,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The operator has seen a main notice: it closes, and the next move opens a new one."""
    from ... import main_watch

    project_id = project_identity[0]
    notice = await main_watch.mark_seen(session, project_id, notice_id, by="operator")
    if notice is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Notice not found")
    await session.commit()
    await sse_manager.broadcast(project_id, "main_notice_seen", {"id": notice.id})
    return main_watch.view(notice)


async def _sync_body(project_id: str, session: AsyncSession, *, run: bool) -> Optional[dict]:
    from ... import main_sync

    await _operator_project_row(project_id, session)
    await session.commit()
    state = await (main_sync.sync_now(project_id) if run else main_sync.current(project_id))
    if run and state is not None:
        from ... import landing_queue

        # Sync now also tries every landing waiting to be pushed, whatever its reason (D6).
        if await landing_queue.retry_awaiting_push([project_id], every_reason=True):
            state = await main_sync.current(project_id) or state
    return state.view() if state is not None else None


@router.get("/{project_id}/main/sync")
async def main_sync_state(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Where the project's local main stands against its remote's main, as the last sync left it
    (`local-and-github-main-stay-in-sync`, D8). Fetches nothing. `{"sync": null}` where the project
    has no remote or the main sync setting is off."""
    return {"sync": await _sync_body(project_identity[0], session, run=False)}


@router.post("/{project_id}/main/sync")
async def sync_main_now(
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Sync now: one sync (fetch, bring in, send out) of the project's main, answering where it then
    stands; `reason` says why the two could not be made equal. `{"sync": null}` where it does not
    apply."""
    return {"sync": await _sync_body(project_identity[0], session, run=True)}


async def _settle_the_scheduled_work_question(session: AsyncSession, project_id: str) -> None:
    """Answer the open "May agents schedule work?" question now that the setting is on (F597,
    decision fix-D10), so the refused agent hears it and the question stops asking something
    already decided. After the settings commit, and never fatal: the setting stands on its own."""
    from ... import refused_capability

    try:
        await refused_capability.settle_when_enabled(
            session, project_id, refused_capability.AGENT_JOBS
        )
    except Exception:  # noqa: BLE001 - never let the question undo the setting that settled it
        logger.warning(
            "Could not answer the scheduled-work question for %s", project_id, exc_info=True
        )
        await session.rollback()


async def _integrate_what_was_waiting_for_a_branch(session: AsyncSession, project_id: str) -> None:
    """Merge the approved work that skipped because no main branch was named.

    The skip reads "choose one in the project's settings". The operator has just done that, and
    without this nothing happens — approving again cannot re-run the merge, because restating a
    status is a no-op. Following the instruction would accomplish nothing, which is the defect.

    Deliberately only that reason (D8): naming a branch says nothing about a dirty checkout or one
    parked elsewhere, and a merge that failed outright wants a person.

    Wrapped, and after the commit above: the operator changed a setting, and that must stand or
    fall on its own terms. A git problem here is recorded as a skip like any other, not as a
    failure to save.
    """
    from ... import task_integration
    from ...task_transition_service import retry_integration
    from ...task_transitions import operator

    try:
        waiting = await task_integration.tasks_skipped_for_want_of_a_main_branch(
            session, project_id
        )
        for task in waiting:
            await retry_integration(session, task, operator())
        if waiting:
            await session.commit()
            # Through the landing queue (`approved-work-merges-in-batches`).
            from ... import landing_queue

            await landing_queue.settle(project_id)
    except Exception:  # noqa: BLE001 - never let a merge undo the setting that asked for it
        logger.warning(
            "Could not re-attempt integration after naming a main branch for %s",
            project_id,
            exc_info=True,
        )
        await session.rollback()


@router.post("/{project_id}/relocate", response_model=ProjectSummary)
async def relocate_project(
    body: ProjectRelocateRequest,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    try:
        project = await ProjectLifecycleService(session).relocate(project_identity[0], body.path)
    except ProjectPathError as exc:
        if exc.code == "project_not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Project not found"
            ) from exc
        raise_workspace_http_error(exc)
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)

    from ...turn_scheduler import redrain_queued_agents

    await redrain_queued_agents(project.id)
    await sse_manager.broadcast(
        project.id,
        "project_relocated",
        {"id": project.id, "name": project.name, "directory_state": project.directory_state},
    )
    await publish_setup_changed(project.id)
    return await _project_summary(session, project)


async def _setup_dismissal(project_id: str, item: str, session: AsyncSession, undo: bool):
    project = await _operator_project_row(project_id, session)
    try:
        await (show_again if undo else dismiss)(session, project_id, item)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "setup_item_not_dismissable",
                "message": (
                    f"'{item}' cannot be dismissed: only the repository, profiles and "
                    "specification items can be. Without a folder, or an agent that runs, "
                    "nothing in this project works."
                ),
            },
        ) from exc
    summary = await _project_summary(session, project)
    await publish_setup_changed(project_id)
    return summary


class OfferedProfile(RequestModel):
    """One of the setup offer's two profiles: a name, an optional charter, and what it runs on:
    a runner of the project's, or a catalog model by `provider` and `model`, whose plain runner is
    reused or made as `POST /agents` does (F1204)."""

    name: str = Field(min_length=1, max_length=32)
    charter_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    runner_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    provider: Optional[str] = Field(default=None, min_length=1, max_length=16)
    model: Optional[str] = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _one_way_to_run(self) -> "OfferedProfile":
        if self.model is not None and self.provider is None:
            raise ValueError("provider is required when model is given")
        if (self.runner_id is None) == (self.provider is None):
            raise ValueError("Give runner_id, or provider and model, not both or neither")
        return self


class OfferedProfilesCreate(RequestModel):
    builder: OfferedProfile
    checker: OfferedProfile


class OfferedProfileCreated(BaseModel):
    id: str
    name: str
    runner_id: str
    charter_id: Optional[str]
    color_index: int


class OfferedProfilesCreated(BaseModel):
    builder: OfferedProfileCreated
    checker: OfferedProfileCreated


@router.post(
    "/{project_id}/setup/profiles",
    response_model=OfferedProfilesCreated,
    status_code=status.HTTP_201_CREATED,
)
async def create_offered_profiles(
    body: OfferedProfilesCreate,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> OfferedProfilesCreated:
    """The setup offer (`profiles-threads-and-builds-everywhere` D6, FR-8): a builder and a checker
    profile, created in one transaction, after which the offer is gone.

    409 naming the problem when the two names are equal, a name is taken (archived and folded
    profiles keep theirs), a runner or charter is not the project's, or a model is not in the
    catalog; nothing is created then.
    """
    from ... import project_workspace
    from .agents import add_operator_agent, announce_agent_created

    project_id = project_identity[0]
    await _operator_project_row(project_id, session)
    try:
        await project_workspace.resolve_project_workspace(session, project_id)
    except ProjectWorkspaceError as exc:
        raise_workspace_http_error(exc)
    if body.builder.name.casefold() == body.checker.name.casefold():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"The builder and the checker are both named '{body.checker.name}': "
                "one profile cannot check its own work, so give them different names."
            ),
        )
    created = []
    try:
        for role, entry in (("builder", body.builder), ("checker", body.checker)):
            try:
                created.append(
                    await add_operator_agent(
                        session,
                        project_id,
                        name=entry.name,
                        runner_id=entry.runner_id,
                        provider=entry.provider,
                        model=entry.model,
                        charter_id=entry.charter_id,
                        taken=[agent.name for agent in created],
                    )
                )
            except HTTPException as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT, detail=f"The {role}: {exc.detail}"
                ) from exc
    except HTTPException:
        await session.rollback()
        raise
    if await session.get(SetupDismissal, (project_id, "profiles")) is None:
        session.add(SetupDismissal(project_id=project_id, item="profiles"))
    await session.commit()
    for agent in created:
        await session.refresh(agent)
        await announce_agent_created(session, project_id, agent)
    builder, checker = (
        OfferedProfileCreated(
            id=agent.id,
            name=agent.name,
            runner_id=agent.runner_id,
            charter_id=agent.charter_id,
            color_index=agent.color_index,
        )
        for agent in created
    )
    return OfferedProfilesCreated(builder=builder, checker=checker)


@router.put("/{project_id}/setup/dismissed/{item}", response_model=ProjectSummary)
async def dismiss_setup_item(
    item: str,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    """'Not for this project': hide a set-up item in every place it shows, across restarts.

    Only `repository` is accepted (`a-project-says-what-it-still-needs`, FR-3); any other item
    answers 400 and records nothing.
    """
    return await _setup_dismissal(project_identity[0], item, session, undo=False)


@router.delete("/{project_id}/setup/dismissed/{item}", response_model=ProjectSummary)
async def show_setup_item_again(
    item: str,
    project_identity: Tuple[str, str] = Depends(get_operator_project),
    session: AsyncSession = Depends(get_session),
) -> ProjectSummary:
    """'Show it again': undo a dismissal. Idempotent; the same items as dismissal are accepted."""
    return await _setup_dismissal(project_identity[0], item, session, undo=True)


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: str,
    remove_private: bool = Query(False),
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Remove a project and every row scoped to it. Never touches the project's directory.

    `remove_private=true` also removes its private vault entries first (fix-D1, F592); the delete
    dialog asks, checked by default. Without it they are kept, so a caller that does not say
    deletes exactly as before. A shared private location or a failed removal answers 409 and
    deletes nothing.

    Instance-level operation (`Depends(get_operator)`, not `get_project`) — deleting a
    project is a decision about the Hub's collection, not something a credential scoped
    to operate inside one project has standing to do (design.md "Authentication and
    route shape").
    """
    del operator
    try:
        summary = await ProjectLifecycleService(session).delete(
            project_id, remove_private=remove_private
        )
    except ProjectPathError as exc:
        if exc.code == "project_not_found":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Project not found"
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    # Broadcast after delete()'s own commit has succeeded, not before — round 1 review's
    # watch item. The row is already gone by the time we get here; `summary` was captured
    # by delete() ahead of the sweep for exactly this purpose.
    await sse_manager.broadcast(
        summary.id,
        "project_deleted",
        {"id": summary.id, "name": summary.name},
    )
    return None
