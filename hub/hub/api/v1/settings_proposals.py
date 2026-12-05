"""The operator's settings-proposal routes
(`agents-propose-settings-changes-the-operator-edits-and-applies`, D4).

Under `/api/v1/projects/{project_id}`, operator credential only. Each proposal is served with every
entry's current value read now, so a change made since the proposal is shown beside the value it
had then (FR-6, FR-7). Agents propose through `/agent-actions/settings-proposals`; only the operator
applies or discards, here (D4).
"""

from typing import Any, List, Literal, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ... import settings_proposals, settings_registry
from ...auth import get_project
from ...db.engine import get_session

router = APIRouter(prefix="/settings-proposals", tags=["settings-proposals"])


@router.get("")
async def list_settings_proposals(
    status_filter: Literal["open", "applied", "discarded", "all"] = Query("open", alias="status"),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The project's proposals in a status (default `open`), newest first."""
    project_id = project[0]
    reader = settings_registry.Reader(session, project_id)
    rows = await settings_proposals.list_for(session, project_id, status_filter)
    return {"proposals": [await settings_proposals.present(session, row, reader) for row in rows]}


@router.get("/{proposal_id}")
async def get_settings_proposal(
    proposal_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    row = await _proposal(session, project[0], proposal_id)
    return await settings_proposals.present(session, row)


class ApplyEntry(BaseModel):
    setting: str = Field(..., max_length=512)
    value: Any = None

    model_config = {"extra": "forbid"}


class ApplyBody(BaseModel):
    """The rows the operator left in the proposal, with their values as left (FR-15): the card's
    edits travel here, never as a saved draft (D4)."""

    entries: List[ApplyEntry] = Field(
        default_factory=list, max_length=settings_proposals.MAX_ENTRIES
    )

    model_config = {"extra": "forbid"}


async def _proposal(session: AsyncSession, project_id: str, proposal_id: str):
    row = await settings_proposals.get(session, project_id, proposal_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No settings proposal '{proposal_id}'"
        )
    return row


@router.post("/{proposal_id}/apply")
async def apply_settings_proposal(
    proposal_id: str,
    body: ApplyBody,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Save the settings left in the proposal, all or none (FR-9, FR-10). 422 `apply_refused`
    naming each refused setting with its screen's reason, `setting_not_in_proposal` or
    `no_entries`, each having saved nothing; 409 `proposal_not_open` with the proposal as it
    stands."""
    row = await _proposal(session, project[0], proposal_id)
    try:
        applied, warnings = await settings_proposals.apply(
            session, row, [entry.model_dump() for entry in body.entries]
        )
    except settings_proposals.DecisionRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return {**await settings_proposals.present(session, applied), "warnings": warnings}


@router.post("/{proposal_id}/discard")
async def discard_settings_proposal(
    proposal_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Close the proposal, changing no setting (FR-11); 409 `proposal_not_open` once decided."""
    row = await _proposal(session, project[0], proposal_id)
    try:
        discarded = await settings_proposals.discard(session, row)
    except settings_proposals.DecisionRefusedError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return await settings_proposals.present(session, discarded)
