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

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import worktrees
from .db.engine import async_session_factory
from .db.models import Build, Project, Run, Task, TaskCollision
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


# ---------------------------------------------------------------------------
# Comparing branches (FR-3, FR-4; design D2, D3, D4, D8)
# ---------------------------------------------------------------------------


def _changed_since_base(repo_root: Path, ours: str, theirs: str) -> Set[str]:
    """The paths *ours* changed since its merge base with *theirs* (D4). Reads objects only."""
    base = worktrees._run_git(repo_root, "merge-base", ours, theirs, check=False)
    if base.returncode != 0 or not base.stdout.strip():
        return set()
    diff = worktrees._run_git(
        repo_root, "diff", "--name-only", base.stdout.strip().splitlines()[0], ours, check=False
    )
    if diff.returncode != 0:
        return set()
    return {line.strip() for line in diff.stdout.splitlines() if line.strip()}


def _own_changes(repo_root: Path, sha: str, ours: str) -> Set[str]:
    """The paths a task's own commits changed: the non-merge commits on *sha*'s first-parent line
    since its merge base with *ours*. Work the task brought in by a merge (the Hub's bring-in of
    landed work, a prerequisite's) is not its own, so a conflict on it is not blamed on this task.
    Reads objects only."""
    base = worktrees._run_git(repo_root, "merge-base", sha, ours, check=False)
    since = (
        [f"^{base.stdout.strip().splitlines()[0]}"]
        if base.returncode == 0 and base.stdout.strip()
        else []
    )
    log = worktrees._run_git(
        repo_root,
        "log",
        "--first-parent",
        "--no-merges",
        "--name-only",
        "--format=",
        sha,
        *since,
        check=False,
    )
    if log.returncode != 0:
        return set()
    return {line.strip() for line in log.stdout.splitlines() if line.strip()}


def compare_branches(repo_root: Path, ours: str, theirs: str) -> Tuple[List[str], List[str]]:
    """`(overlap, conflict)` of two branches: the paths both changed since they diverged, and the
    paths `git merge-tree` cannot merge (D4). Touches no checkout, index or ref. Blocking: run it
    in a thread."""
    overlap = _changed_since_base(repo_root, ours, theirs) & _changed_since_base(
        repo_root, theirs, ours
    )
    conflict = worktrees._merge_tree_conflicts(repo_root, ours, theirs)
    return sorted(overlap), sorted(set(conflict))


def _task_branch(task: Task) -> Optional[str]:
    try:
        return worktrees.task_branch_name(task.id)
    except Exception:  # noqa: BLE001 -- an id with no branch has nothing to compare
        return None


async def _repo_root(session: AsyncSession, project_id: str) -> Optional[Path]:
    from . import project_workspace

    try:
        root = (await project_workspace.resolve_project_workspace(session, project_id)).root
    except Exception:  # noqa: BLE001 -- no workspace, no comparison
        return None
    return root if await asyncio.to_thread(worktrees.is_git_repo, root) else None


async def landing_branch(session: AsyncSession, task: Task, repo_root: Path) -> Optional[str]:
    """The branch *task*'s work lands on (D5): the build's branch when its build lands through a
    pull request, else the project's accepted main branch. `None` when neither resolves."""
    candidates: List[str] = []
    if task.build_id:
        build = await session.get(Build, task.build_id)
        if build is not None and build.landing == "pull_request":
            from . import pull_requests

            candidates.append(pull_requests.build_branch_name(build.id))
    project = await session.get(Project, task.project_id)
    if project is not None and project.main_branch:
        candidates.append(project.main_branch)
    for name in candidates:
        if await asyncio.to_thread(worktrees._resolves, repo_root, name):
            return name
    return None


#: A task's branch compared with one other: `(sibling or None for the landing branch, branch,
#: overlap, conflict)`.
Comparison = Tuple[Optional[Task], str, List[str], List[str]]


def _compare_all(
    repo_root: Path, ours: str, others: Sequence[Tuple[Optional[Task], str]]
) -> List[Comparison]:
    out: List[Comparison] = []
    for sibling, branch in others:
        if not worktrees._resolves(repo_root, branch):
            continue
        overlap, conflict = compare_branches(repo_root, ours, branch)
        out.append((sibling, branch, overlap, conflict))
    return out


async def _compare_with_running(
    session: AsyncSession, task: Task, repo_root: Path, *, with_landing: bool
) -> List[Comparison]:
    """*task*'s branch against each running sibling's (and its landing branch's), as the tips
    stand now. Empty when *task* has no branch yet."""
    ours = _task_branch(task)
    if ours is None or not await asyncio.to_thread(worktrees._resolves, repo_root, ours):
        return []
    others: List[Tuple[Optional[Task], str]] = []
    for sibling in await running_siblings(session, task):
        branch = _task_branch(sibling)
        if branch is not None:
            others.append((sibling, branch))
    if with_landing:
        landing = await landing_branch(session, task, repo_root)
        if landing is not None:
            others.append((None, landing))
    return await asyncio.to_thread(_compare_all, repo_root, ours, others)


Recorded = Dict[Tuple[str, Optional[str]], List[str]]


async def _recorded(session: AsyncSession, task: Task) -> Recorded:
    out: Recorded = {}
    for kind in ("overlap", "conflict"):
        for other, paths in (await _latest_paths(session, task.id, kind)).items():
            out[(kind, other)] = paths
    return out


def _record_result(
    session: AsyncSession,
    task: Task,
    recorded: Recorded,
    *,
    kind: str,
    other: Optional[Task],
    target: str,
    paths: Sequence[str],
    run_id: Optional[str],
) -> None:
    """Add a row when the result for this pair and kind differs from the newest row (D8). A pair
    never recorded and now clean writes nothing."""
    key = (kind, other.id if other is not None else None)
    if list(paths) == recorded.get(key, []):
        return
    who = other.display_id if other is not None else f"its landing branch {target}"
    said = f"{kind} in {', '.join(paths)}." if paths else f"no {kind} any more."
    session.add(
        new_row(
            project_id=task.project_id,
            kind=kind,
            task_id=task.id,
            other_task_id=other.id if other is not None else None,
            paths=paths,
            target=target,
            run_id=run_id,
            detail=f"{task.display_id} against {who}: {said}",
        )
    )
    recorded[key] = list(paths)


async def _write_comparisons(
    session: AsyncSession, task: Task, found: Sequence[Comparison], run_id: Optional[str]
) -> None:
    recorded = await _recorded(session, task)
    for other, target, overlap, conflict in found:
        for kind, paths in (("overlap", overlap), ("conflict", conflict)):
            _record_result(
                session,
                task,
                recorded,
                kind=kind,
                other=other,
                target=target,
                paths=paths,
                run_id=run_id,
            )


async def compare_at_turn_end(run_id: str) -> None:
    """Compare the branch a builder turn just committed with every other running task's and with
    its landing branch, and record what changed (FR-3, D2). Never raises."""
    try:
        async with async_session_factory() as session:
            run = await session.get(Run, run_id)
            task = await session.get(Task, run.task_id) if run is not None and run.task_id else None
            # A review or any other run on a task no longer being written compares nothing.
            if task is None or task.status not in RUNNING_STATUSES:
                return
            # Landed work a run or uncommitted changes held off is brought in now (D6), before
            # the comparison, so what is compared is the branch as the next turn will find it.
            await retry_deferred(session, task)
            await session.commit()
            repo_root = await _repo_root(session, task.project_id)
            if repo_root is None:
                return
            found = await _compare_with_running(session, task, repo_root, with_landing=True)
            await _write_comparisons(session, task, found, run_id)
            await session.commit()
    except Exception:  # noqa: BLE001 -- information only; a finished run is never undone by it
        logger.warning("turn-end sibling comparison for run %s failed", run_id, exc_info=True)


_pending: Set["asyncio.Task[None]"] = set()


def schedule_turn_end_comparison(run_id: str) -> None:
    """Run `compare_at_turn_end` off the request path (D3): the run is already final, and a slow
    merge-tree never delays finalizing it."""
    try:
        job = asyncio.get_running_loop().create_task(compare_at_turn_end(run_id))
    except RuntimeError:  # no running loop: nothing to schedule on
        return
    _pending.add(job)
    job.add_done_callback(_pending.discard)


async def wait_for_pending() -> None:
    """Wait for every scheduled turn-end comparison (tests, shutdown)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


def _collision_lines(found: Sequence[Comparison]) -> Tuple[List[str], List[str]]:
    """`(conflict lines, overlap lines)` for running siblings. An overlap line names only the
    paths that merge cleanly; the conflicted ones are on the conflict line."""
    conflicts: List[str] = []
    overlaps: List[str] = []
    for sibling, _target, overlap, conflict in found:
        if sibling is None:
            continue
        if conflict:
            conflicts.append(
                f"Conflicts with {sibling.display_id} ({sibling.status}): {', '.join(conflict)}. "
                "Merge its work or coordinate before handing in."
            )
        clean = [p for p in overlap if p not in conflict]
        if clean:
            overlaps.append(f"Overlaps {sibling.display_id} (merges cleanly): {', '.join(clean)}.")
    return conflicts, overlaps


async def briefing_lines(
    session: AsyncSession, task: Task, *, run_id: Optional[str] = None
) -> List[str]:
    """The `## Sibling work` section of *task*'s builder briefing, or `[]` when there is nothing
    to say. Recomputes the branch comparison against the current tips, so a sibling that has since
    landed or been handed in is never named (D8), and writes a row for each result that changed
    since the newest row for the pair; the caller's transaction commits them with the briefing.

    Never raises: a briefing that cannot say what the siblings are doing still says what to do.
    """
    try:
        conflicts: List[str] = []
        overlaps: List[str] = []
        notes = await landing_notes(session, task, run_id=run_id)
        repo_root = await _repo_root(session, task.project_id)
        if repo_root is not None:
            found = await _compare_with_running(session, task, repo_root, with_landing=False)
            await _write_comparisons(session, task, found, run_id)
            conflicts, overlaps = _collision_lines(found)
        body: List[str] = [line for note in notes for line in note.splitlines()]
        body += [*conflicts, *overlaps]
        predicted = await predicted_overlaps(session, task)
        recorded = await _latest_paths(session, task.id, "predicted_overlap") if predicted else {}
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
        if not body:
            return []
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


# ---------------------------------------------------------------------------
# The hand-in (FR-5, FR-6; design D3, D5)
# ---------------------------------------------------------------------------

#: How many settled landings are searched for the task a landing-branch conflict comes from.
_ATTRIBUTION_LANDINGS = 200


@dataclass
class HandIn:
    """What a builder's hand-in found against the branch its work lands on.

    `conflicts`: `[{"paths", "with_task", "target", "merge_command"}]` (Contract), refusing the
    hand-in. `overlaps`: `[{"task", "paths", "target"}]`, paths both changed that merge cleanly,
    which the accepted completion names as information."""

    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    overlaps: List[Dict[str, Any]] = field(default_factory=list)
    target: Optional[str] = None


def _rev(repo_root: Path, name: str) -> Optional[str]:
    done = worktrees._run_git(
        repo_root, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}", check=False
    )
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def _is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    return (
        worktrees._run_git(
            repo_root, "merge-base", "--is-ancestor", ancestor, descendant, check=False
        ).returncode
        == 0
    )


def _group(
    paths: Iterable[str], owners: Sequence[Tuple[str, Set[str]]]
) -> List[Tuple[Optional[str], List[str]]]:
    """*paths* grouped by the first owner (task id, paths it changed) that changed each; a path no
    owner changed goes under `None`. Owners' order is kept, the unowned last."""
    grouped: Dict[Optional[str], List[str]] = {}
    for path in sorted(set(paths)):
        owner = next((task_id for task_id, changed in owners if path in changed), None)
        grouped.setdefault(owner, []).append(path)
    keys: List[Optional[str]] = list(
        dict.fromkeys(task_id for task_id, _ in owners if task_id in grouped)
    )
    if None in grouped:
        keys.append(None)
    return [(key, grouped[key]) for key in keys]


def _hand_in_comparison(
    repo_root: Path,
    ours: str,
    landing: str,
    queued: Sequence[Tuple[str, Sequence[str]]],
    settled: Sequence[Tuple[str, Sequence[str], Sequence[str]]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """`(conflicts, overlaps)` of branch *ours* against *landing* with *queued* approved work
    merged onto it in landing order (D5), each with the task id it comes from where git can tell.
    *settled* is `(task id, commits that put its work on the branch, the task's own tips)`: a path
    is blamed on a task only where the task's own commits changed it (`_own_changes`).
    Writes commit objects only (`landing_queue.build_chain`): no checkout, index or ref moves.
    Blocking: run it in a thread."""
    from . import landing_queue

    tip = _rev(repo_root, landing)
    if tip is None:
        return [], []
    conflicts: List[Dict[str, Any]] = []
    overlaps: List[Dict[str, Any]] = []

    # The landing branch itself, its conflicts named by the landed work that changed those paths:
    # work that reached the branch and that this task's branch does not already hold.
    owners: List[Tuple[str, Set[str]]] = []
    for task_id, reached, tips in settled:
        for sha in reached:
            if _is_ancestor(repo_root, sha, tip) and not _is_ancestor(repo_root, sha, ours):
                own: Set[str] = set()
                for own_tip in tips or [sha]:
                    own |= _own_changes(repo_root, own_tip, ours)
                owners.append((task_id, own))
                break
    overlap, conflict = compare_branches(repo_root, ours, tip)
    for owner, paths in _group(conflict, owners):
        conflicts.append(
            {
                "paths": paths,
                "with_task": owner,
                "target": landing,
                "merge_command": f"git merge --no-ff {tip}",
            }
        )
    for owner, paths in _group([p for p in overlap if p not in conflict], owners):
        overlaps.append({"task": owner, "paths": paths, "target": landing})

    # Approved work queued to land there, merged on in the order the landing queue applies it.
    seen = set(conflict)
    pending = [(task_id, list(shas)) for task_id, shas in queued if shas]
    chain = landing_queue.build_chain(repo_root, tip, pending)
    prefixes = dict(zip(chain.tasks, chain.prefixes, strict=False)) if not chain.error else {}
    for task_id, shas in pending:
        if all(_is_ancestor(repo_root, sha, tip) for sha in shas):
            continue  # already on the landing branch: compared above
        head = shas[-1]
        found = worktrees._merge_tree_conflicts(repo_root, ours, prefixes.get(task_id, head))
        new = sorted(set(found) - seen)
        seen.update(new)
        if new:
            conflicts.append(
                {
                    "paths": new,
                    "with_task": task_id,
                    "target": f"approved {task_id}",
                    "merge_command": f"git merge --no-ff {head}",
                }
            )
        theirs: Set[str] = set()
        for sha in shas:
            theirs |= _own_changes(repo_root, sha, ours)
        shared = sorted((theirs & _changed_since_base(repo_root, ours, head)) - set(found))
        if shared:
            overlaps.append({"task": task_id, "paths": shared, "target": f"approved {task_id}"})
    return conflicts, overlaps


async def check_hand_in(
    session: AsyncSession, task: Task, *, agent: Optional[str] = None
) -> HandIn:
    """Test-merge *task*'s branch, as its builder hands it in, with the branch it lands on and the
    approved work queued to land there (FR-5, FR-6, D5). Commits the builder's uncommitted work to
    the task branch first, as the fast checks do, so what is compared is what is handed in. Task
    ids in the answer are readable ids. Reads through *session*; writes no row."""
    from . import landing_queue
    from .db.models import TaskLanding
    from .project_checks import _snapshot_task_checkout

    repo_root = await _repo_root(session, task.project_id)
    ours = _task_branch(task)
    if repo_root is None or ours is None:
        return HandIn()
    await _snapshot_task_checkout(repo_root, task, agent)
    if not await asyncio.to_thread(worktrees._resolves, repo_root, ours):
        return HandIn()
    landing = await landing_branch(session, task, repo_root)
    if landing is None:
        return HandIn()
    rows = list(
        (
            await session.execute(
                select(TaskLanding)
                .where(TaskLanding.project_id == task.project_id, TaskLanding.task_id != task.id)
                .order_by(TaskLanding.created_at.desc(), TaskLanding.id.desc())
                .limit(_ATTRIBUTION_LANDINGS)
            )
        ).scalars()
    )
    queued = sorted(
        (row for row in rows if row.state in landing_queue.OPEN),
        key=lambda row: (row.order_key, row.id),
    )
    settled = [
        (
            row.task_id,
            [row.landed_sha] if row.landed_sha else landing_queue.target_shas(row),
            landing_queue.target_shas(row),
        )
        for row in rows
        if row.state not in landing_queue.OPEN
    ]
    conflicts, overlaps = await asyncio.to_thread(
        _hand_in_comparison,
        repo_root,
        ours,
        landing,
        [(row.task_id, landing_queue.target_shas(row)) for row in queued],
        settled,
    )
    # Landed work the Hub merged into this branch (FR-7) is held by it, so git no longer shows it
    # as a difference; it still changed files this task changed, and merged cleanly: an overlap.
    told = {c["with_task"] for c in conflicts} | {o["task"] for o in overlaps}
    for row in (
        await session.execute(
            select(TaskCollision)
            .where(
                TaskCollision.task_id == task.id,
                TaskCollision.kind == "brought_in",
                TaskCollision.target == landing,
            )
            .order_by(TaskCollision.sequence)
        )
    ).scalars():
        if row.other_task_id not in told and row.paths:
            told.add(row.other_task_id)
            overlaps.append(
                {"task": row.other_task_id, "paths": list(row.paths), "target": landing}
            )
    named: Dict[str, str] = {}
    for task_id in {c["with_task"] for c in conflicts} | {o["task"] for o in overlaps}:
        other = await session.get(Task, task_id) if task_id else None
        if other is not None:
            named[task_id] = other.display_id
    for item, key in [*((c, "with_task") for c in conflicts), *((o, "task") for o in overlaps)]:
        rid = named.get(item[key] or "")
        item[key] = rid
        if item["target"].startswith("approved "):
            item["target"] = f"approved {rid or 'work'}"
    return HandIn(conflicts=conflicts, overlaps=overlaps, target=landing)


async def record_hand_in_refused(
    task: Task, hand_in: HandIn, *, run_id: Optional[str] = None
) -> None:
    """Write one `hand_in_refused` row per refused conflict, in its own transaction: the refusal
    rolls back the completing request's session, and the record of it must stay. Never raises."""
    try:
        async with async_session_factory() as session:
            for item in hand_in.conflicts:
                rid = item["with_task"]
                other = None
                if rid:
                    other = (
                        await session.execute(
                            select(Task.id).where(
                                Task.project_id == task.project_id,
                                (Task.readable_id == rid) | (Task.id == rid),
                            )
                        )
                    ).scalar_one_or_none()
                who = rid or f"its landing branch {hand_in.target}"
                session.add(
                    new_row(
                        project_id=task.project_id,
                        kind="hand_in_refused",
                        task_id=task.id,
                        other_task_id=other,
                        paths=item["paths"],
                        target=item["target"],
                        run_id=run_id,
                        detail=(
                            f"{task.display_id}'s hand-in was refused: "
                            f"{', '.join(item['paths'])} conflict with {who}."
                        ),
                    )
                )
            await session.commit()
    except Exception:  # noqa: BLE001 -- the refusal stands without its record
        logger.warning("could not record the refused hand-in of %s", task.id, exc_info=True)


# ---------------------------------------------------------------------------
# Landed work brought into running branches, and the landing note (FR-7, FR-8; D6, D7, D8)
# ---------------------------------------------------------------------------

#: A landing note's cap, in lines (D8).
MAX_NOTE_LINES = 20

#: Hunk-header symbols named per file (D7).
MAX_SYMBOLS = 5

#: The kinds of row a landing writes for a running task; `brought_in` and `conflict` carry a note.
_LANDING_KINDS: Tuple[str, ...] = ("brought_in", "conflict", "deferred")

#: The exclusion the Hub's merge into a checkout holds: the one a run start takes (D6).
EXCLUSION = "run_task_binding.task_checkout_lock"


def _changed_between(repo_root: Path, base: str, sha: str) -> Set[str]:
    done = worktrees._run_git(repo_root, "diff", "--name-only", base, sha, check=False)
    if done.returncode != 0:
        return set()
    return {line.strip() for line in done.stdout.splitlines() if line.strip()}


def hunk_symbols(repo_root: Path, base: str, sha: str, path: str) -> List[str]:
    """The text git puts after the second `@@` of each hunk of *path*'s change from *base* to
    *sha* -- the function or class the change sits in, for any language git knows -- de-duplicated
    in order, at most `MAX_SYMBOLS` (D7). `[]` where git reports none."""
    done = worktrees._run_git(repo_root, "diff", "-U0", base, sha, "--", path, check=False)
    found: List[str] = []
    for line in done.stdout.splitlines() if done.returncode == 0 else []:
        if not line.startswith("@@"):
            continue
        _, _, rest = line[2:].partition("@@")
        symbol = rest.strip().rstrip(":{").strip()[:80]
        if symbol and symbol not in found:
            found.append(symbol)
        if len(found) == MAX_SYMBOLS:
            break
    return found


def _note(
    repo_root: Path,
    landed_rid: str,
    base: str,
    sha: str,
    paths: Sequence[str],
    *,
    merged_as: Optional[str] = None,
    conflict: Sequence[str] = (),
) -> str:
    """The landing note one running task is told (FR-8, Contract), at most `MAX_NOTE_LINES`."""
    lines = [f"{landed_rid} landed {sha[:12]}, changing files your task changes too:"]
    room = MAX_NOTE_LINES - 2
    for n, path in enumerate(paths):
        if n == room - 1 and len(paths) > room:
            lines.append(f"  ... and {len(paths) - n} more files.")
            break
        symbols = hunk_symbols(repo_root, base, sha, path)
        lines.append(f"  {path} ({', '.join(symbols)})" if symbols else f"  {path}")
    if merged_as is not None:
        lines.append(
            f"-- merged into your branch as {merged_as[:12]}; record your evidence again: "
            "evidence recorded before this merge names an older commit."
        )
    else:
        lines.append(
            f"-- conflicts with your branch in {', '.join(conflict)}; "
            f"run git merge --no-ff {sha}."
        )
    return "\n".join(lines)


def _checked_out_at(repo_root: Path, branch: str) -> Optional[Path]:
    """The checkout *branch* is checked out in, or `None`."""
    done = worktrees._run_git(repo_root, "worktree", "list", "--porcelain", check=False)
    where: Optional[str] = None
    for line in done.stdout.splitlines():
        if line.startswith("worktree "):
            where = line[len("worktree ") :]
        elif line == f"branch refs/heads/{branch}" and where:
            return Path(where)
    return None


def _merge_landed(
    repo_root: Path, branch: str, sha: str, message: str
) -> Tuple[str, Optional[str], List[str]]:
    """Merge *sha* into task branch *branch* (D6). Answers `(outcome, merge commit, conflicted
    paths)`, outcome one of `merged`, `dirty` (uncommitted changes: nothing touched) or `conflict`
    (the merge failed and was aborted: the checkout as it was). A branch checked out nowhere is
    merged with objects only. The caller holds the task's checkout exclusion. Blocking."""
    identity = (
        "-c",
        f"user.name={worktrees.COMMIT_IDENTITY[0]}",
        "-c",
        f"user.email={worktrees.COMMIT_IDENTITY[1]}",
    )
    checkout = _checked_out_at(repo_root, branch)
    if checkout is not None:
        if worktrees._has_uncommitted_changes(checkout):
            return "dirty", None, []
        merged = worktrees._run_git(
            checkout, *identity, "merge", "--no-ff", "-m", message, sha, check=False
        )
        if merged.returncode != 0:
            worktrees._run_git(checkout, "merge", "--abort", check=False)
            return "conflict", None, worktrees._merge_tree_conflicts(repo_root, branch, sha)
        return "merged", _rev(checkout, "HEAD"), []
    old = _rev(repo_root, branch)
    tree = worktrees._run_git(repo_root, "merge-tree", "--write-tree", branch, sha, check=False)
    if old is None or tree.returncode != 0:
        return "conflict", None, worktrees._merge_tree_conflicts(repo_root, branch, sha)
    commit = worktrees._run_git(
        repo_root,
        *identity,
        "commit-tree",
        tree.stdout.splitlines()[0].strip(),
        "-p",
        old,
        "-p",
        sha,
        "-m",
        message,
    ).stdout.strip()
    worktrees._run_git(repo_root, "update-ref", f"refs/heads/{branch}", commit, old)
    return "merged", commit, []


@dataclass
class _Landing:
    """One landed task's work: the commit it landed as on *branch*, and the tip before it."""

    task: Task
    branch: str
    base: str
    sha: str
    changed: Set[str]


async def _bring_into(
    session: AsyncSession, repo_root: Path, landed: _Landing, task: Task
) -> Optional[str]:
    """Bring *landed* into running *task*'s branch, or record why not (FR-7, D6). Answers the
    kind of row written, `None` where nothing concerned *task*."""
    from .run_task_binding import task_checkout_lock, tasks_held_by_a_running_turn

    if task.status not in RUNNING_STATUSES or task.id == landed.task.id:
        return None
    ours = _task_branch(task)
    if ours is None or not await asyncio.to_thread(worktrees._resolves, repo_root, ours):
        return None
    # Only the branch the task's own work lands on is brought in: another build's branch carries
    # work that is not this task's to have yet.
    if await landing_branch(session, task, repo_root) != landed.branch:
        return None
    if await asyncio.to_thread(_is_ancestor, repo_root, landed.sha, ours):
        return None
    mine = await asyncio.to_thread(_changed_since_base, repo_root, ours, landed.sha)
    shared = sorted(mine & landed.changed)
    if not shared:
        return None
    rid = landed.task.display_id

    def row(kind: str, *, paths: Sequence[str], commit: Optional[str], detail: str) -> str:
        session.add(
            new_row(
                project_id=task.project_id,
                kind=kind,
                task_id=task.id,
                other_task_id=landed.task.id,
                paths=paths,
                target=landed.branch,
                commit_sha=commit,
                detail=detail,
            )
        )
        return kind

    async def conflict_row(paths: Sequence[str]) -> str:
        note = await asyncio.to_thread(
            _note, repo_root, rid, landed.base, landed.sha, shared, conflict=paths
        )
        return row("conflict", paths=paths, commit=landed.sha, detail=note)

    conflict = await asyncio.to_thread(worktrees._merge_tree_conflicts, repo_root, ours, landed.sha)
    if conflict:
        return await conflict_row(sorted(set(conflict)))
    waits = f"{rid} landed {landed.sha[:12]} on {landed.branch}; merging it into {ours} waits"
    async with task_checkout_lock(task.project_id, task.id):
        holder = (await tasks_held_by_a_running_turn(session, task.project_id)).get(task.id)
        if holder is not None:
            return row(
                "deferred",
                paths=shared,
                commit=landed.sha,
                detail=f"{waits} for the turn {holder} is running on it to end.",
            )
        message = (
            f"Bring in landed work of {rid} ({landed.task.id})\n\n"
            f"Merged by the Hub under the task's checkout exclusion ({EXCLUSION}), the one a "
            "run start takes."
        )
        outcome, merge_commit, failed = await asyncio.to_thread(
            _merge_landed, repo_root, ours, landed.sha, message
        )
    if outcome == "dirty":
        return row(
            "deferred",
            paths=shared,
            commit=landed.sha,
            detail=f"{waits}: its checkout has uncommitted changes; retried at its next turn end.",
        )
    if outcome == "conflict":
        return await conflict_row(sorted(set(failed)) or shared)
    note = await asyncio.to_thread(
        _note, repo_root, rid, landed.base, landed.sha, shared, merged_as=merge_commit
    )
    return row("brought_in", paths=shared, commit=merge_commit, detail=note)


async def bring_in_landed(
    project_id: str, branch: str, landed: Sequence[Tuple[str, str, str]]
) -> None:
    """After work lands on *branch*: for each `(task id, tip before, landed commit)`, bring it into
    every running task's branch that changed a file it changed, or record why not (FR-7, D6), with
    the note the task's next briefing delivers (FR-8). Never raises: the landing already happened.
    """
    try:
        async with async_session_factory() as session:
            repo_root = await _repo_root(session, project_id)
            if repo_root is None:
                return
            for task_id, base, sha in landed:
                task = await session.get(Task, task_id)
                if task is None or not base or not sha:
                    continue
                changed = await asyncio.to_thread(_changed_between, repo_root, base, sha)
                if not changed:
                    continue
                landing = _Landing(task, branch, base, sha, changed)
                for other in await running_siblings(session, task):
                    await _bring_into(session, repo_root, landing, other)
                    await session.commit()
    except Exception:  # noqa: BLE001 -- see docstring
        logger.warning("bringing landed work into running branches failed", exc_info=True)


def schedule_bring_in_landed(
    project_id: str, branch: str, landed: Sequence[Tuple[str, str, str]]
) -> None:
    """Run `bring_in_landed` off the landing's path: a landing never waits on a running task."""
    try:
        job = asyncio.get_running_loop().create_task(
            bring_in_landed(project_id, branch, list(landed))
        )
    except RuntimeError:  # no running loop: nothing to schedule on
        return
    _pending.add(job)
    job.add_done_callback(_pending.discard)


async def retry_deferred(session: AsyncSession, task: Task) -> None:
    """At *task*'s turn end, try again each landing whose newest row for it is `deferred` (D6).
    The caller commits."""
    rows = (
        (
            await session.execute(
                select(TaskCollision)
                .where(
                    TaskCollision.task_id == task.id,
                    TaskCollision.kind.in_(_LANDING_KINDS),
                    TaskCollision.commit_sha.is_not(None),
                )
                .order_by(TaskCollision.sequence)
            )
        )
        .scalars()
        .all()
    )
    newest: Dict[Optional[str], TaskCollision] = {}
    for row in rows:
        newest[row.other_task_id] = row
    deferred = [r for r in newest.values() if r.kind == "deferred" and r.other_task_id and r.target]
    if not deferred:
        return
    repo_root = await _repo_root(session, task.project_id)
    if repo_root is None:
        return
    for row in deferred:
        landed_task = await session.get(Task, row.other_task_id)
        sha = str(row.commit_sha)
        # The landing merged the task's work as one commit onto the branch: its first parent is
        # the tip before it.
        base = await asyncio.to_thread(_rev, repo_root, f"{sha}^1")
        if landed_task is None or base is None:
            continue
        changed = await asyncio.to_thread(_changed_between, repo_root, base, sha)
        await _bring_into(
            session, repo_root, _Landing(landed_task, str(row.target), base, sha, changed), task
        )


async def landing_notes(
    session: AsyncSession, task: Task, *, run_id: Optional[str] = None
) -> List[str]:
    """The landing notes *task*'s builder has not been told yet, oldest first, each marked
    delivered by a `note_delivered` row in the caller's transaction (FR-8, D8: delivered once)."""
    rows = (
        (
            await session.execute(
                select(TaskCollision)
                .where(
                    TaskCollision.task_id == task.id,
                    TaskCollision.kind.in_(("brought_in", "conflict", "note_delivered")),
                )
                .order_by(TaskCollision.sequence)
            )
        )
        .scalars()
        .all()
    )
    waiting: Dict[Optional[str], TaskCollision] = {}
    for row in rows:
        if row.kind == "note_delivered":
            waiting.pop(row.other_task_id, None)
        elif row.kind == "brought_in" or row.commit_sha:
            # A conflict row carries a commit only when a landing wrote it.
            waiting[row.other_task_id] = row
    notes: List[str] = []
    for row in sorted(waiting.values(), key=lambda r: r.sequence):
        notes.append("\n".join(str(row.detail or "").splitlines()[:MAX_NOTE_LINES]))
        landed_sha = row.commit_sha
        if row.kind == "brought_in" and row.commit_sha:
            # The merge commit's second parent is the landed commit (Contract: a note's sha).
            repo_root = await _repo_root(session, task.project_id)
            if repo_root is not None:
                landed_sha = await asyncio.to_thread(_rev, repo_root, f"{row.commit_sha}^2")
        session.add(
            new_row(
                project_id=task.project_id,
                kind="note_delivered",
                task_id=task.id,
                other_task_id=row.other_task_id,
                paths=list(row.paths or []),
                target=row.target,
                commit_sha=landed_sha,
                run_id=run_id,
                detail=f"Delivered the landing note of {row.kind} row {row.id}.",
            )
        )
    return notes
