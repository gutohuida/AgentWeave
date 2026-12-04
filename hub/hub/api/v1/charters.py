"""Charter endpoints — CRUD for authored agent behavior records."""

from typing import List, Tuple

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...auth import get_project
from ...db.engine import get_session
from ...db.models import Agent, Charter
from ...schemas.charters import CharterCreate, CharterResponse, CharterUpdate
from ...utils import short_id

router = APIRouter(prefix="/charters", tags=["charters"])


@router.post("", response_model=CharterResponse, status_code=status.HTTP_201_CREATED)
async def create_charter(
    body: CharterCreate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    charter = Charter(
        id=f"charter-{short_id()}",
        project_id=project_id,
        name=body.name,
        content=body.content,
    )
    session.add(charter)
    await session.commit()
    await session.refresh(charter)
    return charter


@router.get("", response_model=List[CharterResponse])
async def list_charters(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    # `charters` has a String primary key, so it is a rowid table: the rowid breaks a created_at
    # tie in insert order (F177).
    result = await session.execute(
        select(Charter)
        .where(Charter.project_id == project_id)
        .order_by(Charter.created_at, literal_column("charters.rowid"))
    )
    return result.scalars().all()


@router.get("/{charter_id}", response_model=CharterResponse)
async def get_charter(
    charter_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    charter = await session.get(Charter, charter_id)
    if charter is None or charter.project_id != project_id:
        raise HTTPException(status_code=404, detail="Charter not found")
    return charter


@router.patch("/{charter_id}", response_model=CharterResponse)
async def update_charter(
    charter_id: str,
    body: CharterUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    charter = await session.get(Charter, charter_id)
    if charter is None or charter.project_id != project_id:
        raise HTTPException(status_code=404, detail="Charter not found")

    validate_charter_update(charter, body)
    write_charter_update(charter, body)
    await session.commit()
    await session.refresh(charter)
    return charter


def validate_charter_update(charter: Charter, body: CharterUpdate) -> None:
    """Judge a charter change. `CharterUpdate` already bounds both fields, so nothing more is
    refused; kept as its own step so a settings proposal's Apply runs the same three as this route
    (`agents-propose-settings-changes-the-operator-edits-and-applies`, D3). A charter save has no
    follow-up after its commit."""
    del charter, body


def write_charter_update(charter: Charter, body: CharterUpdate) -> None:
    """Write a charter change, without committing."""
    if body.name is not None:
        charter.name = body.name
    if body.content is not None:
        charter.content = body.content


@router.delete("/{charter_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_charter(
    charter_id: str,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    charter = await session.get(Charter, charter_id)
    if charter is None or charter.project_id != project_id:
        raise HTTPException(status_code=404, detail="Charter not found")

    # An archived agent can never appear here: agent_lifecycle.archive() releases charter_id
    # on archival, so this select only ever finds open agents. Do not restore the binding here
    # without revisiting that invariant first.
    bound = await session.execute(
        select(Agent.name).where(Agent.project_id == project_id, Agent.charter_id == charter_id)
    )
    bound_names = bound.scalars().all()
    if bound_names:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Charter is bound to agent(s): {', '.join(bound_names)}. Unbind before deleting.",
        )

    await session.delete(charter)
    await session.commit()
    return None
