"""The newest Claude subscription usage-window reading, Hub-wide (spend-units D5).

A Claude turn on a subscription carries `rate_limit_event.unifiedWindows` in its stored
allowance (`turn_usage.allowance`): the five-hour and seven-day windows' `utilization` and reset
time. The account is shared by every project, so the reading is the newest such row across all of
them, and the context gauge and the Overview both show it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import Run, TurnUsage
from .pricing import CLAUDE_RUNNERS

#: A reading is found in the newest rows carrying the marker; how many are tried before giving up
#: when the newest ones are malformed.
_SCAN_LIMIT = 50


def _resets_at(value: Any) -> Optional[str]:
    """An ISO-8601 time from the epoch seconds Claude reports (or an ISO string passed through)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    return None


def _window(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    utilization = raw.get("utilization")
    if isinstance(utilization, bool) or not isinstance(utilization, (int, float)):
        return None
    resets = _resets_at(raw.get("resetsAt", raw.get("resets_at")))
    if resets is None:
        return None
    return {"utilization": float(utilization), "resets_at": resets}


def reading_from_allowance(allowance: Any) -> Optional[Dict[str, Any]]:
    """`{five_hour, seven_day}` from one stored allowance, or None when it lacks either window."""
    if not isinstance(allowance, dict):
        return None
    windows = allowance.get("unifiedWindows")
    if not isinstance(windows, dict):
        return None
    five = _window(windows.get("five_hour"))
    seven = _window(windows.get("seven_day"))
    if five is None or seven is None:
        return None
    return {"five_hour": five, "seven_day": seven}


def _first_reading(rows: Iterable[Any]) -> Optional[Dict[str, Any]]:
    for allowance, observed_at, project_id in rows:
        windows = reading_from_allowance(allowance)
        if windows is not None:
            return {
                "observed_at": observed_at.isoformat(),
                "source_project_id": project_id,
                **windows,
            }
    return None


async def newest_reading(session: AsyncSession) -> Optional[Dict[str, Any]]:
    """The newest Claude reading carrying both windows on any project, or None."""
    result = await session.execute(
        select(TurnUsage.allowance, TurnUsage.observed_at, TurnUsage.project_id)
        .where(
            TurnUsage.runner.in_(CLAUDE_RUNNERS),
            TurnUsage.allowance.is_not(None),
            cast(TurnUsage.allowance, String).like("%unifiedWindows%"),
        )
        .order_by(TurnUsage.observed_at.desc())
        .limit(_SCAN_LIMIT)
    )
    return _first_reading(result.all())


async def claude_billing_by_conversation(
    session: AsyncSession, conversation_ids: List[str]
) -> Dict[str, Optional[str]]:
    """How each conversation's latest Claude turn was billed, for the conversations that have one.

    A conversation with no Claude turn is absent; one whose latest Claude turn recorded no billing
    maps to None. The context gauge shows usage-window bars only for `subscription` or `overage`.
    """
    if not conversation_ids:
        return {}
    rows = await session.execute(
        select(Run.conversation_id, TurnUsage.billing)
        .join(TurnUsage, TurnUsage.run_id == Run.id)
        .where(Run.conversation_id.in_(conversation_ids), TurnUsage.runner.in_(CLAUDE_RUNNERS))
        .order_by(TurnUsage.observed_at.desc())
    )
    billing: Dict[str, Optional[str]] = {}
    for conversation_id, value in rows.all():
        billing.setdefault(conversation_id, value)
    return billing
