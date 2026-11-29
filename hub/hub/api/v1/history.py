"""A project's history retention settings (`history-stays-bounded`, FR-1, FR-2, FR-12, FR-14).

`GET /history/settings` reads each kind's policy and the figures the last maintenance pass stored,
never counting live rows (FR-12: counting takes seconds on the operator's data). `GET
/history/preview` counts exactly what a pass at a given window would remove. `PUT
/history/settings/{kind}` changes a kind's window or action; a window that shrinks is saved only
with `confirm_removal: true`, and is otherwise answered 409 `removal_unconfirmed` with the preview
(D10), so no client can shorten a window without having been shown what will leave.
"""

from __future__ import annotations

from typing import Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ... import history_retention
from ...auth import get_project
from ...db.engine import get_session
from ...db.models import HistoryPolicy, Project
from ...schemas.common import RequestModel

router = APIRouter(prefix="/history", tags=["history"])


class HistoryPolicyUpdate(RequestModel):
    #: Days the kind keeps live; null returns it to the kind's default. Range-checked here, not by
    #: the model, so a refusal carries the contract's `window_out_of_range` code.
    window_days: Optional[int] = None
    action: Optional[Literal["delete", "archive"]] = None
    confirm_removal: bool = False


class ArchiveFolderUpdate(RequestModel):
    folder: Optional[str] = None


def _refused(exc: history_retention.PolicyRefusedError) -> HTTPException:
    detail = {"code": exc.code, "message": exc.message}
    if exc.code == "window_out_of_range":
        detail.update(min=history_retention.MIN_WINDOW_DAYS, max=history_retention.MAX_WINDOW_DAYS)
    return HTTPException(status_code=422, detail=detail)


async def _project(session: AsyncSession, project_id: str) -> Project:
    project = await session.get(Project, project_id)
    if project is None:  # get_project has already authorised it; this is a deleted race
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.get("/settings")
async def get_history_settings(
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    return await history_retention.settings_body(session, await _project(session, project_id))


@router.get("/preview")
async def preview_history_window(
    kind: str = Query(...),
    window_days: int = Query(...),
    action: Optional[Literal["delete", "archive"]] = Query(None),
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """What a pass at *window_days* would remove of *kind* now, and what happens to it: the
    kind's current action, or *action* where the change being previewed also sets one."""
    project_id, _ = project
    try:
        history_retention.check_kind(kind)
        history_retention.check_window(window_days)
    except history_retention.PolicyRefusedError as exc:
        raise _refused(exc) from None
    stored = await session.get(HistoryPolicy, (project_id, kind))
    body = await history_retention.preview(session, project_id, kind, window_days)
    body["action"] = action or history_retention.action(stored, kind)
    return body


@router.put("/settings/{kind}")
async def update_history_policy(
    kind: str,
    body: HistoryPolicyUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    project_id, _ = project
    fields = body.model_fields_set
    try:
        history_retention.check_kind(kind)
        if "window_days" in fields and body.window_days is not None:
            history_retention.check_window(body.window_days)
    except history_retention.PolicyRefusedError as exc:
        raise _refused(exc) from None
    row = await history_retention.policy_row(session, project_id, kind)
    before = history_retention.window_days(row, kind)
    if "window_days" in fields:
        row.window_days = body.window_days
    if "action" in fields:
        row.action = body.action
    after = history_retention.window_days(row, kind)
    if after < before and not body.confirm_removal:
        preview = await history_retention.preview(session, project_id, kind, after)
        preview["action"] = history_retention.action(row, kind)
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "code": "removal_unconfirmed",
                "message": (
                    f"Shortening {kind} from {before} to {after} days removes "
                    f"{preview['rows']} row(s) at the next pass; send confirm_removal: true "
                    "to save it"
                ),
                "preview": preview,
            },
        )
    await session.commit()
    return history_retention.kind_body(kind, row)


@router.put("/archive")
async def choose_archive_folder(
    body: ArchiveFolderUpdate,
    project: Tuple[str, str] = Depends(get_project),
    session: AsyncSession = Depends(get_session),
):
    """Choose the folder this project's next archived rows go to (D8, FR-9); null returns to the
    default. A folder the Hub cannot create or write in is refused and nothing changes."""
    project_id, _ = project
    row = await _project(session, project_id)
    try:
        warning = await history_retention.choose_archive_folder(session, row, body.folder)
    except history_retention.FolderRefusedError as exc:
        raise HTTPException(
            status_code=422, detail={"code": exc.code, "message": exc.message}
        ) from None
    return {"archive": await history_retention.archive_body(session, row), "warning": warning}
