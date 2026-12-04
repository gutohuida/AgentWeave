"""Settings proposals: an agent (or Hub code) names settings it would change, and only the operator's
Apply changes anything (`agents-propose-settings-changes-the-operator-edits-and-applies`, D1, D4).

`create` is the one way a proposal is made: the agent route calls it with `source="agent"` and the
run's identity, and Hub code (the later harness-repair slice) with `source="manager"`. It refuses a
malformed proposal before writing anything (FR-2), records each entry's value at proposal time, and
broadcasts `settings_proposal_created` after the commit. Creating a proposal changes no setting
(FR-3): this module never writes one.

`present` is a proposal as the operator routes serve it, each entry's current value read when the
response is built (FR-6, FR-7).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import settings_registry as registry
from .db.models import SettingsProposal
from .sse import sse_manager
from .utils import short_id

STATUSES = ("open", "applied", "discarded")
SOURCES = ("agent", "manager")

PURPOSE_MISSING = "purpose_missing"
OVERLAPPING_SETTINGS = "overlapping_settings"
NO_ENTRIES = "no_entries"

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
