"""Reading whose fault each send-back was (`every-send-back-says-whose-fault-it-was`).

`send_back_faults` is append-only (D1): a send-back's current side is its latest row by `sequence`,
and the rows before it are its history. Every reader computes from the table at read time (D6), so a
contest or an overrule shows on the next read with nothing to invalidate. The first row of each
send-back is written by `task_transition_service.apply_transition`, in the send-back's own
transaction.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import SendBackFault
from .task_transitions import FAULT_PENDING

#: How each side reads in a sentence; the UI keeps its own words, these are for agents and reports.
SIDE_WORDS = {
    "work": "work fault",
    "spec": "spec fault",
    "harness": "harness fault",
    "merge": "merge fault",
    "paperwork": "paperwork fault",
    FAULT_PENDING: "side pending",
}
DECIDER_WORDS = {
    "rule": "the Hub's rule",
    "reviewer": "the reviewer",
    "classifier": "the classifier",
    "operator": "the operator",
    "backfill": "the backfill",
    "builder": "the builder",
}


async def rows_by_transition(
    session: AsyncSession, transition_ids: Iterable[str]
) -> Dict[str, List[SendBackFault]]:
    """Every fault row of each send-back in *transition_ids*, oldest first."""
    ids = list(dict.fromkeys(transition_ids))
    if not ids:
        return {}
    found = (
        (
            await session.execute(
                select(SendBackFault)
                .where(SendBackFault.transition_id.in_(ids))
                .order_by(SendBackFault.sequence)
            )
        )
        .scalars()
        .all()
    )
    grouped: Dict[str, List[SendBackFault]] = {}
    for row in found:
        grouped.setdefault(row.transition_id, []).append(row)
    return grouped


def words(side: str, decided_by: str, contested: bool) -> str:
    """The side in a sentence fragment: `harness fault (decided by the classifier), contested`."""
    text = f"{SIDE_WORDS.get(side, side)} (decided by {DECIDER_WORDS.get(decided_by, decided_by)})"
    return f"{text}, contested" if contested else text


def view(rows: List[SendBackFault]) -> Dict[str, Any]:
    """The `fault` of one send-back for task history (Contract): its current side, who decided it,
    the line it rests on, whether it is contested, and each row as its history."""
    latest = rows[-1]
    return {
        "side": latest.side,
        "decided_by": latest.decided_by,
        "basis": latest.basis,
        "contested": bool(latest.contested),
        "words": words(latest.side, latest.decided_by, bool(latest.contested)),
        "history": [
            {
                "side": row.side,
                "decided_by": row.decided_by,
                "contested": bool(row.contested),
                "basis": row.basis,
                "actor": row.actor_agent,
                "at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
    }
