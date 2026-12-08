"""Every setting the operator can set, by one dotted address
(`agents-propose-settings-changes-the-operator-edits-and-applies`, D2, D7).

An address names one setting, the same way for agents, routes and the UI:

- `project.<field>`: a `ProjectSettings` field; `project.checks` is the whole list of checks
- `project.checks.<check name>.<field>`: one field of an existing check
- `agent.<agent name>.<field>`, and `agent.<agent name>.config.<key>` for one config key
- `runner.<runner id>.<field>`, `charter.<charter id>.<field>`, `job.<job id>.<field>`,
  `manager_job.<key>.<field>`

Runners, charters and jobs are named by id, so a rename does not break an open proposal; agents by
name, which is their identity. Each kind lists the fields that may be proposed and the ones excluded
with the reason, and `test_settings_proposals.py` fails when a settings model gains a field that is
in neither (FR-4). Every setting carries the words its Settings screen uses (`label`, `group`), its
`value_type`, its `options` when it is a choice, and whether it may be left unset (`nullable`), so
the proposal card edits it with the right control and never shows a raw address or a stored word.

**Credentials** (D7). `agent.<name>.config.env_vars` (and `mcp_servers`, which carries server
environments) are excluded: never proposable, never read. A proposed value that `redact_secrets`
would change, or that carries an `aw_` credential, is refused `credential_value`, which covers a
token pasted into a free-text field such as runner flags. Every value `read_settings` answers with
passes through `redact_value`.

Proposals change existing settings only: creating or deleting a runner, charter, agent or job is not
a setting change, so an address whose target does not exist is `unknown_setting`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .runner_events import redact_secrets

#: What kind of value a setting takes (D4): the card's control is chosen from it.
VALUE_TYPES = ("number", "boolean", "text", "list", "choice", "structured")

#: Any AgentWeave credential: an operator key or a run token. `redact_secrets` catches an
#: `aw_live_` key; a run token is matched here too, so neither travels through a proposal or a read.
_AW_CREDENTIAL_RE = re.compile(r"(?<![A-Za-z0-9_])aw_(?:live|run)_[A-Za-z0-9_=-]+")

UNKNOWN_SETTING = "unknown_setting"
CREDENTIAL_SETTING = "credential_setting"
CREDENTIAL_VALUE = "credential_value"


class SettingError(Exception):
    """An address that names no proposable setting: `code` is `unknown_setting` or
    `credential_setting`, `message` says why in words."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Choice:
    value: str
    label: str
    description: Optional[str] = None


@dataclass(frozen=True)
class SettingSpec:
    label: str
    value_type: str
    nullable: bool = False
    options: Optional[Tuple[Choice, ...]] = None
    #: The Settings screen's section, for project settings ("Landing"); unused elsewhere.
    section: str = ""


@dataclass(frozen=True)
class Kind:
    key: str
    proposable: Dict[str, SettingSpec]
    #: Field -> why it cannot be proposed.
    excluded: Dict[str, str] = field(default_factory=dict)


def _choice(*pairs: Tuple[str, str, Optional[str]]) -> Tuple[Choice, ...]:
    return tuple(Choice(value, label, description) for value, label, description in pairs)


def _permission_choices() -> Tuple[Choice, ...]:
    from .model_catalog import permission_mode_values

    details = {
        "acceptEdits": "Edits files without asking; asks before running commands.",
        "workspace": "Works freely inside its own workspace; anything beyond it is refused.",
        "manual": "Asks you before every action.",
        "bypassPermissions": "Does anything without asking, outside the workspace too.",
    }
    return tuple(Choice(v.id, v.label, details.get(v.id)) for v in permission_mode_values())


def _pr_host_choices() -> Tuple[Choice, ...]:
    from .pr_hosts import HOST_SETTING_VALUES

    words = {
        "auto": ("Auto", "Reads the remote to decide."),
        "github": ("GitHub", "Pull requests are opened on GitHub."),
    }
    return tuple(
        Choice(value, *words.get(value, (value, None)))  # type: ignore[arg-type]
        for value in HOST_SETTING_VALUES
    )


_CHECKPOINT_MODES = _choice(
    ("off", "Off", "Threads are never cut over."),
    ("offered", "Offered", "You are asked when a thread is getting full."),
    ("automatic", "Automatic", "Cut over without asking when it is full."),
)
_THRESHOLD_MODES = _choice(
    ("percent", "Percent of the context window", None),
    ("tokens", "Tokens", None),
)


def _project_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "project",
        {
            "name": s("Name", "text", section="General"),
            "hop_budget": s("Hop budget", "number", section="Collaboration"),
            "turn_delivery_cap": s("Deliveries per turn", "number", section="Collaboration"),
            "agent_budget": s("Profile budget", "number", section="Budgets"),
            "token_budget": s("Token budget", "number", True, section="Budgets"),
            "allow_agent_jobs": s(
                "Profiles may start jobs, flows and loops", "boolean", section="Collaboration"
            ),
            "conversation_title_mode": s(
                "Thread titles",
                "choice",
                options=_choice(
                    ("truncate", "Shortened first message", "Costs nothing."),
                    ("generate", "Written by a model", "Spends tokens on a one-shot run."),
                ),
                section="Manager",
            ),
            "conversation_title_runner_id": s(
                "Thread titles runner", "text", True, section="Manager"
            ),
            "checkpoint_mode": s(
                "Checkpoints", "choice", options=_CHECKPOINT_MODES, section="Checkpoints"
            ),
            "checkpoint_threshold_mode": s(
                "Checkpoint at, measured in",
                "choice",
                True,
                options=_THRESHOLD_MODES,
                section="Checkpoints",
            ),
            "checkpoint_threshold_value": s("Checkpoint at", "number", True, section="Checkpoints"),
            "checkpoint_notes_value": s("Ask for notes at", "number", True, section="Checkpoints"),
            "checkpoint_runner_id": s("Checkpoint runner", "text", True, section="Checkpoints"),
            "checkpoint_model": s("Checkpoint model", "text", True, section="Checkpoints"),
            "checkpoint_auto_continue": s(
                "Continue automatically", "boolean", section="Checkpoints"
            ),
            "main_branch": s("Main branch", "text", True, section="Landing"),
            "checks": s("Checks", "structured", True, section="Checks"),
            "checks_give_way": s("Checks give way to me", "boolean", section="Checks"),
            "test_paths": s("Test file patterns", "list", section="Checks"),
            "quarantine_threshold": s("Quarantine above flake rate", "number", section="Checks"),
            "quarantine_exit_passes": s("Passes to leave quarantine", "number", section="Checks"),
            "profiles_run_in_parallel": s(
                "Profiles run in parallel", "boolean", section="Collaboration"
            ),
            "generated_files": s("Generated files", "structured", True, section="Checks"),
            "pr_landing": s("Land builds as pull requests", "boolean", section="Landing"),
            "main_sync": s("Keep local and remote main in step", "boolean", section="Landing"),
            "pr_host": s(
                "Pull-request host", "choice", options=_pr_host_choices(), section="Landing"
            ),
            "pr_ci_full_check": s("The PR's CI is the full check", "boolean", section="Landing"),
            "pr_ci_check_names": s("CI check names", "list", section="Landing"),
            "pr_ci_interval_minutes": s("CI asked every (minutes)", "number", section="Landing"),
            "pr_ci_cutoff_minutes": s(
                "CI asking stops after (minutes)", "number", section="Landing"
            ),
            "default_permission_mode": s(
                "Default permissions",
                "choice",
                True,
                options=_permission_choices(),
                section="Permissions",
            ),
            "reach_grants": s("Granted reach", "structured", True, section="Permissions"),
            "opencode_repo_config": s(
                "The repository's own OpenCode setup",
                "choice",
                options=_choice(
                    ("ignored", "Ignored", None),
                    ("honoured", "Honoured", None),
                ),
                section="Permissions",
            ),
        },
    )


def _check_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "check",
        {
            "name": s("Name", "text"),
            "command": s("Command", "text"),
            "timeout_seconds": s("Timeout (seconds)", "number"),
            "paths": s("Paths", "list"),
            "fast": s("Fast", "boolean"),
            "phase": s(
                "Runs",
                "choice",
                options=_choice(
                    ("review", "Before review", None),
                    ("landing", "At landing", None),
                    ("both", "Before review and at landing", None),
                ),
            ),
            "report_path": s("Report path", "text", True),
            "rerun_command": s("Re-run command", "text", True),
            "disturbed_threshold": s("Disturbed at (tests)", "number", True),
            "change_command": s("Changed-files command", "text", True),
        },
    )


def _agent_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "agent",
        {
            "description": s("Description", "text", True),
            "runner_id": s("Runner", "text", True),
            "pool": s("Runner pool", "structured"),
            "charter_id": s("Charter", "text", True),
            "default_permission_mode": s(
                "Default permissions", "choice", True, options=_permission_choices()
            ),
            "reach_grants": s("Own granted reach", "structured", True),
            "permission_timeout_seconds": s("A permission decision (seconds)", "number", True),
            "question_timeout_seconds": s("An answer to a question (seconds)", "number", True),
            "checkpoint_mode": s("Checkpoints", "choice", True, options=_CHECKPOINT_MODES),
            "checkpoint_threshold_mode": s(
                "Checkpoint at, measured in", "choice", True, options=_THRESHOLD_MODES
            ),
            "checkpoint_threshold_value": s("Checkpoint at", "number", True),
            "checkpoint_notes_value": s("Ask for notes at", "number", True),
            "can_read_checkpoints": s("Read other profiles' checkpoints", "boolean"),
            "can_recall": s("Recall what a checkpoint cites", "boolean"),
            "can_accept_evidence": s("Accept or reject evidence", "boolean"),
            "can_admin_specs": s("Keep the specs true", "boolean"),
        },
        {
            "config": (
                "a container, not one setting: holds env_vars, a credential; its other keys are "
                "named one by one as agent.<name>.config.<key>"
            ),
            "provider": "not stored: choosing a provider and model resolves to runner_id",
            "model": "not stored: choosing a provider and model resolves to runner_id",
        },
    )


def _agent_config_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "agent_config",
        {
            "read_only": s("Read only", "boolean", True),
            "yolo": s("Full access (older spelling of the default permissions)", "boolean", True),
            "runner": s("Runner (session config)", "text", True),
            "model": s("Model (session config)", "text", True),
            "cli": s("CLI (session config)", "text", True),
            "hub_client": s("Hub client", "text", True),
            "copilot_review_agents": s("Review agents", "list", True),
            "copilot_github_mcp": s("GitHub server", "boolean", True),
            "copilot_context_window": s("Copilot context window", "number", True),
        },
        {
            "env_vars": "credential: environment values handed to the agent's runs",
            "mcp_servers": "credential: MCP server definitions carry their own environments",
        },
    )


def _runner_kind() -> Kind:
    from .db.models import RUNNER_TRANSPORTS

    s = SettingSpec
    return Kind(
        "runner",
        {
            "name": s("Name", "text"),
            "model": s("Model", "text", True),
            "flags": s("Flags", "list", True),
            "provider_config": s("Provider", "structured", True),
            "transport": s(
                "Transport",
                "choice",
                True,
                options=tuple(Choice(value, value.upper()) for value in RUNNER_TRANSPORTS),
            ),
        },
    )


def _charter_kind() -> Kind:
    s = SettingSpec
    return Kind("charter", {"name": s("Name", "text"), "content": s("Content", "text")})


#: Job fields that live on the job's loop row, not the job's own.
_LOOP_FIELDS = ("purpose", "stop_at", "stop_when_queue_empties", "spec_document_id")


def _job_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "job",
        {
            "name": s("Name", "text"),
            "message": s("Message", "text"),
            "cron": s("Schedule (cron)", "text"),
            "session_mode": s(
                "Session",
                "choice",
                options=_choice(
                    ("new", "New each firing", None),
                    ("resume", "Resume the last", None),
                ),
            ),
            "enabled": s("Enabled", "boolean"),
            "agent": s("Profile", "text"),
            "purpose": s("Purpose", "text"),
            "stop_at": s("Stops at", "text", True),
            "stop_when_queue_empties": s("Stops when its queue empties", "boolean"),
            "spec_document_id": s("Specification document", "text", True),
        },
        {
            "stop_reason": "an action, not a setting: giving it stops the loop",
            "work_needs_evidence": "fixed when the loop is created; the route refuses a change",
        },
    )


def _manager_job_kind() -> Kind:
    s = SettingSpec
    return Kind(
        "manager_job",
        {
            "enabled": s("On", "boolean"),
            "runner_id": s("Runner", "text", True),
            "model": s("Model", "text", True),
            "mode": s(
                "Fires",
                "choice",
                options=_choice(
                    ("automatic", "Automatically", "On its triggers."),
                    ("button", "On the button", "Only when you press its button."),
                ),
            ),
        },
    )


_KINDS: Optional[Dict[str, Kind]] = None


def kinds() -> Dict[str, Kind]:
    """Every kind of setting, by key. Built on first use: a few choices are read from the catalog."""
    global _KINDS
    if _KINDS is None:
        _KINDS = {
            kind.key: kind
            for kind in (
                _project_kind(),
                _check_kind(),
                _agent_kind(),
                _agent_config_kind(),
                _runner_kind(),
                _charter_kind(),
                _job_kind(),
                _manager_job_kind(),
            )
        }
    return _KINDS


@dataclass(frozen=True)
class Address:
    """A parsed address: the kind, the target it names (a check name, agent name, id or key;
    empty for `project`) and the field."""

    setting: str
    kind: str
    target: str
    field: str

    @property
    def spec(self) -> SettingSpec:
        return kinds()[self.kind].proposable[self.field]


def _unknown(setting: str, why: str) -> SettingError:
    return SettingError(UNKNOWN_SETTING, f"{setting!r} names no setting: {why}")


def _field_of(kind_key: str, setting: str, field_name: str) -> str:
    kind = kinds()[kind_key]
    if field_name in kind.excluded:
        reason = kind.excluded[field_name]
        code = CREDENTIAL_SETTING if reason.startswith("credential") else UNKNOWN_SETTING
        raise SettingError(code, f"{setting!r} cannot be proposed: {reason}")
    if field_name not in kind.proposable:
        raise _unknown(
            setting, f"no field {field_name!r}; one of: {', '.join(sorted(kind.proposable))}"
        )
    return field_name


def parse(setting: Any) -> Address:
    """The address *setting* names, or `SettingError`. Syntax and field only: whether the target
    exists is `describe`'s question."""
    if not isinstance(setting, str) or not setting.strip():
        raise _unknown(str(setting), "an address is a dotted name such as project.main_branch")
    setting = setting.strip()
    head, _, rest = setting.partition(".")
    if head == "project":
        if rest.startswith("checks."):
            name, _, field_name = rest[len("checks.") :].rpartition(".")
            if not name or not field_name:
                raise _unknown(setting, "a check's field is project.checks.<check name>.<field>")
            return Address(setting, "check", name, _field_of("check", setting, field_name))
        if not rest or "." in rest:
            raise _unknown(setting, "a project setting is project.<field>")
        return Address(setting, "project", "", _field_of("project", setting, rest))
    if head in ("agent", "runner", "charter", "job", "manager_job"):
        target, _, field_name = rest.partition(".")
        if not target or not field_name:
            raise _unknown(setting, f"a {head} setting is {head}.<{head} id or name>.<field>")
        if head == "agent" and field_name.startswith("config."):
            key = field_name[len("config.") :]
            if not key or "." in key:
                raise _unknown(setting, "one config key is agent.<name>.config.<key>")
            return Address(setting, "agent_config", target, _field_of("agent_config", setting, key))
        if "." in field_name:
            raise _unknown(setting, f"a {head} setting is {head}.<{head} id or name>.<field>")
        return Address(setting, head, target, _field_of(head, setting, field_name))
    raise _unknown(setting, "it starts with project, agent, runner, charter, job or manager_job")


def carries_credential(value: Any) -> bool:
    """Whether *value* holds anything `redact_secrets` would hide, or an `aw_` credential."""
    return redact_value(value) != value


def redact_value(value: Any) -> Any:
    """*value* as an agent may read it: `redact_secrets`, then any `aw_` credential replaced."""
    redacted = redact_secrets(value)
    return _scrub_aw(redacted)


def _scrub_aw(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _scrub_aw(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_aw(item) for item in value]
    if isinstance(value, str):
        return _AW_CREDENTIAL_RE.sub("<redacted>", value)
    return value


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


class Reader:
    """Reads settings of one project, holding the rows it loaded for the length of one request."""

    def __init__(self, session: AsyncSession, project_id: str) -> None:
        self.session = session
        self.project_id = project_id
        self._project_settings: Optional[Dict[str, Any]] = None

    async def project_settings(self) -> Dict[str, Any]:
        if self._project_settings is None:
            from .api.v1.projects import _project_settings
            from .db.models import Project

            project = await self.session.get(Project, self.project_id)
            if project is None:
                raise _unknown("project", "the project does not exist")
            settings = await _project_settings(self.session, project)
            self._project_settings = settings.model_dump(mode="json")
        return self._project_settings

    async def _agent(self, name: str):
        from .db.models import Agent

        return (
            (
                await self.session.execute(
                    select(Agent).where(Agent.project_id == self.project_id, Agent.name == name)
                )
            )
            .scalars()
            .first()
        )

    async def _owned(self, model, row_id: str):
        row = await self.session.get(model, row_id)
        if row is None or row.project_id != self.project_id:
            return None
        return row

    async def describe(self, address: Address) -> Dict[str, Any]:
        """The setting *address* names, with its current value: `{setting, label, group,
        value_type, options, nullable, value}`. `SettingError(unknown_setting)` when its target
        does not exist in this project."""
        group, value = await self._read(address)
        spec = address.spec
        return {
            "setting": address.setting,
            "label": spec.label,
            "group": group,
            "value_type": spec.value_type,
            "options": (
                [
                    {"value": c.value, "label": c.label, "description": c.description}
                    for c in spec.options
                ]
                if spec.options is not None
                else None
            ),
            "nullable": spec.nullable,
            "value": _json(value),
        }

    async def _read(self, address: Address) -> Tuple[str, Any]:
        from .db.models import AIJob, Charter, Loop, Runner

        kind, target, name = address.kind, address.target, address.field
        missing = _unknown(
            address.setting, f"this project has no {kind.replace('_', ' ')} {target!r}"
        )
        if kind == "project":
            settings = await self.project_settings()
            return f"Project ▸ {address.spec.section}", settings.get(name)
        if kind == "check":
            settings = await self.project_settings()
            for check in settings.get("checks") or []:
                if check.get("name") == target:
                    return f"Checks ▸ {target}", check.get(name)
            raise _unknown(address.setting, f"this project has no check named {target!r}")
        if kind in ("agent", "agent_config"):
            agent = await self._agent(target)
            if agent is None:
                raise _unknown(address.setting, f"this project has no profile named {target!r}")
            group = f"Profiles ▸ {agent.name}"
            if kind == "agent_config":
                return group, (agent.config or {}).get(name)
            if name == "pool":
                from .agent_pool import pool_out

                return group, await pool_out(self.session, agent)
            return group, getattr(agent, name)
        if kind == "runner":
            runner = await self._owned(Runner, target)
            if runner is None:
                raise missing
            return f"Runners ▸ {runner.name}", getattr(runner, name)
        if kind == "charter":
            charter = await self._owned(Charter, target)
            if charter is None:
                raise missing
            return f"Charters ▸ {charter.name}", getattr(charter, name)
        if kind == "job":
            job = await self._owned(AIJob, target)
            if job is None or job.archived_at is not None:
                raise missing
            group = f"Jobs ▸ {job.name}"
            if name in _LOOP_FIELDS:
                loop = (
                    (await self.session.execute(select(Loop).where(Loop.job_id == job.id)))
                    .scalars()
                    .first()
                )
                return group, getattr(loop, name) if loop is not None else None
            return group, getattr(job, name)
        if kind == "manager_job":
            from . import manager

            spec = manager.job_spec(target)
            if spec is None:
                raise missing
            job = await manager.get_job(self.session, self.project_id, target)
            return f"Manager ▸ {spec.title}", job.get(name)
        raise missing  # pragma: no cover - parse admits no other kind

    async def every_address(self) -> List[Address]:
        """Every setting this project has that may be proposed, in a stable order."""
        from . import manager
        from .db.models import Agent, AIJob, Charter, Runner

        k = kinds()
        out: List[Address] = []
        for name in k["project"].proposable:
            out.append(Address(f"project.{name}", "project", "", name))
        settings = await self.project_settings()
        for check in settings.get("checks") or []:
            for name in k["check"].proposable:
                out.append(
                    Address(f"project.checks.{check['name']}.{name}", "check", check["name"], name)
                )

        async def rows(model) -> list:
            return list(
                (
                    await self.session.execute(
                        select(model)
                        .where(model.project_id == self.project_id)
                        .order_by(model.created_at, model.id)
                    )
                )
                .scalars()
                .all()
            )

        for agent in await rows(Agent):
            for name in k["agent"].proposable:
                out.append(Address(f"agent.{agent.name}.{name}", "agent", agent.name, name))
            for name in k["agent_config"].proposable:
                out.append(
                    Address(f"agent.{agent.name}.config.{name}", "agent_config", agent.name, name)
                )
        for kind, model in (("runner", Runner), ("charter", Charter), ("job", AIJob)):
            for row in await rows(model):
                if kind == "job" and row.archived_at is not None:
                    continue
                for name in k[kind].proposable:
                    out.append(Address(f"{kind}.{row.id}.{name}", kind, row.id, name))
        for spec in manager.JOBS:
            for name in k["manager_job"].proposable:
                out.append(Address(f"manager_job.{spec.key}.{name}", "manager_job", spec.key, name))
        return out

    async def read_settings(self, prefix: str = "") -> List[Dict[str, Any]]:
        """`[{setting, label, group, value}]` for every proposable setting whose address starts
        with *prefix*, each value redacted (D7). An excluded setting is never read."""
        prefix = (prefix or "").strip()
        found = []
        for address in await self.every_address():
            if not address.setting.startswith(prefix):
                continue
            described = await self.describe(address)
            found.append(
                {
                    "setting": described["setting"],
                    "label": described["label"],
                    "group": described["group"],
                    "value": redact_value(described["value"]),
                }
            )
        return found
