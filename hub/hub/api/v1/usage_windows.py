"""GET /api/v1/usage-windows — the newest Claude subscription usage windows, Hub-wide."""

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ...auth import get_operator
from ...db.engine import get_session
from ...db.models import OperatorCredential
from ...usage_windows import newest_reading

router = APIRouter(prefix="/usage-windows", tags=["usage-windows"])


@router.get("")
async def get_usage_windows(
    operator: OperatorCredential = Depends(get_operator),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Optional[Dict[str, Any]]]:
    """`{reading: null | {observed_at, source_project_id, five_hour, seven_day}}`.

    The account is shared by every project, so the reading is the newest across all of them
    (spend-units D5); `reading` is null until the Hub has seen a Claude subscription run.
    """
    del operator
    return {"reading": await newest_reading(session)}
