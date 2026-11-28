"""The Hub archives the conversations it created once they are finished (FR-11, FR-12).

`screens-stop-repeating-work-on-every-read`: 3,148 of the operator's 3,224 conversations were open,
2,715 of them one per flow or loop firing, and the conversation list's size was its cost. Run from
the stall sweep (`stalls.sweep`, every `SWEEP_SECONDS`), so the first pass after the upgrade
archives the backlog once, and every later pass only what became finished since.

**The rule** (the design's Contract). A conversation is archived when it is open, the operator did
not start it (`origin != 'operator'`), nothing would make `conversations.archivable` refuse it (no
running run, no undelivered input), and either

* its task is `approved` or `rejected` -- the conversation's own `task_id`, else the task of its
  newest run, because approving a task releases the conversations bound to it; or
* it has no task, and the latest of its creation, its newest run's start and its newest inbound
  entry's arrival is more than `IDLE_DAYS` ago.

Recorded as `archived_by = 'hub'` with one `conversations_auto_archived` event per project per
pass, so it is told apart from the operator's own archiving, and reversed by
`scripts/unarchive_hub_archived.py`. A delivery that comes back to one reopens it
(`conversations.reopen_for_delivery`, FR-15).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .conversations import ARCHIVED_BY_HUB, archive
from .db.models import Conversation, InboundQueueEntry, Run, Task

logger = logging.getLogger(__name__)

IDLE_DAYS = 7
AUTO_ARCHIVED = "conversations_auto_archived"
#: The task statuses that finish a conversation bound to the task.
CLOSED_TASK_STATUSES = ("approved", "rejected")
TASK_CLOSED = "task_closed"
IDLE = "idle"


def _aware(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


async def finished_conversations(
    db: AsyncSession, *, now: Optional[datetime] = None, project_id: Optional[str] = None
) -> Dict[str, Tuple[str, str]]:
    """Each conversation the rule archives now: `{id: (project_id, reason)}`. Reads only.

    Four queries whatever the count: the candidates (with `archivable`'s two obstructions as `NOT
    EXISTS`), their runs, their newest inbound entries, and the tasks those name.
    """
    now = now or datetime.now(timezone.utc)
    predicates = [
        Conversation.lifecycle == "open",
        Conversation.origin != "operator",
        ~exists().where(Run.conversation_id == Conversation.id, Run.status == "running"),
        ~exists().where(
            InboundQueueEntry.conversation_id == Conversation.id,
            InboundQueueEntry.state == "queued",
        ),
    ]
    if project_id is not None:
        predicates.append(Conversation.project_id == project_id)
    candidates = (
        await db.execute(
            select(
                Conversation.id,
                Conversation.project_id,
                Conversation.task_id,
                Conversation.created_at,
            ).where(*predicates)
        )
    ).all()
    if not candidates:
        return {}
    open_candidates = select(Conversation.id).where(*predicates).scalar_subquery()

    # The newest run's start and task, per conversation.
    newest_run: Dict[str, Tuple[datetime, Optional[str]]] = {}
    for cid, started_at, task_id in (
        await db.execute(
            select(Run.conversation_id, Run.started_at, Run.task_id).where(
                Run.conversation_id.in_(open_candidates)
            )
        )
    ).all():
        started_at = _aware(started_at)
        held = newest_run.get(cid)
        if started_at is not None and (held is None or started_at > held[0]):
            newest_run[cid] = (started_at, task_id)

    last_input: Dict[str, datetime] = {
        cid: _aware(moment)
        for cid, moment in (
            await db.execute(
                select(InboundQueueEntry.conversation_id, func.max(InboundQueueEntry.arrived_at))
                .where(InboundQueueEntry.conversation_id.in_(open_candidates))
                .group_by(InboundQueueEntry.conversation_id)
            )
        ).all()
    }

    task_of: Dict[str, Optional[str]] = {
        row.id: row.task_id or (newest_run.get(row.id) or (None, None))[1] for row in candidates
    }
    wanted = {task_id for task_id in task_of.values() if task_id}
    status_of: Dict[str, str] = {}
    if wanted:
        status_of = dict(
            (await db.execute(select(Task.id, Task.status).where(Task.id.in_(wanted)))).all()
        )

    cutoff = now - timedelta(days=IDLE_DAYS)
    finished: Dict[str, Tuple[str, str]] = {}
    for row in candidates:
        task_id = task_of[row.id]
        if task_id:
            # A task the project no longer has is treated as no task: idle decides.
            status = status_of.get(task_id)
            if status in CLOSED_TASK_STATUSES:
                finished[row.id] = (row.project_id, TASK_CLOSED)
                continue
            if status is not None:
                continue
        moments = [
            _aware(row.created_at),
            (newest_run.get(row.id) or (None, None))[0],
            last_input.get(row.id),
        ]
        latest = max(moment for moment in moments if moment is not None)
        if latest < cutoff:
            finished[row.id] = (row.project_id, IDLE)
    return finished


async def archive_finished_conversations(
    db: AsyncSession, *, now: Optional[datetime] = None, project_id: Optional[str] = None
) -> int:
    """Archive every finished conversation, as the Hub, and say so: returns how many it archived.

    One commit for the pass, one `conversations_auto_archived` event and one `conversation_updated`
    broadcast per project touched. Idempotent: a second pass finds nothing the first left open.
    """
    from .sse import defer_broadcast
    from .utils import persist_event

    finished = await finished_conversations(db, now=now, project_id=project_id)
    if not finished:
        return 0
    rows: List[Conversation] = []
    ids = list(finished)
    for start in range(0, len(ids), 500):
        rows.extend(
            (
                await db.execute(
                    select(Conversation).where(Conversation.id.in_(ids[start : start + 500]))
                )
            )
            .scalars()
            .all()
        )
    by_project: Dict[str, Dict[str, str]] = {}
    for conversation in rows:
        if conversation.lifecycle != "open":
            continue
        archive(conversation, by=ARCHIVED_BY_HUB)
        project, reason = finished[conversation.id]
        by_project.setdefault(project, {})[conversation.id] = reason
    for project, reasons in by_project.items():
        await persist_event(
            db,
            project,
            AUTO_ARCHIVED,
            {"conversation_ids": list(reasons), "reasons": reasons},
            commit=False,
        )
        # One frame per project refreshes its lists; the UI reads no id from it.
        defer_broadcast(
            db,
            project,
            "conversation_updated",
            {
                "project_id": project,
                "agent": None,
                "conversation_id": None,
                "conversation_ids": list(reasons),
                "lifecycle": "archived",
            },
        )
    await db.commit()
    archived = sum(len(reasons) for reasons in by_project.values())
    if archived:
        logger.info("archived %d finished conversations", archived)
    return archived
