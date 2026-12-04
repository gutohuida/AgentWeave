"""The operator's settings-proposal routes
(`agents-propose-settings-changes-the-operator-edits-and-applies`, D4).

Under `/api/v1/projects/{project_id}`, operator credential only. Each proposal is served with every
entry's current value read now, so a change made since the proposal is shown beside the value it
had then (FR-6, FR-7). Agents propose through `/agent-actions/settings-proposals`; only the operator
applies.
"""

from typing import Literal, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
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
    row = await settings_proposals.get(session, project[0], proposal_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No settings proposal '{proposal_id}'"
        )
    return await settings_proposals.present(session, row)
