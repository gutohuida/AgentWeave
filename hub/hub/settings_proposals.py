"""Settings proposals: an agent (or Hub code) names settings it would change, and only the operator's
Apply changes anything (`agents-propose-settings-changes-the-operator-edits-and-applies`, D1, D4).

`create` is the one way a proposal is made: the agent route calls it with `source="agent"` and the
run's identity, and Hub code (the later harness-repair slice) with `source="manager"`. It refuses a
malformed proposal before writing anything (FR-2), records each entry's value at proposal time, and
broadcasts `settings_proposal_created` after the commit. Creating a proposal changes no setting
(FR-3): only the operator's Apply does.

`present` is a proposal as the operator routes serve it, each entry's current value read when the
response is built (FR-6, FR-7).

`apply` saves the settings the operator left in a proposal, all or none (FR-9, FR-10, FR-15, D3).
The entries are grouped by the route that saves them (the project, one agent, one runner, ...) and
merged into the body that route takes, so cross-field rules see the combined result. Each target is
judged and staged by the very functions its route calls (`validate_*`, `write_*`), in a savepoint,
and only when none is refused is everything committed at once, the proposal marked applied in the
same commit. Each route's `after_*_commit` then runs, as after a save on its own screen; one that
fails is a warning, never a refusal, since the settings are saved by then. `discard` closes a
proposal and changes no setting (FR-11).
"""

from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import settings_registry as registry
from .db.models import SettingsProposal
from .sse import sse_manager
from .utils import short_id

logger = logging.getLogger(__name__)

STATUSES = ("open", "applied", "discarded")
SOURCES = ("agent", "manager")

PURPOSE_MISSING = "purpose_missing"
OVERLAPPING_SETTINGS = "overlapping_settings"
NO_ENTRIES = "no_entries"
APPLY_REFUSED = "apply_refused"
SETTING_NOT_IN_PROPOSAL = "setting_not_in_proposal"
PROPOSAL_NOT_OPEN = "proposal_not_open"

#: Who decides a proposal: only the operator applies or discards one (FR-3).
OPERATOR = "operator"

#: Bounds on what one proposal may carry: generous for any real change, and a stop for a runaway.
MAX_ENTRIES = 50
MAX_PURPOSE_CHARS = 2000
MAX_SUMMARY_CHARS = 2000


class ProposalRefusedError(Exception):
    """A proposal refused whole, naming the offending entry: `code`, `entry` (its index, or None
    when the proposal as a whole is refused), `setting` and `message`."""

    def __init__(
        self, code: str, message: str, *, entry: Optional[int] = None, setting: Any = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.entry = entry
        self.setting = setting

    def detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "entry": self.entry,
            "setting": self.setting,
            "message": self.message,
        }


def _overlap(addresses: List[registry.Address]) -> Optional[int]:
    """The index of the first entry that names a setting another entry already covers: the same
    address twice, or `project.checks` beside a field of one check."""
    seen = set()
    whole_checks = any(a.kind == "project" and a.field == "checks" for a in addresses)
    for index, address in enumerate(addresses):
        if address.setting in seen or (whole_checks and address.kind == "check"):
            return index
        seen.add(address.setting)
    return None


async def create(
    session: AsyncSession,
    project_id: str,
    *,
    source: str,
    entries: Any,
    summary: str = "",
    from_agent: Optional[str] = None,
    run_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> SettingsProposal:
    """Record a proposal and broadcast it, or raise `ProposalRefusedError` having written nothing.

    *entries* is `[{setting, value, purpose}]`. Refusals, first offending entry first:
    `no_entries`, `purpose_missing`, `unknown_setting` (no such address, or no such target in
    this project), `credential_setting` (an excluded credential address), `credential_value` (a
    value carrying a secret), `overlapping_settings`. Values are not otherwise judged here: the
    operator may edit them, and Apply judges what is saved.
    """
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    if not isinstance(entries, list) or not entries:
        raise ProposalRefusedError(NO_ENTRIES, "a proposal names at least one setting")
    if len(entries) > MAX_ENTRIES:
        raise ProposalRefusedError(NO_ENTRIES, f"a proposal names at most {MAX_ENTRIES} settings")
    summary = (summary or "").strip()[:MAX_SUMMARY_CHARS]

    reader = registry.Reader(session, project_id)
    addresses: List[registry.Address] = []
    stored: List[Dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ProposalRefusedError(
                registry.UNKNOWN_SETTING,
                f"entry {index} is not an object of setting, value and purpose",
                entry=index,
            )
        setting = entry.get("setting")
        purpose = entry.get("purpose")
        if not isinstance(purpose, str) or not purpose.strip():
            raise ProposalRefusedError(
                PURPOSE_MISSING,
                f"entry {index} ({setting}) has no purpose: say why the setting should change",
                entry=index,
                setting=setting,
            )
        try:
            address = registry.parse(setting)
            current = await reader.describe(address)
        except registry.SettingError as exc:
            raise ProposalRefusedError(exc.code, exc.message, entry=index, setting=setting) from exc
        value = entry.get("value")
        if registry.carries_credential(value):
            raise ProposalRefusedError(
                registry.CREDENTIAL_VALUE,
                f"entry {index} ({setting}) carries what looks like a credential; a proposal "
                "never carries a secret. Ask the operator to set it themselves.",
                entry=index,
                setting=setting,
            )
        addresses.append(address)
        stored.append(
            {
                "setting": address.setting,
                # Redacted as `present` redacts the current value, so the two compare like for like
                # and no secret is stored in a proposal (D7).
                "value_at_proposal": registry.redact_value(current["value"]),
                "proposed_value": value,
                "purpose": purpose.strip()[:MAX_PURPOSE_CHARS],
            }
        )
    overlap = _overlap(addresses)
    if overlap is not None:
        raise ProposalRefusedError(
            OVERLAPPING_SETTINGS,
            f"entry {overlap} ({addresses[overlap].setting}) overlaps another entry: name each "
            "setting once, and either project.checks or fields of one check, not both",
            entry=overlap,
            setting=addresses[overlap].setting,
        )

    proposal = SettingsProposal(
        id=f"sprop-{short_id()}",
        project_id=project_id,
        source=source,
        from_agent=from_agent,
        run_id=run_id,
        conversation_id=conversation_id,
        summary=summary,
        entries=stored,
        status="open",
    )
    session.add(proposal)
    await session.commit()
    await session.refresh(proposal)
    await sse_manager.broadcast(
        project_id,
        "settings_proposal_created",
        {"id": proposal.id, "status": proposal.status, "conversation_id": conversation_id},
    )
    return proposal


async def get(
    session: AsyncSession, project_id: str, proposal_id: str
) -> Optional[SettingsProposal]:
    row = await session.get(SettingsProposal, proposal_id)
    if row is None or row.project_id != project_id:
        return None
    return row


async def list_for(
    session: AsyncSession, project_id: str, status: str = "open"
) -> List[SettingsProposal]:
    """The project's proposals in *status* (`all` for every one), newest first."""
    query = select(SettingsProposal).where(SettingsProposal.project_id == project_id)
    if status != "all":
        query = query.where(SettingsProposal.status == status)
    query = query.order_by(SettingsProposal.created_at.desc(), SettingsProposal.id.desc())
    return list((await session.execute(query)).scalars().all())


async def present(
    session: AsyncSession, proposal: SettingsProposal, reader: Optional[registry.Reader] = None
) -> Dict[str, Any]:
    """The proposal as the operator routes serve it (D4): each entry with the registry's words and
    value type, and `current_value` read now, so a change made since is shown (FR-7)."""
    reader = reader or registry.Reader(session, proposal.project_id)
    applied = {item["setting"]: item.get("value") for item in proposal.applied_entries or []}
    entries = []
    for stored in proposal.entries or []:
        setting = stored["setting"]
        try:
            described = await reader.describe(registry.parse(setting))
        except registry.SettingError:
            # The setting's target went away since (a check removed, a runner deleted): the row
            # still says what was proposed, with nothing current to show.
            described = {
                "label": setting,
                "group": "",
                "value_type": "structured",
                "options": None,
                "nullable": True,
                "value": None,
            }
        current = registry.redact_value(described["value"])
        entries.append(
            {
                "setting": setting,
                "label": described["label"],
                "group": described["group"],
                "value_type": described["value_type"],
                "options": described["options"],
                "nullable": described["nullable"],
                "purpose": stored.get("purpose", ""),
                "value_at_proposal": stored.get("value_at_proposal"),
                "proposed_value": stored.get("proposed_value"),
                "current_value": current,
                "changed_since_proposal": current != stored.get("value_at_proposal"),
                "applied": setting in applied,
                "applied_value": applied.get(setting),
            }
        )
    return {
        "id": proposal.id,
        "source": proposal.source,
        "from_agent": proposal.from_agent,
        "run_id": proposal.run_id,
        "conversation_id": proposal.conversation_id,
        "summary": proposal.summary,
        "status": proposal.status,
        "created_at": proposal.created_at.isoformat() if proposal.created_at else None,
        "decided_by": proposal.decided_by,
        "decided_at": proposal.decided_at.isoformat() if proposal.decided_at else None,
        "entries": entries,
    }


# --- apply and discard (D3, D4) -------------------------------------------------------------------


class DecisionRefusedError(Exception):
    """Apply or Discard refused, nothing saved: `status` is the HTTP status and `detail` the D4
    body (`apply_refused` with `refusals`, `setting_not_in_proposal`, `no_entries`, or
    `proposal_not_open` with the proposal as it now stands)."""

    def __init__(self, status: int, detail: Dict[str, Any]) -> None:
        super().__init__(detail.get("code"))
        self.status = status
        self.detail = detail


#: What runs after the commit, as after a save on the setting's own screen: answers its warnings.
AfterCommit = Callable[[], Awaitable[List[str]]]
Items = List[Tuple[registry.Address, Any]]


def _errors_reason(errors: Any) -> str:
    parts = []
    for error in errors:
        if not isinstance(error, dict):
            continue
        loc = [str(part) for part in error.get("loc", ()) if part != "body"]
        message = str(error.get("msg", "is not valid"))
        parts.append(f"{'.'.join(loc)}: {message}" if loc else message)
    return "; ".join(parts) or "refused"


def _reason(detail: Any) -> str:
    """A route's refusal in the words its screen shows."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        for key in ("message", "reason", "detail"):
            if isinstance(detail.get(key), str):
                return str(detail[key])
        return str(detail)
    if isinstance(detail, list):
        return _errors_reason(detail)
    return str(detail)


def _target_of(address: registry.Address) -> Tuple[str, str]:
    """The settings route an address is saved through: a check is a project setting, a config key
    an agent's."""
    if address.kind in ("project", "check"):
        return ("project", "")
    if address.kind == "agent_config":
        return ("agent", address.target)
    return (address.kind, address.target)


def _no_follow_up() -> AfterCommit:
    async def after() -> List[str]:
        return []

    return after


async def _stage_project(session: AsyncSession, project_id: str, items: Items) -> AfterCommit:
    from .api.v1 import projects as route
    from .db.models import Project

    project = await session.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    submitted: Dict[str, Any] = {}
    checks: Optional[List[Dict[str, Any]]] = None
    for address, value in items:
        if address.kind == "project":
            submitted[address.field] = value
            continue
        if checks is None:
            current = await route._project_settings(session, project)
            checks = copy.deepcopy(current.model_dump()["checks"] or [])
        check = next((c for c in checks if c.get("name") == address.target), None)
        if check is None:
            raise HTTPException(
                status_code=422, detail=f"This project has no check named '{address.target}'."
            )
        check[address.field] = value
    if checks is not None:
        submitted["checks"] = checks
    # Parsed as the Settings route's request body is, before the route itself judges it.
    parsed = route.ProjectSettingsUpdate.model_validate(submitted)
    change = await route.validate_project_settings(
        session, project, parsed.model_dump(exclude_unset=True)
    )
    await route.write_project_settings(session, project, change)

    async def after() -> List[str]:
        return await route.after_project_settings_commit(session, change)

    return after


async def _stage_agent(
    session: AsyncSession, project_id: str, name: str, items: Items
) -> AfterCommit:
    from .api.v1 import agents as route

    body: Dict[str, Any] = {}
    for address, value in items:
        if address.kind == "agent_config":
            body.setdefault("config", {})[address.field] = value
        else:
            body[address.field] = value
    agent_row, session_data = await route.validate_agent_patch(session, project_id, name, body)
    follow_up = await route.write_agent_patch(session, project_id, agent_row, session_data, body)

    async def after() -> List[str]:
        await route.after_agent_patch_commit(session, project_id, agent_row, follow_up)
        return []

    return after


async def _stage_runner(
    session: AsyncSession, project_id: str, runner_id: str, items: Items
) -> AfterCommit:
    from . import binaries
    from .api.v1 import runners as route
    from .db.models import Runner
    from .schemas.runners import RunnerUpdate

    binaries.forget()  # as the route does first: which CLIs exist is looked up again
    runner = await session.get(Runner, runner_id)
    if runner is None or runner.project_id != project_id:
        raise HTTPException(status_code=404, detail="Runner not found")
    body = RunnerUpdate.model_validate({address.field: value for address, value in items})
    change = await route.validate_runner_update(session, project_id, runner, body)
    route.write_runner_update(runner, change)

    async def after() -> List[str]:
        await route.after_runner_update_commit(project_id)
        return []

    return after


async def _stage_charter(
    session: AsyncSession, project_id: str, charter_id: str, items: Items
) -> AfterCommit:
    from .api.v1 import charters as route
    from .db.models import Charter
    from .schemas.charters import CharterUpdate

    charter = await session.get(Charter, charter_id)
    if charter is None or charter.project_id != project_id:
        raise HTTPException(status_code=404, detail="Charter not found")
    body = CharterUpdate.model_validate({address.field: value for address, value in items})
    route.validate_charter_update(charter, body)
    route.write_charter_update(charter, body)
    return _no_follow_up()


async def _stage_job(
    session: AsyncSession, project_id: str, job_id: str, items: Items
) -> AfterCommit:
    from .api.v1 import jobs as route
    from .db.models import AIJob
    from .schemas.jobs import JobUpdate

    job = await session.get(AIJob, job_id)
    if job is None or job.project_id != project_id:
        raise HTTPException(status_code=404, detail="Job not found")
    body = JobUpdate.model_validate({address.field: value for address, value in items})
    # The operator's own change: no agent or run headers, as from the Jobs screen.
    await route.validate_job_update(session, project_id, job, body)
    update_scheduler = await route.write_job_update(session, project_id, job, body, None, None)

    async def after() -> List[str]:
        await session.refresh(job)
        await route.after_job_update_commit(session, job, update_scheduler)
        return []

    return after


async def _stage_manager_job(
    session: AsyncSession, project_id: str, key: str, items: Items
) -> AfterCommit:
    from .api.v1 import manager as route

    body = route.JobUpdate.model_validate({address.field: value for address, value in items})
    fields = await route.validate_manager_job_update(session, project_id, key, body)
    await route.write_manager_job_update(session, project_id, key, fields)
    return _no_follow_up()


async def _stage(
    session: AsyncSession, project_id: str, target: Tuple[str, str], items: Items
) -> AfterCommit:
    """Judge and stage one target's settings through its route's own functions, uncommitted.
    Raises `HTTPException` or a validation error with the refusal its screen gives."""
    kind, key = target
    if kind == "project":
        return await _stage_project(session, project_id, items)
    if kind == "agent":
        return await _stage_agent(session, project_id, key, items)
    if kind == "runner":
        return await _stage_runner(session, project_id, key, items)
    if kind == "charter":
        return await _stage_charter(session, project_id, key, items)
    if kind == "job":
        return await _stage_job(session, project_id, key, items)
    if kind == "manager_job":
        return await _stage_manager_job(session, project_id, key, items)
    raise HTTPException(
        status_code=422, detail=f"no route saves {kind} settings"
    )  # pragma: no cover


async def _try_stage(
    session: AsyncSession,
    project_id: str,
    target: Tuple[str, str],
    items: Items,
    *,
    keep: bool,
) -> Tuple[Optional[str], Optional[AfterCommit]]:
    """Stage one target inside a savepoint: `(None, after_commit)` when it is accepted, or
    `(reason, None)` when refused, the savepoint rolled back. With `keep` false the savepoint is
    rolled back either way, which is how a refusal is traced to one setting."""
    savepoint = await session.begin_nested()
    try:
        after = await _stage(session, project_id, target, items)
    except HTTPException as exc:
        await savepoint.rollback()
        return _reason(exc.detail), None
    except PydanticValidationError as exc:
        await savepoint.rollback()
        return _errors_reason(exc.errors(include_url=False, include_context=False)), None
    except BaseException:
        await savepoint.rollback()
        raise
    if keep:
        await savepoint.commit()
    else:
        await savepoint.rollback()
    return None, after


async def _not_open(session: AsyncSession, proposal_id: str) -> DecisionRefusedError:
    """409 `proposal_not_open`, carrying the proposal as it now stands, so a card loaded before the
    decision shows it decided, with who and when (D6)."""
    row = await _reloaded(session, proposal_id)
    return DecisionRefusedError(
        409,
        {
            "code": PROPOSAL_NOT_OPEN,
            "message": f"this proposal was {row.status} and is no longer open",
            "proposal": await present(session, row),
        },
    )


async def _reloaded(session: AsyncSession, proposal_id: str) -> SettingsProposal:
    row = await session.get(SettingsProposal, proposal_id, populate_existing=True)
    if row is None:  # pragma: no cover - proposals are never deleted
        raise LookupError(proposal_id)
    return row


async def _mark_decided(
    session: AsyncSession,
    proposal_id: str,
    status: str,
    decided_by: str,
    applied_entries: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Close the proposal if it is still open, uncommitted: false when another decision won."""
    result = await session.execute(
        update(SettingsProposal)
        .where(SettingsProposal.id == proposal_id, SettingsProposal.status == "open")
        .values(
            status=status,
            decided_by=decided_by,
            decided_at=datetime.now(timezone.utc),
            applied_entries=applied_entries,
        )
        .execution_options(synchronize_session=False)
    )
    return bool(getattr(result, "rowcount", 0))


def _refusal(address: registry.Address, reason: str) -> Dict[str, Any]:
    return {"setting": address.setting, "label": address.spec.label, "reason": reason}


def _apply_refused(refusals: List[Dict[str, Any]]) -> DecisionRefusedError:
    return DecisionRefusedError(
        422,
        {
            "code": APPLY_REFUSED,
            "message": "Nothing was saved. "
            + "; ".join(f"{r['label']}: {r['reason']}" for r in refusals),
            "refusals": refusals,
        },
    )


async def apply(
    session: AsyncSession,
    proposal: SettingsProposal,
    entries: Any,
    *,
    decided_by: str = OPERATOR,
) -> Tuple[SettingsProposal, List[str]]:
    """Save *entries* (`[{setting, value}]`: the rows the operator left, with their values as left)
    all or none, and mark the proposal applied. Answers the proposal and the saves' warnings, or
    raises `DecisionRefusedError` having saved nothing (D4)."""
    project_id, proposal_id = proposal.project_id, proposal.id
    if proposal.status != "open":
        raise await _not_open(session, proposal_id)
    if not isinstance(entries, list) or not entries:
        raise DecisionRefusedError(
            422,
            {
                "code": NO_ENTRIES,
                "message": "Apply needs at least one setting left in the proposal",
            },
        )
    proposed = {stored["setting"] for stored in proposal.entries or []}
    chosen: Dict[str, Any] = {}
    refusals: List[Dict[str, Any]] = []
    grouped: Dict[Tuple[str, str], Items] = {}
    for entry in entries:
        setting = entry.get("setting") if isinstance(entry, dict) else None
        if setting not in proposed:
            # Only a setting the proposal names is saved through it: Apply never adds one (FR-15).
            raise DecisionRefusedError(
                422,
                {
                    "code": SETTING_NOT_IN_PROPOSAL,
                    "setting": setting,
                    "message": (
                        f"{setting!r} is not in this proposal; for another setting, ask the agent "
                        "for a new proposal"
                    ),
                },
            )
        address = registry.parse(setting)
        if setting in chosen:
            refusals.append(_refusal(address, "named twice in one Apply"))
            continue
        chosen[setting] = entry.get("value")
        grouped.setdefault(_target_of(address), []).append((address, entry.get("value")))

    if refusals:
        raise _apply_refused(refusals)

    applied_entries = [
        {"setting": setting, "value": registry.redact_value(value)}
        for setting, value in chosen.items()
    ]
    # The proposal is claimed first, and the claim is what makes all-or-nothing hold: it is the
    # transaction's first write, so every savepoint below is nested inside one real transaction.
    # Under SQLite's driver no transaction begins before a write, so a savepoint opened first is
    # the outermost one and releasing it commits (observed: a refused agent route left the check
    # timeout staged before it saved). A refusal rolls the claim back with everything else.
    if not await _mark_decided(session, proposal_id, "applied", decided_by, applied_entries):
        # Decided elsewhere meanwhile.
        await session.rollback()
        raise await _not_open(session, proposal_id)

    after_commits: List[Tuple[str, AfterCommit]] = []
    refused_targets: List[Tuple[Tuple[str, str], str]] = []
    for target, items in grouped.items():
        reason, after = await _try_stage(session, project_id, target, items, keep=True)
        if reason is not None:
            refused_targets.append((target, reason))
        elif after is not None:
            after_commits.append((items[0][0].setting, after))

    if refused_targets:
        # Nothing is kept (FR-9). A refused target is traced to its own setting where that setting
        # alone is refused; a refusal no single setting causes (a cross-field rule) names them all.
        # Traced inside a claim rolled back afterwards, for the same reason as above.
        await session.rollback()
        await _mark_decided(session, proposal_id, "applied", decided_by, applied_entries)
        for target, reason in refused_targets:
            items = grouped[target]
            alone: List[Dict[str, Any]] = []
            if len(items) > 1:
                for item in items:
                    item_reason, _ = await _try_stage(
                        session, project_id, target, [item], keep=False
                    )
                    if item_reason is not None:
                        alone.append(_refusal(item[0], item_reason))
            refusals.extend(alone or [_refusal(address, reason) for address, _ in items])
        await session.rollback()
        raise _apply_refused(refusals)

    await session.commit()

    warnings: List[str] = []
    for setting, after in after_commits:
        try:
            warnings.extend(await after())
        except Exception as exc:  # noqa: BLE001 - saved already: a failed follow-up is a warning
            logger.warning("What follows saving %s failed", setting, exc_info=True)
            await session.rollback()
            warnings.append(f"{setting} was saved, but what follows a save did not finish: {exc}")
    await sse_manager.broadcast(
        project_id, "settings_proposal_decided", {"id": proposal_id, "status": "applied"}
    )
    return await _reloaded(session, proposal_id), warnings


async def discard(
    session: AsyncSession, proposal: SettingsProposal, *, decided_by: str = OPERATOR
) -> SettingsProposal:
    """Close *proposal* without changing any setting (FR-11), or raise `DecisionRefusedError`
    (409 `proposal_not_open`) when it is already decided."""
    project_id, proposal_id = proposal.project_id, proposal.id
    if proposal.status != "open" or not await _mark_decided(
        session, proposal_id, "discarded", decided_by
    ):
        await session.rollback()
        raise await _not_open(session, proposal_id)
    await session.commit()
    await sse_manager.broadcast(
        project_id, "settings_proposal_decided", {"id": proposal_id, "status": "discarded"}
    )
    return await _reloaded(session, proposal_id)
