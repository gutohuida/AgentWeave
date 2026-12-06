"""What a task's running siblings are doing to the same files, told to its builder
(`parallel-tasks-see-what-their-siblings-changed`).

A **running** task is one in `in_progress` or `revision_needed`; its siblings are every other
running task of the same project, whatever build or flow it belongs to (operator, 2026-12-06).
Handed-in work (`completed`, `under_review`) is never a running sibling.

Everything here is information: nothing waits on it (FR-2). The record of what was detected and
done is `task_collisions`, one append-only row per event (design D1); a briefing shows the current
state and writes a row only where the result changed since the newest row for the same pair and
kind (D8), so a briefing composed twice does not double the record.

This module holds the `## Sibling work` section both briefing paths add
(`scheduler._compose_loop_briefing` in a flow, `assigned_task_start._briefing` for a task started
by hand). The first slice task fills it with the spec's predicted overlaps; the section's order
leaves room for what later tasks add above them (D8: landing notes, conflicts, overlaps, then
predicted overlaps).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db.models import Task, TaskCollision
from .utils import short_id

logger = logging.getLogger(__name__)

#: Statuses whose work is still being written, and so can still collide (FR-2).
RUNNING_STATUSES: Tuple[str, ...] = ("in_progress", "revision_needed")

#: Every kind a `task_collisions` row may carry (Contract).
KINDS: Tuple[str, ...] = (
    "overlap",
    "conflict",
    "predicted_overlap",
    "hand_in_refused",
    "brought_in",
    "deferred",
    "note_delivered",
)

SECTION_HEADING = "## Sibling work"

#: The section's cap, in lines, heading included (D8).
MAX_SECTION_LINES = 40


def _normalise(path: str) -> str:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _covers(outer: str, inner: str) -> bool:
    """Whether declared path *outer* names *inner*: the same path, or a directory holding it. A
    declared path is a directory when it ends in `/`, or when another task names a path below it
    (`hub/hub/migrations/versions` against `hub/hub/migrations/versions/0208_x.py`)."""
    a, b = outer.rstrip("/"), inner.rstrip("/")
    return a == b or b.startswith(a + "/")


def overlapping_paths(mine: Iterable[str], theirs: Iterable[str]) -> List[str]:
    """The paths two declared lists share, each named as the more specific of the pair that
    matched, sorted. `[]` when either side declares nothing: unknown is not an overlap."""
    a = [_normalise(p) for p in mine if isinstance(p, str) and p.strip()]
    b = [_normalise(p) for p in theirs if isinstance(p, str) and p.strip()]
    found: set = set()
    for p in a:
        for q in b:
            if _covers(p, q):
                found.add(q)
            elif _covers(q, p):
                found.add(p)
    return sorted(found)


def new_row(
    *,
    project_id: str,
    kind: str,
    task_id: str,
    other_task_id: Optional[str] = None,
    paths: Sequence[str] = (),
    target: Optional[str] = None,
    commit_sha: Optional[str] = None,
    run_id: Optional[str] = None,
    detail: str = "",
) -> TaskCollision:
    """One `task_collisions` row, not yet added to a session."""
    if kind not in KINDS:
        raise ValueError(f"unknown task_collisions kind {kind!r}")
    return TaskCollision(
        id=f"tcol-{short_id()}",
        project_id=project_id,
        kind=kind,
        task_id=task_id,
        other_task_id=other_task_id,
        paths=list(paths),
        target=target,
        commit_sha=commit_sha,
        run_id=run_id,
        detail=detail,
        created_at=datetime.now(timezone.utc),
    )


async def _latest_paths(
    session: AsyncSession, task_id: str, kind: str
) -> Dict[Optional[str], List[str]]:
    """The paths of the newest row of *kind* for *task_id*, per other task."""
    rows = (
        await session.execute(
            select(TaskCollision.other_task_id, TaskCollision.paths)
            .where(TaskCollision.task_id == task_id, TaskCollision.kind == kind)
            .order_by(TaskCollision.sequence)
        )
    ).all()
    return {other: list(paths or []) for other, paths in rows}


async def running_siblings(session: AsyncSession, task: Task) -> List[Task]:
    """Every other running task of *task*'s project, oldest first."""
    return list(
        (
            await session.execute(
                select(Task)
                .where(
                    Task.project_id == task.project_id,
                    Task.id != task.id,
                    Task.status.in_(RUNNING_STATUSES),
                )
                .order_by(Task.created_at, Task.id)
            )
        )
        .scalars()
        .all()
    )


async def predicted_overlaps(session: AsyncSession, task: Task) -> List[Tuple[Task, List[str]]]:
    """The running siblings whose declared files overlap *task*'s, with the shared paths (FR-2).
    Nothing when *task* declares no files."""
    mine = list(task.declared_files or [])
    if not mine:
        return []
    out: List[Tuple[Task, List[str]]] = []
    for sibling in await running_siblings(session, task):
        shared = overlapping_paths(mine, sibling.declared_files or [])
        if shared:
            out.append((sibling, shared))
    return out


def _predicted_line(sibling: Task, paths: Sequence[str]) -> str:
    return f"Predicted by the spec: {sibling.display_id} also expects to edit {', '.join(paths)}."


async def briefing_lines(
    session: AsyncSession, task: Task, *, run_id: Optional[str] = None
) -> List[str]:
    """The `## Sibling work` section of *task*'s builder briefing, or `[]` when there is nothing
    to say. Writes a `predicted_overlap` row for each sibling whose overlap changed since the last
    row for the pair; the caller's transaction commits it with the briefing.

    Never raises: a briefing that cannot say what the siblings are doing still says what to do.
    """
    try:
        predicted = await predicted_overlaps(session, task)
        if not predicted:
            return []
        recorded = await _latest_paths(session, task.id, "predicted_overlap")
        body: List[str] = []
        for sibling, paths in predicted:
            body.append(_predicted_line(sibling, paths))
            if recorded.get(sibling.id) != list(paths):
                session.add(
                    new_row(
                        project_id=task.project_id,
                        kind="predicted_overlap",
                        task_id=task.id,
                        other_task_id=sibling.id,
                        paths=paths,
                        run_id=run_id,
                        detail=(
                            f"{task.display_id} and {sibling.display_id} both declare these "
                            "files; information only, nothing waits on it."
                        ),
                    )
                )
    except Exception:  # noqa: BLE001 -- see docstring
        logger.warning("could not compose the sibling-work section for %s", task.id, exc_info=True)
        return []
    lines = [
        SECTION_HEADING,
        "",
        "Other running tasks of this project and what they share with yours. Information only: "
        "nothing waits on it, and two tasks editing one file in different places is not a "
        "conflict.",
        "",
    ]
    room = MAX_SECTION_LINES - len(lines) - 1
    if len(body) > room:
        hidden = len(body) - (room - 1)
        body = [*body[: room - 1], f"... and {hidden} more."]
    return [*lines, *body, ""]
