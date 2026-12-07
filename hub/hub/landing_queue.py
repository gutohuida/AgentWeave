"""The landing queue: the one writer that moves a project's main branch (`approved-work-merges-in-
batches`, slice E).

Approval records the verdict at once and queues the task's work here, its merge targets frozen at
that moment (`stage`); retrying an integration, landing a mend resolution and integrating approved
work whose evidence was accepted later queue a landing the same way. Nothing else merges into main.

**Without checks** a landing runs right after the commit that queued it, through the merge approval
always made (`task_integration.integrate`, one `merge --no-ff` per target), and the request that
queued it waits for it (`settle`), so it still answers with the integration outcome.

**With checks** queued landings land in batches, at most one batch at a time per project. Once the
oldest has waited `BATCH_GATHER_SECONDS`, up to `MAX_BATCH` are taken in queue order, prerequisites
first; their targets are merged onto main's tip with plumbing (`build_chain`), one prefix commit per
task, and the project's checks run once on the last prefix (`run_batch_checks`). On a pass main is
fast-forwarded to exactly that commit, so what lands is what was checked; a main that moved under the
batch refuses the fast-forward and the batch is built again on the new tip. A failure of the batch's
own is narrowed over the prefixes to the first task that breaks it, re-running only the failed tests
through the check's re-run command, and that task alone goes back to its author. Whose a failure is,
the project's known-failing list decides (`known_failing.judge`): a batch whose only failures are on
it lands past them, and its landings name the entries (`failures-already-known-are-on-a-list-not-
re-argued`, FR-7, FR-10). A check that ran out of time naming no failing test is run again once,
then narrowed like a failure; no batch is ever held for the operator (FR-9).

**Where main is kept in sync with a remote** (`local-and-github-main-stay-in-sync`, `main_sync`)
every direct landing is batched, with no gather window where there is nothing to check. A batch is
built on the remote's main as a sync fetched it at its start (FR-1), and its checked commit is pushed
with a lease naming that base before the local main moves; it is recorded landed only once the push
succeeded (FR-2, `_push_and_land`). A lease refusal builds it again on the new tip and checks it
again, sending back only a task that no longer merges, at most `main_sync.LEASE_ATTEMPTS` times in a
row (FR-3, D4). Any other refusal leaves it `awaiting_push` with its reason, its tasks approved:
`unreachable`, `credentials` and `remote_keeps_moving` are tried again at every timed sync,
`protected` and `rejected` at Sync now (FR-4, D6, `retry_awaiting_push`).

**No database write transaction is open while git or a check runs.** Each state change is its own
short transaction, committed before the git that follows it, so a restart can tell what happened
(`reconcile_at_startup`): a batch left checking is queued again in order, and one that had moved
main is recorded landed from main's history, never merged twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from . import blocking, check_history, generated_files, project_checks, task_integration
from .db.engine import async_session_factory
from .db.models import LandingBatch, Project, Task, TaskCheckRun, TaskLanding
from .task_transitions import SEND_BACK_MERGE_NEEDED
from .utils import short_id

logger = logging.getLogger(__name__)

#: How long the oldest queued landing waits for others to join its batch: a queued approval waits at
#: most this long, against an 8-18 minute check run.
BATCH_GATHER_SECONDS = 60.0
#: At most this many tasks in one batch, which bounds narrowing at three narrowed runs.
MAX_BATCH = 8

QUEUED = "queued"
CHECKING = "checking"
LANDING = "landing"
HELD = "held"
LANDED = "landed"
NOT_LANDED = "not_landed"
SENT_BACK = "sent_back"
#: Checked, but the remote's main has not taken it yet (`local-and-github-main-stay-in-sync`, FR-4):
#: not landed, its task still approved, its reason one of `PUSH_REASONS` and git's own words.
AWAITING_PUSH = "awaiting_push"
#: Landing states that still wait for the queue.
OPEN = (QUEUED, CHECKING, LANDING, HELD, AWAITING_PUSH)

#: Why a checked batch waits to be pushed (D6, D4). `REMOTE_KEEPS_MOVING`: its push was refused by
#: the lease `main_sync.LEASE_ATTEMPTS` times in a row, so it is built again only at the timed sync.
REMOTE_KEEPS_MOVING = "remote_keeps_moving"
PUSH_REASONS = ("unreachable", "credentials", "protected", "rejected", REMOTE_KEEPS_MOVING)
#: Tried again at every timed sync with no cap (D6): they heal. The others wait for Sync now.
PUSH_RETRIED = ("unreachable", "credentials", REMOTE_KEEPS_MOVING)
#: How a batch superseded by a lease refusal begins its `error`: what the bound counts (D4).
LEASE_REFUSED = "lease refused:"

#: Who overrode a batch's checks (as `task_transition_service.OVERRIDE_BY_*`).
OVERRIDE_BY_HUB = "hub"
OVERRIDE_BY_OPERATOR = "operator"

SSE_EVENT = "task_landing_changed"


# --- targets -------------------------------------------------------------------------------------


def _target_dicts(targets: Optional[Iterable[Any]]) -> Optional[List[Dict[str, Any]]]:
    if targets is None:
        return None
    return [dataclasses.asdict(target) for target in targets]


def targets_of(landing: TaskLanding) -> Optional[List[task_integration.Target]]:
    if landing.targets is None:
        return None
    # Only the target's own fields: an entry also records what was rebuilt for it (`regenerated`).
    names = {f.name for f in dataclasses.fields(task_integration.Target)}
    return [
        task_integration.Target(**{k: v for k, v in entry.items() if k in names})
        for entry in landing.targets
    ]


def target_shas(landing: TaskLanding) -> List[str]:
    return [entry["commit_sha"] for entry in landing.targets or [] if entry.get("commit_sha")]


async def resolve_targets(
    session: AsyncSession, task: Task
) -> Optional[List[task_integration.Target]]:
    """What landing *task* would merge now, asked of git before the caller writes anything; `None`
    where the question cannot be asked (no main branch, no repository), so the landing records why
    nothing merged."""
    from . import project_workspace

    project = await session.get(Project, task.project_id)
    if project is None or not project.main_branch:
        return None
    try:
        root = (await project_workspace.resolve_project_workspace(session, task.project_id)).root
    except Exception:  # noqa: BLE001 -- the landing records the unavailable workspace
        return None
    if await blocking.run(task_integration.repository_fault, root) is not None:
        return None
    return await task_integration.merge_targets(session, task, root)


# --- staging -------------------------------------------------------------------------------------

_KICK_KEY = "landing_queue_kicks"
_RELEASE_KEY = "landing_queue_releases"


def stage(
    session: AsyncSession,
    task: Task,
    *,
    actor_kind: str,
    actor: str,
    kind: str,
    targets: Optional[Iterable[Any]],
    unchecked: bool = False,
    override_reason: Optional[str] = None,
    override_by: Optional[str] = None,
) -> TaskLanding:
    """Queue *task*'s work for landing in the caller's transaction; it is landed once that commits
    (never if it rolls back). *targets* are frozen on the row (`task_integration.Target`s)."""
    landing = TaskLanding(
        id=f"land-{short_id()}",
        project_id=task.project_id,
        task_id=task.id,
        state=QUEUED,
        kind=kind,
        targets=_target_dicts(targets),
        # The operator's override over a failed check lands ahead of the queue (D2).
        order_key=0.0 if unchecked else time.time(),
        unchecked=unchecked,
        override_reason=override_reason,
        override_by=override_by,
        actor_kind=actor_kind,
        actor=actor,
    )
    session.add(landing)
    session.sync_session.info.setdefault(_KICK_KEY, set()).add(task.project_id)
    return landing


def release_after_commit(session: AsyncSession, task: Task) -> None:
    """Remove a finished task's checkout once the caller's transaction commits: its git runs with no
    transaction open (D3). The merge targets are frozen, so release may run before the landing."""
    session.sync_session.info.setdefault(_RELEASE_KEY, []).append((task.project_id, task.id))


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return
    kicks = session.info.pop(_KICK_KEY, set())
    releases = session.info.pop(_RELEASE_KEY, [])
    if not kicks and not releases:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return  # the startup reconcile and the next kick pick it up
    for project_id, task_id in releases:
        _start(project_id, _release(task_id), f"release the checkout of {task_id}")
    for project_id in kicks:
        _start(project_id, _process(project_id), f"land the queue of {project_id}")


@event.listens_for(Session, "after_transaction_end")
def _after_transaction_end(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_KICK_KEY, None)
        session.info.pop(_RELEASE_KEY, None)


# --- background jobs -----------------------------------------------------------------------------

_jobs: Dict[str, Set["asyncio.Task[Any]"]] = {}
_timers: Dict[str, "asyncio.Task[Any]"] = {}
_locks: Dict[Tuple[int, str], asyncio.Lock] = {}


def _start(project_id: str, coro: Any, what: str) -> None:
    try:
        job = asyncio.get_running_loop().create_task(_logged(coro, what))
    except Exception:  # noqa: BLE001
        coro.close()
        logger.warning("could not %s", what, exc_info=True)
        return
    jobs = _jobs.setdefault(project_id, set())
    jobs.add(job)
    job.add_done_callback(jobs.discard)


async def _logged(coro: Any, what: str) -> None:
    try:
        await coro
    except Exception:  # noqa: BLE001 -- the queue is durable; the next kick or restart resumes it
        logger.warning("could not %s", what, exc_info=True)


def _lock(project_id: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), project_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _locks[key] = asyncio.Lock()
    return lock


def kick(project_id: str) -> None:
    """Look at *project_id*'s queue now (fire-and-forget; never raises)."""
    _start(project_id, _process(project_id), f"land the queue of {project_id}")


#: Projects with a batch running now, and the requests waiting on their queue's jobs: a batch is
#: never waited for (it runs minutes), only enqueued behind.
_batching: Set[str] = set()
_batch_waiters: Dict[str, List["asyncio.Future[None]"]] = {}


def _batch_began(project_id: str) -> None:
    _batching.add(project_id)
    for waiter in _batch_waiters.pop(project_id, []):
        if not waiter.done():
            waiter.set_result(None)


def _batch_ended(project_id: str) -> None:
    _batching.discard(project_id)


async def _wait_for_jobs(project_id: str) -> None:
    for _ in range(1000):
        jobs = [job for job in _jobs.get(project_id, ()) if not job.done()]
        if not jobs:
            return
        await asyncio.gather(*jobs, return_exceptions=True)


async def settle(project_id: str) -> None:
    """Wait for what a commit just started for *project_id*: its releases, and without checks its
    landings, so the request that queued them answers with their outcome. A batch is never waited
    for: with checks this returns once the queue has looked, or at once while a batch is running
    (the approval is queued behind it and answers now)."""
    for _ in range(1000):
        jobs = [job for job in _jobs.get(project_id, ()) if not job.done()]
        if not jobs or project_id in _batching:
            return
        waiter: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        _batch_waiters.setdefault(project_id, []).append(waiter)
        try:
            await asyncio.wait([*jobs, waiter], return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiters = _batch_waiters.get(project_id)
            if waiters is not None and waiter in waiters:
                waiters.remove(waiter)
            if not waiter.done():
                waiter.cancel()
        if waiter.done() and not waiter.cancelled():
            return


async def drain(project_id: Optional[str] = None) -> None:
    """Land everything queued now, ignoring the gather window, and wait for it (tests, and an
    operator's "land now")."""
    stuck: Set[str] = set()
    for _ in range(1000):
        projects = [project_id] if project_id else list(_jobs)
        for pid in projects:
            await _wait_for_jobs(pid)
        async with async_session_factory() as session:
            query = select(TaskLanding.project_id).where(TaskLanding.state == QUEUED)
            if project_id:
                query = query.where(TaskLanding.project_id == project_id)
            waiting = sorted(set((await session.execute(query)).scalars().all()) - stuck)
        if not waiting:
            if all(not [j for j in _jobs.get(pid, ()) if not j.done()] for pid in projects):
                return
            continue
        for pid in waiting:
            if not await _process(pid, ignore_window=True):
                stuck.add(pid)  # a batch the Hub could not check: left for its timer


def cancel_timers() -> None:
    for timer in list(_timers.values()):
        timer.cancel()
    _timers.clear()


def _arm_timer(project_id: str, seconds: float) -> None:
    current = _timers.get(project_id)
    if current is not None and not current.done():
        return

    async def _wake() -> None:
        await asyncio.sleep(max(0.0, seconds))
        _timers.pop(project_id, None)
        await _process(project_id)

    with contextlib.suppress(RuntimeError):
        _timers[project_id] = asyncio.get_running_loop().create_task(
            _logged(_wake(), f"land the queue of {project_id}")
        )


# --- the loop ------------------------------------------------------------------------------------


async def _process(project_id: str, *, ignore_window: bool = False) -> bool:
    """Land what *project_id*'s queue holds, one landing or one batch at a time. `False` where it
    stopped with work still queued (the gather window, or a batch the Hub could not check)."""
    async with _lock(project_id):
        for _ in range(10_000):
            await _release_holds(project_id)
            async with async_session_factory() as session:
                project = await session.get(Project, project_id)
                if project is None:
                    return True
                checks = project_checks.configured_checks(project, project_checks.PHASE_LANDING)
                # A project that declares generated files lands in batches even with no checks:
                # the batch is where a conflict only in them is rebuilt (`generated_files`).
                gathered = bool(checks) or generated_files.settings_of(project) is not None
                queued = list(
                    (
                        await session.execute(
                            select(TaskLanding)
                            .where(
                                TaskLanding.project_id == project_id,
                                TaskLanding.state == QUEUED,
                            )
                            .order_by(TaskLanding.order_key, TaskLanding.id)
                        )
                    ).scalars()
                )
                nowhere = await _landing_nowhere(session, queued)
                on_a_pr = await _landing_on_a_pull_request(session, queued)
            if not queued:
                return True
            # So does one whose main is kept in sync with its remote: a batch is what is pushed
            # before it lands (`local-and-github-main-stay-in-sync`, FR-2). With nothing to check
            # or rebuild it waits for no gather window.
            synced = await _syncs(project_id)
            batched = gathered or synced
            pr_landing = next((landing for landing in queued if landing.id in on_a_pr), None)
            if pr_landing is not None:
                # A pull request build's task is pushed to its PR, never merged into main
                # (`a-build-lands-as-one-pull-request`): checked alone on the build branch.
                from . import pull_requests

                pushed = await pull_requests.land(pr_landing.id, checks)
                if not pushed:
                    _arm_timer(project_id, BATCH_GATHER_SECONDS)
                    return False
                continue
            carried = await _carried(project_id, queued) if batched else {}
            alone = (
                queued[0]
                if not batched
                else next(
                    (
                        landing
                        for landing in queued
                        if landing.unchecked
                        or not landing.targets
                        or landing.task_id in nowhere
                        or landing.id in carried
                    ),
                    None,
                )
            )
            if alone is not None:
                # Unchecked by the operator's override, a project without checks, nothing a check
                # could run on (the landing records why nothing merged), or work another task's
                # merge already carried to main (F1126c): the merge approval always made, one
                # landing at a time.
                await land_by_merge(alone.id, carried_by=carried.get(alone.id))
                if synced:
                    # Merged onto the local main with no batch: the sync sends it out now.
                    await _sync(project_id, "a landing merged without a batch")
                continue
            waited = time.time() - min(landing.order_key for landing in queued)
            if gathered and not ignore_window and waited < BATCH_GATHER_SECONDS:
                _arm_timer(project_id, BATCH_GATHER_SECONDS - waited)
                return False
            _batch_began(project_id)
            try:
                ran = await _run_one_batch(project_id, checks, queued)
            except Exception as exc:  # noqa: BLE001 -- the batch ends recorded, never left checking
                logger.warning("a landing batch of %s failed", project_id, exc_info=True)
                await _settle_failed_batch(project_id, f"{type(exc).__name__}: {exc}")
                ran = False
            finally:
                _batch_ended(project_id)
            if not ran:
                # The Hub could not produce a result: tried again after a gather window.
                _arm_timer(project_id, BATCH_GATHER_SECONDS)
                return False
        return True


async def _settle_failed_batch(project_id: str, error: str) -> None:
    """A batch whose run raised: settled as a restart would settle it -- recorded landed where main
    already holds its checked commit, else failed and its tasks queued again."""
    try:
        async with async_session_factory() as session:
            open_batches = list(
                (
                    await session.execute(
                        select(LandingBatch).where(
                            LandingBatch.project_id == project_id,
                            LandingBatch.state.in_(("checking", "landing")),
                        )
                    )
                ).scalars()
            )
        for batch in open_batches:
            await _settle_open_batch(batch, error=error)
    except Exception:  # noqa: BLE001 -- the next restart's reconcile finishes the job
        logger.warning("could not settle the failed batch of %s", project_id, exc_info=True)


async def _carried(project_id: str, landings: Sequence[TaskLanding]) -> Dict[str, str]:
    """The landings among *landings* whose every target is already in main -- carried there inside
    another task's merge (a dependent that brought this work in) -- each with the main commit that
    carried its last target. They land as already integrated, with no batch and no check (F1126c).
    """
    candidates = [landing for landing in landings if target_shas(landing)]
    if not candidates:
        return {}
    root, tip = await _main_root_and_tip(project_id)
    if root is None or tip is None:
        return {}

    def _look() -> Dict[str, str]:
        out: Dict[str, str] = {}
        for landing in candidates:
            shas = target_shas(landing)
            if not all(sha == tip or _is_ancestor(root, sha, tip) for sha in shas):
                continue
            out[landing.id] = _carrier(root, shas[-1], tip)
        return out

    return await blocking.run(_look)


def _carrier(root: Path, sha: str, tip: str) -> str:
    """The first commit on main's first-parent line that holds *sha* (*sha* itself where it is on
    that line)."""
    on_line = project_checks._git(root, "rev-list", "--first-parent", tip)
    if sha in (on_line.stdout or "").split():
        return sha
    listed = project_checks._git(
        root, "rev-list", "--first-parent", "--ancestry-path", "--reverse", f"{sha}..{tip}"
    )
    return next((line for line in (listed.stdout or "").split() if line), sha)


async def _tasks_of_builds_landing(
    session: AsyncSession, landings: Sequence[TaskLanding], landing: str
) -> Set[str]:
    from .db.models import Build

    ids = [row.task_id for row in landings]
    if not ids:
        return set()
    rows = (
        await session.execute(
            select(Task.id)
            .join(Build, Build.id == Task.build_id)
            .where(Task.id.in_(ids), Build.landing == landing)
        )
    ).all()
    return {row[0] for row in rows}


async def _landing_nowhere(session: AsyncSession, landings: Sequence[TaskLanding]) -> Set[str]:
    """The tasks among *landings* whose build lands nowhere (slice D): recorded, never merged."""
    from .builds import LANDING_NOWHERE

    return await _tasks_of_builds_landing(session, landings, LANDING_NOWHERE)


async def _landing_on_a_pull_request(
    session: AsyncSession, landings: Sequence[TaskLanding]
) -> Set[str]:
    """The landings among *landings* of a build landing as a pull request: approval and evidence
    landings are pushed to the PR (`pull_requests.land`); a mend's resolution merges as before."""
    from .builds import LANDING_PULL_REQUEST

    tasks = await _tasks_of_builds_landing(session, landings, LANDING_PULL_REQUEST)
    return {row.id for row in landings if row.task_id in tasks and row.kind != "resolution"}


async def _release_holds(project_id: str) -> None:
    """A landing held on a prerequisite goes back to the queue once that prerequisite landed or is
    queued again (it then lands first). No batch is held for the operator
    (`failures-already-known-are-on-a-list-not-re-argued`, FR-9)."""
    async with async_session_factory() as session:
        held = list(
            (
                await session.execute(
                    select(TaskLanding).where(
                        TaskLanding.project_id == project_id,
                        TaskLanding.state == HELD,
                        TaskLanding.waits_on.is_not(None),
                    )
                )
            ).scalars()
        )
        changed = False
        for landing in held:
            latest = await latest_landing(session, landing.waits_on or "")
            if latest is not None and latest.state in (QUEUED, CHECKING, LANDING, LANDED):
                landing.state, landing.waits_on, landing.reason = QUEUED, None, ""
                changed = True
        if changed:
            await session.commit()


async def _main_root_and_tip(project_id: str) -> Tuple[Optional[Path], Optional[str]]:
    """The project's checkout and its main tip, or `(None, None)` where either cannot be read."""
    from . import project_workspace

    async with async_session_factory() as session:
        project = await session.get(Project, project_id)
        if project is None or not project.main_branch:
            return None, None
        main_branch = project.main_branch
        try:
            root = (await project_workspace.resolve_project_workspace(session, project_id)).root
        except Exception:  # noqa: BLE001 -- nothing to compare against: left as it is
            return None, None
        await session.commit()
    return root, await blocking.run(project_checks.main_tip, root, main_branch)


async def latest_landing(session: AsyncSession, task_id: str) -> Optional[TaskLanding]:
    return (
        (
            await session.execute(
                select(TaskLanding)
                .where(TaskLanding.task_id == task_id)
                .order_by(TaskLanding.created_at.desc(), TaskLanding.id.desc())
                .limit(1)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )


async def open_landing(session: AsyncSession, task_id: str) -> Optional[TaskLanding]:
    """The task's landing that still waits for the queue, if it has one (never more than one)."""
    return (
        (
            await session.execute(
                select(TaskLanding)
                .where(TaskLanding.task_id == task_id, TaskLanding.state.in_(OPEN))
                .order_by(TaskLanding.created_at.desc(), TaskLanding.id.desc())
                .limit(1)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .first()
    )


#: Why a landing ended without moving main when there was nothing there to put: the task is done.
#: Every other `not_landed` reason is work that did not reach main (`work-is-done-when-it-has-landed-
#: on-master-not-when-it-is-approved`, FR-1).
def nothing_to_land() -> Tuple[str, ...]:
    from .builds import LANDS_NOWHERE
    from .pull_requests import NOTHING_TO_PUSH

    ti = task_integration
    return (
        ti.NOTHING_TO_MERGE,
        ti.NO_TASK_BRANCH,
        ti.NOT_A_REPOSITORY,
        LANDS_NOWHERE,
        NOTHING_TO_PUSH,
    )


def is_done(state: Optional[str], reason: Optional[str]) -> bool:
    """Whether an approved task whose latest landing is *state* (None: it never had one) is done."""
    if state is None or state == LANDED:
        return True
    return state == NOT_LANDED and (reason or "") in nothing_to_land()


async def _latest_landings(session: AsyncSession, *where: Any) -> Dict[str, Tuple[str, str]]:
    """Each task matching *where* (conditions on `Task`), less those of a build that lands nowhere,
    with its latest landing's state and reason; a task with no landing is left out."""
    from .builds import LANDING_NOWHERE
    from .db.models import Build

    rows = await session.execute(
        select(Task.id, TaskLanding.state, TaskLanding.reason)
        .join(TaskLanding, TaskLanding.task_id == Task.id)
        .outerjoin(Build, Build.id == Task.build_id)
        .where((Build.landing.is_(None)) | (Build.landing != LANDING_NOWHERE), *where)
        .order_by(TaskLanding.created_at, TaskLanding.id)
    )
    latest: Dict[str, Tuple[str, str]] = {}
    for task_id, state, reason in rows.all():
        latest[task_id] = (state, reason or "")
    return latest


async def unlanded(session: AsyncSession, *where: Any) -> Dict[str, Tuple[str, str]]:
    """The approved tasks matching *where* (conditions on `Task`) that are not done yet, each with
    its latest landing's state and reason (`work-is-done-when-it-has-landed-on-master-not-when-it-
    is-approved`, FR-1, FR-9).

    **Done is approved and landed.** An approved task is done once its latest landing has landed,
    or ended with nothing there to land; one queued, being checked, held, pushed to a pull request
    not merged yet (`pull_requests.PUSHED`), not landed or sent back is not. A task in a build that
    lands nowhere is done at approval, and so is one that never had a landing (approved before the
    landing queue existed). No new status and no new step: the landing's own row decides."""
    latest = await _latest_landings(session, Task.status == "approved", *where)
    return {task_id: entry for task_id, entry in latest.items() if not is_done(*entry)}


async def landing_states(session: AsyncSession, *where: Any) -> Dict[str, Tuple[str, str]]:
    """What the Running tab shows of each task matching *where* on its way to main (FR-6): the
    approved ones not landed (`unlanded`), and those a landing sent back that have not been
    approved again or rejected, each with its latest landing's state and reason. A landing
    withdrawn because the operator sent the task back is not the landing's verdict, so not here."""
    shown = await unlanded(session, *where)
    for task_id, (state, reason) in (
        await _latest_landings(session, Task.status.not_in(("approved", "rejected")), *where)
    ).items():
        if state == SENT_BACK and reason != WITHDRAWN:
            shown[task_id] = (state, reason)
    return shown


async def _claim(landing_ids: Sequence[str], to_state: str, batch_id: Optional[str]) -> List[str]:
    """Move each still-queued landing to *to_state* (compare-and-set) and commit; the ids moved."""
    moved: List[str] = []
    async with async_session_factory() as session:
        for landing_id in landing_ids:
            result = await session.execute(
                update(TaskLanding)
                .where(TaskLanding.id == landing_id, TaskLanding.state == QUEUED)
                .values(state=to_state, batch_id=batch_id, updated_at=_now())
                .execution_options(synchronize_session=False)
            )
            if result.rowcount:
                moved.append(landing_id)
        await session.commit()
    return moved


def _now() -> datetime:
    return datetime.now(timezone.utc)


WITHDRAWN = "the task is no longer approved, so its work does not land"


async def withdraw(session: AsyncSession, task: Task) -> None:
    """Cancel *task*'s landings that have not moved main, in the caller's transaction: the task left
    `approved` (the operator sent it back), so what it queued, or what a batch is checking for it,
    must not land. A batch that was checking it finds the landing no longer its own and is built
    again without it (`_land_batch`)."""
    rows = (
        await session.execute(
            select(TaskLanding).where(
                TaskLanding.task_id == task.id,
                TaskLanding.state.in_((QUEUED, CHECKING, HELD, AWAITING_PUSH)),
            )
        )
    ).scalars()
    for row in rows:
        row.state, row.reason, row.ended_at = SENT_BACK, WITHDRAWN, _now()
        row.waits_on = None


async def _drop_unapproved(landings: List[TaskLanding]) -> List[TaskLanding]:
    """*landings* less those whose task is not approved now (cancelled where it was not already)."""
    if not landings:
        return landings
    kept: List[TaskLanding] = []
    async with async_session_factory() as session:
        for landing in landings:
            task = await session.get(Task, landing.task_id)
            if task is not None and task.status == "approved":
                kept.append(landing)
                continue
            row = await session.get(TaskLanding, landing.id)
            if row is not None and row.state in (QUEUED, CHECKING, HELD, AWAITING_PUSH):
                row.state, row.reason, row.ended_at = SENT_BACK, WITHDRAWN, _now()
        await session.commit()
    return kept


# --- landing by merge (no checks, an unchecked override, nothing to check) -----------------------


async def land_by_merge(
    landing_id: str, *, carried_by: Optional[str] = None
) -> List[task_integration.IntegrationResult]:
    """Land one landing with the merge approval always made, and record what happened. The git runs
    with no transaction open; the records are written once it returns. *carried_by* names the main
    commit that already holds the work (F1126c), recorded as what landed it."""
    from . import project_workspace
    from .builds import (
        LANDING_NOWHERE,
        LANDING_PULL_REQUEST,
        LANDS_NOWHERE,
        LANDS_ON_A_PULL_REQUEST,
    )
    from .db.models import Build

    if not await _claim([landing_id], LANDING, None):
        return []
    ti = task_integration
    async with async_session_factory() as session:
        landing = await session.get(TaskLanding, landing_id)
        task = await session.get(Task, landing.task_id) if landing is not None else None
        project = await session.get(Project, landing.project_id) if landing is not None else None
        if landing is None or task is None or project is None:
            return []
        if task.status != "approved":
            landing.state, landing.reason, landing.ended_at = SENT_BACK, WITHDRAWN, _now()
            await session.commit()
            return []
        resolution = landing.kind == "resolution"
        results: List[task_integration.IntegrationResult] = []
        root: Optional[Path] = None
        build = await session.get(Build, task.build_id) if task.build_id else None
        if build is not None and build.landing == LANDING_NOWHERE and not resolution:
            results = [ti.IntegrationResult(outcome=ti.SKIPPED, reason=LANDS_NOWHERE)]
        elif build is not None and build.landing == LANDING_PULL_REQUEST and not resolution:
            results = [ti.IntegrationResult(outcome=ti.SKIPPED, reason=LANDS_ON_A_PULL_REQUEST)]
        elif not project.main_branch:
            results = [ti.IntegrationResult(outcome=ti.SKIPPED, reason=ti.NO_MAIN_BRANCH)]
        else:
            try:
                root = (
                    await project_workspace.resolve_project_workspace(session, task.project_id)
                ).root
            except Exception as exc:  # noqa: BLE001 -- any workspace failure is a skip
                results = [
                    ti.IntegrationResult(
                        outcome=ti.SKIPPED,
                        reason=ti.WORKSPACE_UNAVAILABLE.format(error=exc),
                        target_branch=project.main_branch,
                    )
                ]
            # Whatever resolving the workspace wrote is committed before any git below.
            await session.commit()
        main_branch = project.main_branch
        if root is not None and not results:
            fault = await blocking.run(ti.repository_fault, root)
            if fault is not None:
                if await ti.repository_proof(session, task, root):
                    results = [
                        ti.IntegrationResult(
                            outcome=ti.FAILED,
                            reason=ti.GIT_UNREADABLE.format(error=fault),
                            target_branch=main_branch,
                        )
                    ]
                else:
                    results = [
                        ti.IntegrationResult(
                            outcome=ti.SKIPPED,
                            reason=ti.NOT_A_REPOSITORY,
                            target_branch=main_branch,
                        )
                    ]
        if root is not None and not results:
            targets = targets_of(landing)
            if targets is None:
                targets = await ti.merge_targets(session, task, root)
            if not targets:
                results = [
                    ti.IntegrationResult(
                        outcome=ti.SKIPPED,
                        reason=(
                            ti.NOTHING_TO_MERGE
                            if await ti.evidence_governs(session, task)
                            else ti.NO_TASK_BRANCH
                        ),
                        target_branch=main_branch,
                    )
                ]
            else:
                hub_written = await _hub_written(session, task.project_id)
                await session.commit()  # nothing staged: no transaction across the merge below
                merge_root, branch = root, main_branch
                label = " ".join(f"{task.display_id}: {task.title}".split())
                results = await blocking.run_serialized(
                    lambda: [
                        ti.integrate(
                            merge_root,
                            target,
                            branch,
                            hub_written=hub_written,
                            task_label=label,
                        )
                        for target in targets
                    ]
                )
        await _record_merge(session, landing_id, results, root, carried_by=carried_by)
    return results


async def _hub_written(session: AsyncSession, project_id: str) -> Set[str]:
    """The documents whose file holds only the Hub's write (F515): not an operator's edit."""
    from . import project_workspace
    from .task_transition_service import hub_written_documents

    try:
        workspace = await project_workspace.resolve_project_workspace(session, project_id)
    except Exception:  # noqa: BLE001 -- nothing is exempt
        return set()
    return set(await hub_written_documents(session, workspace, project_id))


async def _record_merge(
    session: AsyncSession,
    landing_id: str,
    results: List[task_integration.IntegrationResult],
    root: Optional[Path],
    *,
    carried_by: Optional[str] = None,
) -> None:
    """Write a merge landing's integration records and its state in one short transaction."""
    from .task_transition_service import _redrain_after_commit

    ti = task_integration
    landing = await session.get(TaskLanding, landing_id)
    task = await session.get(Task, landing.task_id)
    newest = await ti.newest_per_target(session, task.id)
    for result in results:
        previous = newest.get((result.commit_sha, result.target_branch))
        already = ti.ALREADY_INTEGRATED.format(
            commit=(result.commit_sha or "")[:12], target=result.target_branch
        )
        if (
            result.outcome == ti.SKIPPED
            and result.reason == already
            and previous is not None
            and (previous.outcome, previous.reason) == (ti.SKIPPED, already)
        ):
            continue  # F715: the newest record already says so
        _record(session, task, result, landing, override_reason=landing.override_reason)
    landed = all(
        result.outcome == ti.MERGED
        or (
            result.outcome == ti.SKIPPED
            and result.reason
            == ti.ALREADY_INTEGRATED.format(
                commit=(result.commit_sha or "")[:12], target=result.target_branch
            )
        )
        for result in results
    )
    landing.state = LANDED if landed else NOT_LANDED
    landing.reason = "" if landed else next((r.reason for r in results if r.reason), "")
    landing.landed_sha = next((r.commit_sha for r in results if r.outcome == ti.MERGED), None)
    if landed and landing.landed_sha is None:
        landing.landed_sha = carried_by
    landing.ended_at = _now()
    merged = any(result.outcome == ti.MERGED for result in results)
    project_id, task_id = task.project_id, task.id
    merges = [
        (result.target_branch, result.merged_sha)
        for result in results
        if result.outcome == ti.MERGED and result.target_branch and result.merged_sha
    ]
    if merged:
        _redrain_after_commit(session, project_id)
    await session.commit()
    await _announce(session, [landing_id])
    if merged and root is not None:
        await _refresh_reachability(project_id, root)
        # The task's work, as the merge commit that put it on main, brought into the running tasks
        # that changed the same files, as a batch's landing does
        # (`parallel-tasks-see-what-their-siblings-changed`, FR-7, D6).
        from . import sibling_awareness

        for branch, merge_commit in merges:
            parent = await blocking.run(
                project_checks._git, root, "rev-parse", "--verify", "--quiet", f"{merge_commit}^1"
            )
            before = parent.stdout.strip() if parent.returncode == 0 else ""
            sibling_awareness.schedule_bring_in_landed(
                project_id, branch, [(task_id, before, merge_commit)]
            )


def _record(
    session: AsyncSession,
    task: Task,
    result: task_integration.IntegrationResult,
    landing: TaskLanding,
    *,
    batch_id: Optional[str] = None,
    override_reason: Optional[str] = None,
) -> None:
    """One integration record, and the stall it opens or ends (`stalls.py`)."""
    from . import stalls
    from .builds import LANDS_NOWHERE

    ti = task_integration
    by = landing.actor or ("operator" if landing.actor_kind == "operator" else "")
    row = ti.record(session, task, result, actor_kind=landing.actor_kind, actor=by)
    row.batch_id = batch_id
    row.override_reason = override_reason
    if result.outcome == ti.MERGED:
        stalls.resolve_task_after_commit(session, task.project_id, task.id, by=by)
    elif (
        result.outcome in (ti.SKIPPED, ti.FAILED)
        and result.reason
        != ti.ALREADY_INTEGRATED.format(
            commit=(result.commit_sha or "")[:12], target=result.target_branch
        )
        and result.reason != LANDS_NOWHERE
    ):
        cause = "integration_failed" if result.outcome == ti.FAILED else "integration_skipped"
        stalls.report_after_commit(
            session,
            task.project_id,
            cause=cause,
            subject=task.id,
            text=(
                f"{task.display_id} ({task.title!r}) was approved, but its merge into "
                f"{result.target_branch or 'the main branch'} {result.outcome}: "
                f"{(result.reason or '').strip()[:1500]}"
            ),
            task_id=task.id,
        )


async def _refresh_reachability(project_id: str, root: Path) -> None:
    from . import requirement_evidence

    async with async_session_factory() as session:
        project = await session.get(Project, project_id)
        await requirement_evidence.refresh_reachability(
            session, project_id, root, main_branch=project.main_branch if project else None
        )
        await session.commit()


async def _announce(session: AsyncSession, landing_ids: Sequence[str]) -> None:
    """Tell the operator's app each landing's new state (`task_landing_changed`), and record the
    ones they are notified of. A landing that landed finishes its build when it was the build's
    last work (`builds.finish_landed`): every writer of a landing's end passes through here, after
    its commit. Never raises."""
    from .builds import finish_landed
    from .sse import sse_manager
    from .utils import persist_event

    ended: List[str] = []
    try:
        for landing_id in landing_ids:
            landing = await session.get(TaskLanding, landing_id)
            if landing is None:
                continue
            if landing.state in (LANDED, NOT_LANDED):
                ended.append(landing.task_id)
            task = await session.get(Task, landing.task_id)
            payload = {
                "task_id": landing.task_id,
                "task_title": task.title if task is not None else landing.task_id,
                "landing_id": landing.id,
                "state": landing.state,
                "batch_id": landing.batch_id,
                "reason": (landing.reason or "")[:500],
            }
            await sse_manager.broadcast(landing.project_id, SSE_EVENT, payload)
            if landing.state in (LANDED, SENT_BACK, HELD):
                await persist_event(
                    session,
                    landing.project_id,
                    SSE_EVENT,
                    payload,
                    severity="info" if landing.state == LANDED else "warn",
                )
    except Exception:  # noqa: BLE001
        logger.debug("landing broadcast failed", exc_info=True)
    await finish_landed(ended)


# --- releasing a finished task's checkout --------------------------------------------------------


async def _release(task_id: str) -> None:
    from .task_transition_service import TERMINAL_STATUSES, release_task_workspace

    async with async_session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None or task.status not in TERMINAL_STATUSES:
            return  # the move that asked for it did not stand
        await release_task_workspace(session, task)
        await session.commit()


# --- batches -------------------------------------------------------------------------------------


@dataclass
class Chain:
    """`build_chain`'s answer: one prefix commit per task merged, in order, and the tasks taken out
    because their work does not merge onto the ones before them."""

    tasks: List[str] = field(default_factory=list)
    prefixes: List[str] = field(default_factory=list)
    #: `(task_id, conflicting paths, the earlier batch tasks that touched them)`.
    conflicts: List[Tuple[str, List[str], List[str]]] = field(default_factory=list)
    #: Per task, its targets already in the base (recorded as already integrated).
    already: Dict[str, List[str]] = field(default_factory=dict)
    #: Per task, each target whose generated files were rebuilt (`generated_files`), as recorded.
    regenerated: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    #: Per task taken out, the rebuild that failed: its report replaces the conflict report.
    rebuild_failures: Dict[str, "generated_files.Failure"] = field(default_factory=dict)
    error: str = ""

    @property
    def conflict(self) -> Optional[Tuple[str, List[str], List[str]]]:
        return self.conflicts[0] if self.conflicts else None


def build_chain(
    root: Path,
    base: str,
    work: Sequence[Tuple[str, Sequence[str]]],
    generated: Optional["generated_files.Settings"] = None,
) -> Chain:
    """Merge each task's targets onto *base* in order with plumbing only (`merge-tree`,
    `commit-tree`; no checkout or branch moves). Blocking; the caller runs it off the loop.

    *generated*, the project's generated-files setting: a target that conflicts only in those paths
    is merged with them rebuilt (`generated_files.rebuild`, in a scratch worktree) instead of being
    taken out; a rebuild that fails takes the task out with its report."""
    git = project_checks._git
    chain = Chain()
    tip = base
    touched: List[Tuple[str, Set[str]]] = []
    for task_id, shas in work:
        start = tip
        failed: Optional[List[str]] = None
        for sha in shas:
            if git(root, "merge-base", "--is-ancestor", sha, tip).returncode == 0:
                chain.already.setdefault(task_id, []).append(sha)
                continue
            merged = git(root, "merge-tree", "--write-tree", "--name-only", tip, sha)
            lines = merged.stdout.splitlines()
            if merged.returncode != 0 or not lines:
                paths = []
                for line in lines[1:]:
                    if not line.strip():
                        break
                    paths.append(line.strip())
                failed = paths or ["(unknown path)"]
                if merged.returncode == 1 and generated_files.rebuildable(generated, failed):
                    assert generated is not None
                    outcome = generated_files.rebuild(
                        root, tip, sha, generated, f"Integrate approved work {sha[:12]}", failed
                    )
                    if isinstance(outcome, generated_files.Rebuilt):
                        chain.regenerated.setdefault(task_id, []).append(outcome.record(target=sha))
                        tip, failed = outcome.commit, None
                        continue
                    chain.rebuild_failures[task_id] = outcome
                break
            commit = git(
                root,
                "commit-tree",
                lines[0].strip(),
                "-p",
                tip,
                "-p",
                sha,
                "-m",
                f"Integrate approved work {sha[:12]}",
            )
            if commit.returncode != 0:
                chain.error = f"git commit-tree failed: {commit.stderr.strip()[:300]}"
                return chain
            tip = commit.stdout.strip()
        if failed is not None:
            tip = start
            chain.regenerated.pop(task_id, None)
            earlier = [other for other, paths in touched if paths & set(failed)]
            chain.conflicts.append((task_id, failed, earlier))
            continue
        changed = set(project_checks.changed_paths(root, start, tip) or [])
        touched.append((task_id, changed))
        chain.tasks.append(task_id)
        chain.prefixes.append(tip)
    return chain


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return (
        ancestor != descendant
        and project_checks._git(
            root, "merge-base", "--is-ancestor", ancestor, descendant
        ).returncode
        == 0
    )


def order_with_prerequisites(
    root: Path, tip: str, landings: Sequence[TaskLanding]
) -> List[TaskLanding]:
    """*landings* in queue order with each prerequisite moved ahead of the tasks built on it (a task
    whose merge targets contain another's commit). Blocking."""
    shas = {
        landing.id: [s for s in target_shas(landing) if not _is_ancestor(root, s, tip) and s != tip]
        for landing in landings
    }
    needs: Dict[str, Set[str]] = {landing.id: set() for landing in landings}
    for b in landings:
        for a in landings:
            if a.id == b.id or a.task_id == b.task_id:
                continue
            if any(_is_ancestor(root, x, y) for x in shas[a.id] for y in shas[b.id]):
                needs[b.id].add(a.id)
    ordered: List[TaskLanding] = []
    placed: Set[str] = set()

    def place(landing: TaskLanding, seen: Set[str]) -> None:
        if landing.id in placed or landing.id in seen:
            return
        seen.add(landing.id)
        for other in landings:
            if other.id in needs[landing.id]:
                place(other, seen)
        placed.add(landing.id)
        ordered.append(landing)

    for landing in landings:
        place(landing, set())
    return ordered


def _sent_back_prerequisite(
    root: Path, tip: str, landing: TaskLanding, sent_back: Sequence[TaskLanding]
) -> Optional[str]:
    """The task, among those whose latest landing was sent back, whose work *landing* builds on."""
    mine = [s for s in target_shas(landing) if not _is_ancestor(root, s, tip) and s != tip]
    for other in sent_back:
        if other.task_id == landing.task_id:
            continue
        theirs = [s for s in target_shas(other) if not _is_ancestor(root, s, tip) and s != tip]
        if any(_is_ancestor(root, x, y) or x == y for x in theirs for y in mine):
            return other.task_id
    return None


async def _run_one_batch(
    project_id: str, checks: List[Dict[str, Any]], queued: List[TaskLanding]
) -> bool:
    """Build, check and land (or narrow) one batch. `False` where nothing more can be done now."""
    from . import project_workspace

    async with async_session_factory() as session:
        project = await session.get(Project, project_id)
        try:
            root = (await project_workspace.resolve_project_workspace(session, project_id)).root
        except Exception:  # noqa: BLE001 -- the merge path records the unavailable workspace
            root = None
        await session.commit()
        main_branch = project.main_branch if project is not None else None
        generated = generated_files.settings_of(project)
        sent_back = []
        for landing in (
            await session.execute(
                select(TaskLanding).where(
                    TaskLanding.project_id == project_id, TaskLanding.state == SENT_BACK
                )
            )
        ).scalars():
            latest = await latest_landing(session, landing.task_id)
            if latest is not None and latest.id == landing.id:
                sent_back.append(landing)
    if root is None or not main_branch:
        for landing in queued:
            await land_by_merge(landing.id)
        return True
    # Where main is kept in sync, the batch is built on the remote's main as a sync just fetched it,
    # never on a local main holding commits the remote lacks (FR-1).
    tip = await _batch_base(project_id, root, main_branch)
    if tip is None:
        for landing in queued:
            await land_by_merge(landing.id)
        return True

    ordered = await blocking.run(order_with_prerequisites, root, tip, queued)
    waits: Dict[str, str] = {}
    for landing in ordered:
        prerequisite = await blocking.run(_sent_back_prerequisite, root, tip, landing, sent_back)
        if prerequisite is not None:
            waits[landing.id] = prerequisite
    if waits:
        await _hold_on(waits)
    chosen = [landing for landing in ordered if landing.id not in waits][:MAX_BATCH]
    if not chosen:
        return bool(waits)

    batch_id = f"lbat-{short_id()}"
    async with async_session_factory() as session:
        session.add(
            LandingBatch(
                id=batch_id,
                project_id=project_id,
                base_sha=tip,
                state="checking",
                task_ids=[landing.task_id for landing in chosen],
                prefixes=[],
                results=[],
                narrowing=[],
                check_runs=0,
            )
        )
        await session.commit()
    claimed = set(await _claim([landing.id for landing in chosen], CHECKING, batch_id))
    chosen = [landing for landing in chosen if landing.id in claimed]
    chosen = await _drop_unapproved(chosen)
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.task_ids = [landing.task_id for landing in chosen]
        # When the earliest of its tasks became ready to land (FR-7): its wait starts there.
        batch.ready_at = min((landing.created_at for landing in chosen), default=None)
        await session.commit()
        await _announce(session, [landing.id for landing in chosen])
    if not chosen:
        await _end_batch(batch_id, "failed", error="nothing left to land")
        return True
    # The checkout's half of landing, asked before the checks rather than only after them (F1086):
    # a dirty checkout refused a batch half an hour of checks later. `_land_batch` asks again.
    async with async_session_factory() as session:
        hub_written = await _hub_written(session, project_id)
        await session.commit()
    obstacle = await blocking.run(
        task_integration.checkout_obstacle, root, main_branch, hub_written
    )
    if obstacle is not None:
        await _not_landed(batch_id, chosen, main_branch, obstacle)
        return False

    chain = await blocking.run(
        build_chain,
        root,
        tip,
        [(landing.task_id, target_shas(landing)) for landing in chosen],
        generated,
    )
    by_task = {landing.task_id: landing for landing in chosen}
    if chain.error:
        await _requeue([landing.id for landing in chosen])
        await _end_batch(batch_id, "failed", error=chain.error)
        return False
    async with async_session_factory() as session:
        named = dict(
            (
                await session.execute(
                    select(Task.id, Task.readable_id).where(Task.id.in_(list(by_task)))
                )
            ).all()
        )
    for task_id, paths, earlier in chain.conflicts:
        failure = chain.rebuild_failures.get(task_id)
        await _send_back(
            by_task[task_id].id,
            batch_id,
            (
                generated_files.failure_report(
                    failure, named.get(task_id) or task_id, f"landing batch {batch_id}"
                )
                if failure is not None
                else _conflict_report(
                    named.get(task_id) or task_id,
                    paths,
                    [named.get(other) or other for other in earlier],
                    batch_id,
                )
            ),
            SEND_BACK_MERGE_NEEDED,
            (
                f"Rebuilding its generated files failed in landing batch {batch_id}: "
                f"{failure.reason}."
                if failure is not None
                else f"Its work conflicts with the main branch in landing batch {batch_id}: "
                "merge it again."
            ),
        )
    await record_regenerated(
        [(by_task[t].id, entries) for t, entries in chain.regenerated.items() if t in by_task],
        batch_id=batch_id,
    )
    # A task built on one taken out does not land without it.
    removed = {task_id for task_id, _, _ in chain.conflicts}
    kept_tasks: List[str] = []
    kept_prefixes: List[str] = []
    for task_id, prefix in zip(chain.tasks, chain.prefixes, strict=True):
        kept_tasks.append(task_id)
        kept_prefixes.append(prefix)
    if removed:
        dependents = await blocking.run(
            _dependents_of,
            root,
            tip,
            [by_task[t] for t in removed],
            [by_task[t] for t in kept_tasks],
        )
        if dependents:
            # Built on work taken out: they wait for it, and the batch is built again without them.
            await _hold_on({by_task[t].id: waits_on for t, waits_on in dependents.items()})
            await _requeue([by_task[t].id for t in kept_tasks if t not in dependents])
            await _end_batch(batch_id, "failed", error="rebuilt without the work taken out")
            return True
    if not kept_tasks:
        await _end_batch(batch_id, "failed", error="every task in the batch was taken out")
        return True

    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.task_ids = kept_tasks
        batch.prefixes = kept_prefixes
        batch.merged_sha = kept_prefixes[-1]
        await session.commit()

    landings = [by_task[t] for t in kept_tasks]
    outcome = (
        await run_batch_checks(root, project_id, batch_id, tip, kept_prefixes[-1], checks, landings)
        if checks
        else BatchChecks(state="passed")  # batched only for its generated files: nothing to run
    )
    return await _decide(
        root,
        main_branch,
        project_id,
        batch_id,
        tip,
        kept_tasks,
        kept_prefixes,
        landings,
        checks,
        outcome,
        chain,
    )


async def record_regenerated(
    rebuilt: Sequence[Tuple[str, List[Dict[str, Any]]]], *, batch_id: str
) -> None:
    """Record on each landing (its target's `regenerated`) and in its task's history the generated
    files a batch rebuilt for it, and how long the command took (FR-8)."""
    if not rebuilt:
        return
    async with async_session_factory() as session:
        for landing_id, entries in rebuilt:
            landing = await session.get(TaskLanding, landing_id)
            if landing is None:
                continue
            by_target = {entry["target"]: entry for entry in entries}
            targets = []
            for target in landing.targets or []:
                entry = by_target.get(target.get("commit_sha"))
                targets.append(
                    {**target, "regenerated": {**entry, "batch_id": batch_id}}
                    if entry is not None
                    else target
                )
            landing.targets = targets
            for entry in entries:
                await generated_files.record_event(
                    session,
                    landing.project_id,
                    landing.task_id,
                    {**entry, "where": "landing", "landing_id": landing.id, "batch_id": batch_id},
                )
        await session.commit()


def regenerated_of(landing: TaskLanding) -> Optional[Dict[str, Any]]:
    """What a landing's targets record as rebuilt (`record_regenerated`), in the design's shape:
    `{"paths": [...], "seconds": <float>}` with each target's own rebuild under `rebuilds`, or
    `None` where nothing was rebuilt."""
    rebuilds = [
        dict(target["regenerated"])
        for target in landing.targets or []
        if isinstance(target, dict) and target.get("regenerated")
    ]
    if not rebuilds:
        return None
    return {
        "paths": sorted({path for entry in rebuilds for path in entry.get("paths") or []}),
        "seconds": round(sum(float(entry.get("seconds") or 0.0) for entry in rebuilds), 1),
        "rebuilds": rebuilds,
    }


def _dependents_of(
    root: Path, tip: str, removed: Sequence[TaskLanding], kept: Sequence[TaskLanding]
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for landing in kept:
        prerequisite = _sent_back_prerequisite(root, tip, landing, removed)
        if prerequisite is not None:
            out[landing.task_id] = prerequisite
    return out


def _conflict_report(task_id: str, paths: List[str], earlier: List[str], batch_id: str) -> str:
    against = (
        "the work of " + ", ".join(earlier) + ", landed ahead of it in the same batch"
        if earlier
        else "the main branch"
    )
    return (
        f"Task {task_id}'s work does not merge cleanly onto {against} (landing batch {batch_id}): "
        f"{', '.join(paths[:10])}. Merge that work into the task's branch, resolve the conflict, "
        "and complete the task again."
    )


async def _hold_on(waits: Dict[str, str]) -> None:
    async with async_session_factory() as session:
        for landing_id, prerequisite in waits.items():
            landing = await session.get(TaskLanding, landing_id)
            if landing is None or landing.state not in (QUEUED, CHECKING):
                continue
            landing.state, landing.batch_id, landing.waits_on = HELD, None, prerequisite
            landing.reason = (
                f"its work is built on {prerequisite}'s, which has not landed: it lands after it"
            )
        await session.commit()
        await _announce(session, list(waits))


async def _requeue(landing_ids: Sequence[str]) -> None:
    """Put landings back in the queue, keeping their place (`order_key` is unchanged)."""
    if not landing_ids:
        return
    async with async_session_factory() as session:
        for landing_id in landing_ids:
            landing = await session.get(TaskLanding, landing_id)
            if landing is not None and landing.state in (CHECKING, LANDING, HELD, AWAITING_PUSH):
                landing.state, landing.batch_id, landing.reason = QUEUED, None, ""
        await session.commit()
        await _announce(session, list(landing_ids))


async def _end_batch(batch_id: str, state: str, **fields: Any) -> None:
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        if batch is None:
            return
        batch.state = state
        for name, value in fields.items():
            setattr(batch, name, value)
        if state not in ("checking", "held", "landing"):
            batch.ended_at = _now()
        await _close_batch_run(session, batch)
        await session.commit()


@dataclass
class BatchChecks:
    """What one batch's check run found."""

    state: str  # passed, failed or error
    results: List[Dict[str, Any]] = field(default_factory=list)
    run_id: Optional[str] = None
    error: str = ""
    #: A check ran out of time naming no failing test: nothing was judged, so no task's to blame.
    unjudged: bool = False


async def run_batch_checks(
    root: Path,
    project_id: str,
    batch_id: str,
    base: str,
    merged: str,
    checks: List[Dict[str, Any]],
    landings: Sequence[TaskLanding],
    *,
    quiet: bool = False,
) -> BatchChecks:
    """The project's checks, once, on *merged* (main's tip *base* with the batch's work), through
    `project_checks`' runner, semaphore and confirmation; a failure is judged against the
    known-failing list (`known_failing.judge`), never on a checkout of main. Recorded as a
    `TaskCheckRun` on the batch's first task, so a pass of this tree is reused like any other.

    *quiet*: run holding every check slot, once no other check run holds one -- a disturbed run's
    run again (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-4)."""
    owner = f"batch-{batch_id}"
    run_id = f"chk-{short_id()}"
    tree = await blocking.run(project_checks.tree_of, root, merged)
    changed = await blocking.run(project_checks.changed_paths, root, base, merged)
    async with async_session_factory() as session:
        passes = await project_checks.passes_on_tree(session, project_id, tree) if tree else {}
        session.add(
            TaskCheckRun(
                id=run_id,
                project_id=project_id,
                task_id=landings[0].task_id,
                main_sha=base,
                target_shas=[sha for landing in landings for sha in target_shas(landing)],
                merged_sha=merged,
                state="running",
                results=[],
                error="",
            )
        )
        await session.commit()
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.check_run_id = run_id
        await session.commit()
    planned = project_checks.planned_results(checks, changed, tree, passes)
    from . import known_failing

    # Told the listed tests, so a batch that lands says which of them it ran and passed (FR-4).
    checks = await known_failing.watching(project_id, checks)
    results: List[Dict[str, Any]] = []
    path: Optional[Path] = None
    state, error = "passed", ""
    unjudged = False
    ran = 0  # the check runs this makes, confirmations included (FR-7)
    try:
        slots = project_checks._every_slot() if quiet else project_checks.check_slot(landing=True)
        async with slots:
            await project_checks._took_slot(run_id)  # FR-1: the batch's wait survives a restart
            await _batch_took_slot(batch_id)
            for check, already in zip(checks, planned, strict=True):
                result = already or project_checks.skipped(check, changed)
                if result is None:
                    if path is None:
                        path = await asyncio.to_thread(
                            project_checks._checkout, root, owner, merged
                        )
                    result = await asyncio.to_thread(
                        project_checks.run_one, check_history.recording(check), path, owner
                    )
                    ran += 1
                    outcomes = check_history.take(result)
                    if project_checks.unjudged_timeout(result):
                        # Out of time naming no failing test: it says nothing about the work, so
                        # it is neither confirmed nor narrowed (FR-10, as a task's own run).
                        await _record_history(project_id, run_id, merged, check, outcomes, result)
                        result.update(tree=tree, check_digest=project_checks.check_digest(check))
                        results.append(result)
                        unjudged = True
                        error = UNJUDGED_TIMEOUT + (
                            f" the check {check['name']} ran past its "
                            f"{check.get('timeout_seconds')}s time limit and named no failing test"
                        )
                        break
                    # A check whose command never started is neither confirmed nor judged: no
                    # entry excuses it and no task is blamed for it (`a-check-that-cannot-run-
                    # says-so-and-is-never-silently-excused`, FR-5, FR-6); the rest still run.
                    judged = project_checks.failed(result) and not project_checks.could_not_run(
                        result
                    )
                    if judged:
                        # Quarantined failures are excused first, never re-run (FR-2, FR-3).
                        from . import quarantine

                        await quarantine.excuse(project_id, check, result, changed)
                        judged = project_checks.failed(result)
                    if judged:
                        await asyncio.to_thread(
                            project_checks.confirm_failure, check, path, result, owner, changed
                        )
                        ran += 1
                        if result.get("flaky"):
                            await _record_run(run_id, results + [result])
                            from . import flaky_tests

                            await flaky_tests.record_flake(run_id, result)
                    await _record_history(project_id, run_id, merged, check, outcomes, result)
                    if judged and project_checks.failed(result):
                        # Whose it is, the list decides (FR-7): nothing runs on main for it.
                        await known_failing.judge(
                            project_id=project_id,
                            task_id=None,
                            run_id=run_id,
                            root=root,
                            main_sha=base,
                            check=check,
                            result=result,
                        )
                    result.update(tree=tree, check_digest=project_checks.check_digest(check))
                results.append(result)
                await _record_run(run_id, results)
                if project_checks.counts_against(result):
                    break  # the batch's own failure decides it
    except Exception as exc:  # noqa: BLE001 -- a run ends recorded, never `running` forever
        logger.warning("the checks of batch %s failed to complete", batch_id, exc_info=True)
        state, error = "error", f"{type(exc).__name__}: {exc}"
    finally:
        if path is not None:
            await asyncio.to_thread(project_checks._remove_checkout, root, path)
        await _batch_checks_ran(batch_id, ran)
    if unjudged:
        state = "error"
    elif state != "error":
        state = "failed" if any(project_checks.failed(r) for r in results) else "passed"
    await _record_run(
        run_id,
        results,
        state=state,
        error=error,
        ended_by=project_checks.ENDED_BY_TIMEOUT if unjudged else None,
    )
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.results = results
        await session.commit()
    if any(isinstance(r, dict) and r.get("flaky") for r in results):
        # A flake is listed from any run (FR-2), whether or not the batch then lands; a landed
        # batch's run is read again as a run on main's tree, counting nothing twice.
        await known_failing.record_run(run_id)
    return BatchChecks(state=state, results=results, run_id=run_id, error=error, unjudged=unjudged)


async def _batch_took_slot(batch_id: str) -> None:
    """Record when *batch_id*'s checks first held a check slot (FR-7); a later run keeps it."""
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        if batch is not None and batch.slot_at is None:
            batch.slot_at = _now()
            await session.commit()


async def _batch_checks_ran(batch_id: str, runs: int) -> None:
    """Count *runs* more check runs on *batch_id* and move its checks' end to now (FR-7): first
    runs, confirmation re-runs, probes and the re-runs of a disturbed or unreproduced failure."""
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        if batch is None:
            return
        batch.check_runs = (batch.check_runs or 0) + runs
        batch.checks_ended_at = _now()
        await session.commit()


async def _record_history(
    project_id: str,
    run_id: str,
    merged: str,
    check: Dict[str, Any],
    outcomes: Optional[check_history.Outcomes],
    result: Dict[str, Any],
) -> None:
    """Every test the batch's run of *check* names, flips included (`check_history`, FR-5)."""
    await check_history.record(
        project_id=project_id,
        check_run_id=run_id,
        phase=check_history.PHASE_LANDING,
        commit_sha=merged,
        check_name=check["name"],
        taken=outcomes,
        result=result,
    )


async def _record_run(
    run_id: str,
    results: List[Dict[str, Any]],
    *,
    state: Optional[str] = None,
    error: str = "",
    ended_by: Optional[str] = None,
) -> None:
    async with async_session_factory() as session:
        run = await session.get(TaskCheckRun, run_id)
        if run is None:
            return
        run.results = list(results)
        if state is not None:
            run.state, run.error, run.ended_at = state, error, _now()
            if ended_by is not None:
                run.ended_by = ended_by
        await session.commit()


#: A batch's `error` begins with this where its checks ran out of time and judged nothing.
UNJUDGED_TIMEOUT = "unjudged timeout:"
#: A batch's `error` begins with this where a check's command could not start, naming each.
COULD_NOT_RUN_PREFIX = "could not run:"


class _ProbeCouldNotRunError(Exception):
    """A narrowing probe whose command could not start: the narrowing stops, blaming nobody."""

    def __init__(self, result: Dict[str, Any]) -> None:
        super().__init__(str(result.get("name")))
        self.result = result


def _close_check_run(run: Optional[TaskCheckRun], batch: LandingBatch) -> None:
    """End *run* if it is still `running`, with what its *batch* recorded: `passed` where the batch
    landed, else `error` with the batch's reason. A run left `running` inflates the build's check
    seconds for good."""
    if run is None or run.state != "running":
        return
    if batch.state == "landed":
        run.state, run.error = "passed", ""
    else:
        run.state, run.error = "error", batch.error or f"the batch ended {batch.state}"
    run.ended_at = _now()


async def _close_batch_run(session: AsyncSession, batch: Optional[LandingBatch]) -> None:
    if batch is not None and batch.check_run_id and batch.state not in ("checking", "landing"):
        _close_check_run(await session.get(TaskCheckRun, batch.check_run_id), batch)


async def _previous_batch_unjudged(batch_id: str, project_id: str, task_ids: List[str]) -> bool:
    """Whether the batch before *batch_id* over the same work also ended unjudged on a timeout."""
    async with async_session_factory() as session:
        previous = (
            (
                await session.execute(
                    select(LandingBatch)
                    .where(LandingBatch.project_id == project_id, LandingBatch.id != batch_id)
                    .order_by(LandingBatch.created_at.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
    return (
        previous is not None
        and (previous.error or "").startswith(UNJUDGED_TIMEOUT)
        and list(previous.task_ids or []) == list(task_ids)
    )


async def _decide(
    root: Path,
    main_branch: str,
    project_id: str,
    batch_id: str,
    base: str,
    tasks: List[str],
    prefixes: List[str],
    landings: List[TaskLanding],
    checks: List[Dict[str, Any]],
    outcome: BatchChecks,
    chain: Chain,
    unreproduced: Sequence[Dict[str, Any]] = (),
    disturbed: Sequence[Dict[str, Any]] = (),
) -> bool:
    """What a batch's checks decide. Never held for the operator
    (`failures-already-known-are-on-a-list-not-re-argued`, FR-9): a batch whose only failures are on
    the known-failing list lands past them; one with a failure of its own, or whose check ran out of
    time naming no failing test twice in a row, is narrowed to the task whose part first fails or
    times out, which goes back to its author where its prefix is shown to fail and the one before
    it to pass (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-1).

    *unreproduced*: this is the run again of a batch whose failure reproduced on no prefix (FR-3),
    the failures it found then; a batch that now lands records them as why it landed past them.

    A failure of the batch's own naming at least its check's disturbed threshold of tests in files
    no task of the batch changed is the machine's, not a change's: the batch's checks run once more,
    on a quiet Hub, and are decided again with *disturbed* carried (FR-4). Only once: what that run
    fails is narrowed, so nobody is sent back unless a prefix reproduces it (FR-1).

    A batch in which any check could not run does not land, is not narrowed and sends nobody back:
    its landings are queued again in their places, still approved, for the next batch
    (`a-check-that-cannot-run-says-so-and-is-never-silently-excused`, FR-6, FR-11, D6)."""
    if project_checks.could_not_run_results(outcome.results):
        await _requeue([landing.id for landing in landings])
        await _end_batch(
            batch_id,
            "failed",
            error=(
                f"{COULD_NOT_RUN_PREFIX} {project_checks.could_not_run_summary(outcome.results)}; "
                "the batch's work was not checked, so it did not land and waits for the next batch"
            ),
        )
        return False
    if outcome.unjudged:
        # Nobody's failure yet: queued again once, as a run that judged nothing (AW-39); a second
        # in a row is narrowed like a failure (FR-9), as is the run again of a failure no prefix
        # reproduced (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-3).
        if not unreproduced and not await _previous_batch_unjudged(batch_id, project_id, tasks):
            await _requeue([landing.id for landing in landings])
            await _end_batch(batch_id, "failed", error=outcome.error)
            return False
        timed = next(r for r in outcome.results if project_checks.unjudged_timeout(r))
        return await _narrow(
            root,
            main_branch,
            project_id,
            batch_id,
            base,
            tasks,
            prefixes,
            landings,
            checks,
            outcome,
            timed,
            chain,
            timed_out=True,
            unreproduced=unreproduced,
            disturbed=disturbed,
        )
    if outcome.state == "error":
        await _requeue([landing.id for landing in landings])
        await _end_batch(batch_id, "failed", error=outcome.error)
        return False  # the Hub could not produce a result: tried again at the next kick
    own = [r for r in outcome.results if project_checks.counts_against(r)]
    if not own:
        # Passed, or failed only where the list says the failure is not the work's: it lands, and
        # the entries it went past stay on the batch's results for its landings to name (FR-10).
        # A disturbed run, run again, and a failure no prefix reproduced: each says why it was held
        # against no task (FR-3, FR-4, FR-6); an unreproduced one is listed flaky.
        reasons = [_disturbed_reason(batch_id, item) for item in disturbed]
        if unreproduced:
            listed = await _list_as_flaky(unreproduced)
            reasons.append(_unreproduced_reason(batch_id, unreproduced, listed, passed=True))
        override = (" ".join(reasons), OVERRIDE_BY_HUB) if reasons else None
        await _land_batch(
            root, main_branch, batch_id, base, landings, prefixes, len(prefixes), chain, override
        )
        return True  # whether it landed or was queued again, the loop looks at the queue next
    if not disturbed:
        found = await _disturbance(root, base, prefixes[-1], checks, own, outcome.run_id)
        if found is not None:
            return await _run_disturbed_again(
                root,
                main_branch,
                project_id,
                batch_id,
                base,
                tasks,
                prefixes,
                landings,
                checks,
                chain,
                found,
                unreproduced,
            )
    return await _narrow(
        root,
        main_branch,
        project_id,
        batch_id,
        base,
        tasks,
        prefixes,
        landings,
        checks,
        outcome,
        own[0],
        chain,
        unreproduced=unreproduced,
        disturbed=disturbed,
    )


async def _disturbance(
    root: Path,
    base: str,
    merged: str,
    checks: List[Dict[str, Any]],
    own: Sequence[Dict[str, Any]],
    run_id: str,
) -> Optional[Dict[str, Any]]:
    """Whether the batch's own failures *own* make its run disturbed
    (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-4): a check whose
    confirmed failing tests include at least its disturbed threshold in files none of the batch's
    tasks changed. A test whose report gives no file counts as changed (`touched_tests`), so a run
    is never judged disturbed on a guess. `None` where no check is."""
    changed = await blocking.run(project_checks.changed_paths, root, base, merged)
    by_name = {check["name"]: check for check in checks}
    for result in own:
        check = by_name.get(str(result.get("name") or ""))
        if check is None:
            continue
        ids = [str(t) for t in dict.fromkeys(_failing_ids(result)) if t]
        touched = set(project_checks.touched_tests(ids, changed, result.get("test_files")))
        untouched = [t for t in ids if t not in touched]
        threshold = project_checks.disturbed_threshold(check)
        if len(untouched) >= threshold:
            return {
                "disturbed": True,
                "check": check["name"],
                "tests": untouched,
                "failed": len(ids),
                "threshold": threshold,
                "run_id": run_id,
            }
    return None


async def _run_disturbed_again(
    root: Path,
    main_branch: str,
    project_id: str,
    batch_id: str,
    base: str,
    tasks: List[str],
    prefixes: List[str],
    landings: List[TaskLanding],
    checks: List[Dict[str, Any]],
    chain: Chain,
    found: Dict[str, Any],
    unreproduced: Sequence[Dict[str, Any]],
) -> bool:
    """A disturbed run is blamed on nobody yet (FR-4): the batch's checks run once more, holding
    every check slot once no other check run holds one, and that run is decided with *found*
    carried. The run again is recorded on the batch's narrowing log, beside the probes."""
    logger.info(
        "batch %s: %s failed %d tests in files no task of it changed (threshold %d); its checks "
        "run once more on a quiet Hub",
        batch_id,
        found["check"],
        len(found["tests"]),
        found["threshold"],
    )
    again = await run_batch_checks(
        root, project_id, batch_id, base, prefixes[-1], checks, landings, quiet=True
    )
    found = {**found, "rerun_run_id": again.run_id, "rerun_state": again.state}
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        batch.narrowing = [*(batch.narrowing or []), found]
        await session.commit()
    return await _decide(
        root,
        main_branch,
        project_id,
        batch_id,
        base,
        tasks,
        prefixes,
        landings,
        checks,
        again,
        chain,
        unreproduced=unreproduced,
        disturbed=[found],
    )


def _disturbed_reason(batch_id: str, found: Dict[str, Any]) -> str:
    """What a batch's landing says when it landed past a disturbed run (FR-4, FR-6)."""
    return (
        f"Landed past a disturbed run: in landing batch {batch_id}, `{found.get('check')}` failed "
        f"{len(found.get('tests') or [])} tests in files no task of the batch changed "
        f"({', '.join(found.get('tests') or [])}; check run {found.get('run_id')}), at least its "
        f"threshold of {found.get('threshold')}, so its checks ran once more on a quiet Hub (check "
        f"run {found.get('rerun_run_id')}) and it was held against no task."
    )


async def land_held_batch(batch_id: str, reason: str) -> bool:
    """The operator lands a held batch with one reason for all of it. `False` where the batch is
    not held or main moved (its tasks are queued again). No batch is held since the known-failing
    list (FR-9), and one held before it is queued again at startup, so this answers `False`; it
    goes with its route and the landing drawer's button (task `ui`)."""
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        if batch is None or batch.state != "held" or not batch.prefixes:
            return False
        landings = list(
            (
                await session.execute(
                    select(TaskLanding).where(
                        TaskLanding.batch_id == batch_id, TaskLanding.state == HELD
                    )
                )
            ).scalars()
        )
        project = await session.get(Project, batch.project_id)
        from . import project_workspace

        root = (await project_workspace.resolve_project_workspace(session, batch.project_id)).root
        await session.commit()
        project_id, base, prefixes = batch.project_id, batch.base_sha, list(batch.prefixes)
        main_branch = project.main_branch if project is not None else None
        order = {task_id: n for n, task_id in enumerate(batch.task_ids or [])}
        landings.sort(key=lambda landing: order.get(landing.task_id, 0))
    if not main_branch or not landings:
        return False
    async with async_session_factory() as session:
        for landing in landings:
            row = await session.get(TaskLanding, landing.id)
            row.state = CHECKING
        await session.commit()
    try:
        async with _lock(project_id):
            return await _land_batch(
                root,
                main_branch,
                batch_id,
                base,
                landings,
                prefixes,
                len(prefixes),
                Chain(),
                (reason, OVERRIDE_BY_OPERATOR),
            )
    finally:
        # Landed or requeued because main moved: either way the queue looks again now, not at the
        # next unrelated approval or restart (F1126a).
        kick(project_id)


async def _land_batch(
    root: Path,
    main_branch: str,
    batch_id: str,
    base: str,
    landings: Sequence[TaskLanding],
    prefixes: Sequence[str],
    upto: int,
    chain: Chain,
    override: Optional[Tuple[str, str]],
) -> bool:
    """Fast-forward main from *base* to `prefixes[upto - 1]` -- the checked commit -- and record
    the first *upto* landings landed. Main no longer at *base*: the batch is superseded and its
    tasks queued again, to be built on the new tip. `True` only where main moved and the landings
    were recorded; a task no longer approved (sent back while the batch was checked) takes the batch
    back to the queue, built again without it."""
    ti = task_integration

    landing_set = list(landings)[:upto]
    target = prefixes[upto - 1]
    if len(await _drop_unapproved(landing_set)) != len(landing_set):
        await _requeue([landing.id for landing in landings])
        await _end_batch(
            batch_id, "superseded", error="a task in the batch is no longer approved: built again"
        )
        return False
    async with async_session_factory() as session:
        project_id = (await session.get(LandingBatch, batch_id)).project_id
        hub_written = await _hub_written(session, project_id)
        await session.commit()

    def _obstacle_or_tip() -> Tuple[Optional[str], Optional[str]]:
        return (
            ti.checkout_obstacle(root, main_branch, hub_written),
            project_checks.main_tip(root, main_branch),
        )

    # Where main is kept in sync, *base* is the remote's main the batch was built on, and the lease
    # of the push below is what refuses it if that moved (FR-2, FR-3); the local main may be
    # anywhere meanwhile.
    remote = await _sync_remote(project_id, root)
    obstacle, tip = await blocking.run(_obstacle_or_tip)
    if remote is None and tip != base:
        await _requeue([landing.id for landing in landings])
        await _end_batch(
            batch_id,
            "superseded",
            error=f"the main branch moved from {base[:12]} to {(tip or '?')[:12]} before it landed",
        )
        return False
    if obstacle is not None:
        await _not_landed(batch_id, landing_set, main_branch, obstacle)
        await _requeue([landing.id for landing in list(landings)[upto:]])
        return False
    # Recorded as landing before main moves, so a restart in between finds it (`reconcile`). In the
    # same transaction the prefixes are cut to what lands and the landings beyond them go back to
    # the queue, so a restart never finds a batch whose landings and prefixes disagree.
    async with async_session_factory() as session:
        rows = [await session.get(TaskLanding, landing.id) for landing in landing_set]
        tasks = [await session.get(Task, landing.task_id) for landing in landing_set]
        if any(
            row is None or row.state != CHECKING or task is None or task.status != "approved"
            for row, task in zip(rows, tasks, strict=True)
        ):
            await session.rollback()
            await _requeue([landing.id for landing in landings])
            await _end_batch(
                batch_id,
                "superseded",
                error="a task in the batch is no longer approved: built again",
            )
            return False
        batch = await session.get(LandingBatch, batch_id)
        batch.state, batch.merged_sha = "landing", target
        batch.prefixes = list(prefixes)[:upto]
        if override is not None:
            batch.override_reason, batch.override_by = override
        for row in rows:
            row.state = LANDING
        for landing in list(landings)[upto:]:
            rest = await session.get(TaskLanding, landing.id)
            if rest is not None and rest.state in (CHECKING, HELD):
                rest.state, rest.batch_id = QUEUED, None
        await session.commit()
        # The surfaces show Landing from here until the merge ends; without this they keep
        # showing Landing checks for the whole fast-forward.
        await _announce(session, [landing.id for landing in landing_set])
    if remote is not None:
        return await _push_and_land(
            root, main_branch, remote, project_id, batch_id, base, landing_set, prefixes[:upto]
        )

    def _fast_forward():
        moved = project_checks._git(root, "merge", "--ff-only", "-q", target)
        if moved.returncode == 0:
            # The main watch must not read these merge commits as someone else's before the
            # integration records commit (B2).
            from . import main_watch

            for sha in _first_parent_commits(root, base, target):
                main_watch.note_own_merge(sha)
        return moved

    result = await blocking.run_serialized(_fast_forward)
    if result.returncode != 0:
        why = (result.stderr or result.stdout).strip()[:2000] or "the fast-forward failed"
        now = await blocking.run(project_checks.main_tip, root, main_branch)
        if now != base:
            await _requeue([landing.id for landing in landings])
            await _end_batch(batch_id, "superseded", error=why)
            return False
        await _not_landed(batch_id, landing_set, main_branch, why, outcome=ti.FAILED)
        return False
    await _record_landed(root, main_branch, batch_id, base, list(prefixes)[:upto], landing_set)
    return True


# --- pushing before landing (`local-and-github-main-stay-in-sync`) -------------------------------


async def _syncs(project_id: str) -> bool:
    """Whether *project_id*'s main is kept in sync with a remote (`main_sync.enabled`): the setting
    on, a main branch and a remote. Never raises; reads git's remote list only."""
    from . import main_sync

    try:
        return await main_sync.enabled(project_id)
    except Exception:  # noqa: BLE001 -- unknown: landed as before
        logger.warning("could not tell whether %s syncs its main", project_id, exc_info=True)
        return False


async def _sync_remote(project_id: str, root: Path) -> Optional[str]:
    """The remote a landing of *project_id* pushes to before it lands, or None where it does not."""
    from . import main_sync

    if not await _syncs(project_id):
        return None
    return await blocking.run(main_sync.project_remote, root)


async def _sync(project_id: str, why: str) -> None:
    from . import main_sync

    await main_sync.sync(project_id, why)


async def _batch_base(project_id: str, root: Path, main_branch: str) -> Optional[str]:
    """What a batch is built on: the local main's tip, or, where main is kept in sync, the remote's
    main as a sync run now fetched it (FR-1). The sync brings the remote's moves in and sends the
    operator's commits out first, so the two are usually one commit; where they could not be made
    equal the remote's wins. The local tip where the remote has no main yet."""
    from . import main_sync

    remote = await _sync_remote(project_id, root)
    if remote is not None:
        await main_sync.sync(project_id, "a landing batch is starting")
        tip = await blocking.run(main_sync._sha, root, f"refs/remotes/{remote}/{main_branch}")
        if tip is not None:
            return tip
    return await blocking.run(project_checks.main_tip, root, main_branch)


#: The push step's answer where the remote took the commit; otherwise `main_sync.classify`'s kind.
PUSHED = "pushed"


@dataclass
class _Pushed:
    kind: str
    said: str = ""
    #: The local main was set to the pushed commit.
    local_moved: bool = False


def _push_checked(root: Path, remote: str, branch: str, base: str, target: str) -> _Pushed:
    """The one step of a synced landing inside the serialized git lane (D2): fetch the remote's
    main, compare it with *base*, push *target* with a lease naming *base*, and only then set the
    local main to *target* (D4). Never forces past the lease; a remote whose main moved is a
    `LEASE` refusal without a push. The local main is left alone where it holds commits *target*
    does not (the operator's, committed while the batch was checked): the sync merges those."""
    from . import main_sync as ms
    from . import main_watch

    tracking = f"refs/remotes/{remote}/{branch}"
    fetched = ms._net(root, "fetch", "-q", remote, f"+refs/heads/{branch}:{tracking}")
    if fetched.returncode != 0:
        said = ms._said(fetched, "git fetch failed")
        if "couldn't find remote ref" not in said.lower():
            kind = ms.classify(said)
            return _Pushed(kind if kind == ms.CREDENTIALS else ms.UNREACHABLE, said)
        ms._git(root, "update-ref", "-d", tracking)
    remote_tip = ms._sha(root, tracking)
    if remote_tip is not None and remote_tip != base:
        return _Pushed(
            ms.LEASE,
            f"{remote}'s {branch} moved from {base[:12]} to {remote_tip[:12]} after the batch was "
            "built on it",
        )
    pushed = ms._push(root, remote, branch, target, remote_tip)
    if pushed.returncode != 0:
        said = ms._said(pushed, "git push failed")
        return _Pushed(ms.classify(said), said)
    ms._git(root, "update-ref", tracking, target)
    local = ms._sha(root, f"refs/heads/{branch}")
    if local == target:
        return _Pushed(PUSHED, local_moved=True)
    if local is not None and not ms._contains(root, local, target):
        return _Pushed(PUSHED, f"the local {branch} holds commits the landed one does not")
    for sha in _first_parent_commits(root, local or base, target):
        main_watch.note_own_merge(sha)
    failed = ms._move_local(root, branch, local, target)
    if failed is not None:
        return _Pushed(PUSHED, ms._said(failed, "git could not move the local main"))
    return _Pushed(PUSHED, local_moved=True)


async def _push_and_land(
    root: Path,
    main_branch: str,
    remote: str,
    project_id: str,
    batch_id: str,
    base: str,
    landing_set: Sequence[TaskLanding],
    prefixes: Sequence[str],
) -> bool:
    """Push a checked batch (its landings already `landing`) and record it landed only once the
    remote holds it (FR-2). A lease refusal builds it again on the new tip, to be checked again
    (FR-3), at most `main_sync.LEASE_ATTEMPTS` times in a row; any other refusal leaves it waiting
    as `awaiting_push`, its tasks approved and sent back to nobody (FR-4, D6)."""
    from . import main_sync

    pushed = await blocking.run_serialized(
        _push_checked, root, remote, main_branch, base, prefixes[-1]
    )
    if pushed.kind == PUSHED:
        await _record_landed(root, main_branch, batch_id, base, list(prefixes), landing_set)
        if pushed.local_moved:
            with contextlib.suppress(Exception):
                await main_sync.current(project_id)  # the project's sync state reads the new tips
        else:
            logger.info("batch %s pushed; %s, so the sync merges them", batch_id, pushed.said)
            await _sync(project_id, "a landing was pushed past the local main")
        return True
    kind, said = pushed.kind, pushed.said
    ids = [landing.id for landing in landing_set]
    if kind == main_sync.LEASE:
        refusals = 1 + await _lease_refusals(project_id, batch_id, [r.task_id for r in landing_set])
        if refusals < main_sync.LEASE_ATTEMPTS:
            await _requeue(ids)
            await _end_batch(batch_id, "superseded", error=f"{LEASE_REFUSED} {said}: built again")
            return False
        kind = REMOTE_KEEPS_MOVING
        said = f"its push was refused by the lease {refusals} times in a row; last: {said}"
    await _await_push(project_id, batch_id, ids, kind, said)
    return False


async def _lease_refusals(project_id: str, batch_id: str, task_ids: Sequence[str]) -> int:
    """How many of the project's latest batches before *batch_id*, in a row, sharing a task with
    it, were superseded by a lease refusal (D4's bound)."""
    async with async_session_factory() as session:
        rows = (
            await session.execute(
                select(LandingBatch)
                .where(LandingBatch.project_id == project_id, LandingBatch.id != batch_id)
                .order_by(LandingBatch.created_at.desc(), LandingBatch.id.desc())
                .limit(20)
            )
        ).scalars()
        count = 0
        for row in rows:
            if (
                row.state != "superseded"
                or not (row.error or "").startswith(LEASE_REFUSED)
                or not set(row.task_ids or []) & set(task_ids)
            ):
                break
            count += 1
    return count


_PUSH_WORDS = {
    "unreachable": "the remote cannot be reached; tried again at every timed sync",
    "credentials": "the remote refused the credentials; tried again at every timed sync",
    "protected": "the remote's main does not accept direct pushes (it is protected); it waits "
    "for Sync now or the main sync setting",
    "rejected": "the remote rejected the push; it waits for Sync now or the main sync setting",
    REMOTE_KEEPS_MOVING: "the remote's main kept moving while it was built and checked; built "
    "again at the next timed sync",
}


async def _await_push(
    project_id: str, batch_id: str, landing_ids: Sequence[str], kind: str, said: str
) -> None:
    """The batch and its landings wait as `awaiting_push`, with *kind* and git's words *said* as
    their reason, on the build (its landings) and on the project (its main sync state)."""
    from . import main_sync

    kind = kind if kind in PUSH_REASONS else "rejected"
    reason = f"{kind}: not landed: {_PUSH_WORDS[kind]}. git said: {said}"
    async with async_session_factory() as session:
        for landing_id in landing_ids:
            row = await session.get(TaskLanding, landing_id)
            if row is not None and row.state in (CHECKING, LANDING, AWAITING_PUSH):
                row.state, row.reason = AWAITING_PUSH, reason
        batch = await session.get(LandingBatch, batch_id)
        if batch is not None:
            batch.state, batch.error = AWAITING_PUSH, reason
            await _close_batch_run(session, batch)
        await session.commit()
        await _announce(session, list(landing_ids))
    logger.info("batch %s of %s waits to be pushed: %s", batch_id, project_id, reason)
    if kind in main_sync.STATES:
        try:
            state = await main_sync.current(project_id)
            if state is not None and state.state not in (kind, main_sync.SPLIT):
                state.state, state.reason = kind, f"landing batch {batch_id}: {reason}"
                await main_sync._record(project_id, state, synced=False)
        except Exception:  # noqa: BLE001 -- the landings say it already
            logger.warning("could not show the waiting push of %s", batch_id, exc_info=True)


def _push_kind(batch: LandingBatch) -> str:
    return (batch.error or "").split(":", 1)[0]


async def retry_awaiting_push(
    project_ids: Optional[Iterable[str]] = None, *, every_reason: bool = False
) -> int:
    """Try again the batches waiting to be pushed: those whose reason heals (`PUSH_RETRIED`) at the
    timed sync, and with *every_reason* (Sync now) every one (D6). A project no longer syncing
    builds them again, to land on its local main as before. Never waits for a batch being checked:
    its project is tried at the next sync. How many were tried."""
    only = set(project_ids) if project_ids is not None else None
    async with async_session_factory() as session:
        waiting = [
            (row.id, row.project_id, _push_kind(row))
            for row in (
                await session.execute(
                    select(LandingBatch)
                    .where(LandingBatch.state == AWAITING_PUSH)
                    .order_by(LandingBatch.created_at, LandingBatch.id)
                )
            ).scalars()
            if only is None or row.project_id in only
        ]
    tried = 0
    for batch_id, project_id, kind in waiting:
        lock = _lock(project_id)
        if lock.locked():
            continue
        synced = await _syncs(project_id)
        if synced and not every_reason and kind not in PUSH_RETRIED:
            continue
        try:
            async with lock:
                await _retry_push(batch_id, project_id, kind, synced)
            tried += 1
        except Exception:  # noqa: BLE001 -- still waiting; the next sync tries again
            logger.warning("could not retry the push of batch %s", batch_id, exc_info=True)
        kick(project_id)
    return tried


async def _retry_push(batch_id: str, project_id: str, kind: str, synced: bool) -> None:
    from . import project_workspace

    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        if batch is None or batch.state != AWAITING_PUSH:
            return
        base, prefixes = batch.base_sha, list(batch.prefixes or [])
        order = list(batch.task_ids or [])
        rank = {task_id: n for n, task_id in enumerate(order)}
        landings = sorted(
            (
                await session.execute(
                    select(TaskLanding).where(
                        TaskLanding.batch_id == batch_id, TaskLanding.state == AWAITING_PUSH
                    )
                )
            ).scalars(),
            key=lambda landing: rank.get(landing.task_id, 0),
        )
        project = await session.get(Project, project_id)
        main_branch = project.main_branch if project is not None else None
        try:
            root: Optional[Path] = (
                await project_workspace.resolve_project_workspace(session, project_id)
            ).root
        except Exception:  # noqa: BLE001
            root = None
        await session.commit()
    # Every landing the prefixes cover still waits, in the batch's order: what was checked.
    whole = (
        len(landings) == len(prefixes) and [r.task_id for r in landings] == order[: len(landings)]
    )
    approved = await _drop_unapproved(list(landings)) if landings else []
    remote = await _sync_remote(project_id, root) if synced and root is not None else None
    if (
        remote is None
        or kind == REMOTE_KEEPS_MOVING
        or not main_branch
        or not whole
        or len(approved) != len(landings)
    ):
        # Built again on the main as it is now, and checked again: a remote that kept moving (once
        # per timed sync, so the lease's bound holds), a project that stopped syncing, or a batch
        # one of whose tasks left it.
        await _requeue([landing.id for landing in approved])
        error = (
            f"{LEASE_REFUSED} built again at the timed sync"
            if remote is not None and kind == REMOTE_KEEPS_MOVING
            else "built again: it waited to be pushed, and what it would push has changed"
        )
        await _end_batch(batch_id, "superseded", error=error)
        return
    if root is None:
        return
    ids = [landing.id for landing in landings]
    async with async_session_factory() as session:
        for landing_id in ids:
            row = await session.get(TaskLanding, landing_id)
            if row is not None:
                row.state = LANDING
        batch = await session.get(LandingBatch, batch_id)
        if batch is not None:
            batch.state = "landing"
        await session.commit()
        await _announce(session, ids)
    await _push_and_land(root, main_branch, remote, project_id, batch_id, base, landings, prefixes)


def _first_parent_commits(root: Path, old: str, new: str) -> List[str]:
    """The merge commits a batch made between *old* and *new*, oldest first."""
    listed = project_checks._git(root, "rev-list", "--first-parent", "--reverse", f"{old}..{new}")
    return [line for line in (listed.stdout or "").split() if line]


async def _record_landed(
    root: Path,
    main_branch: str,
    batch_id: str,
    base: str,
    prefixes: Sequence[str],
    landings: Sequence[TaskLanding],
) -> None:
    """One short transaction: the batch landed, and one merged integration record per target for
    each landed task, with the commits that rode along."""
    ti = task_integration
    from .task_transition_service import _redrain_after_commit

    previous = [base, *prefixes[:-1]]
    made: Dict[str, List[str]] = {}

    def _riding() -> Dict[str, Tuple[List[str], bool]]:
        out: Dict[str, Tuple[List[str], bool]] = {}
        for landing, before, prefix in zip(landings, previous, prefixes, strict=True):
            made[landing.id] = _first_parent_commits(root, before, prefix)
            for sha in target_shas(landing):
                listed = project_checks._git(root, "rev-list", "--reverse", f"{before}..{sha}")
                commits = [line for line in listed.stdout.split() if line and line != sha]
                already = (
                    project_checks._git(root, "merge-base", "--is-ancestor", sha, before).returncode
                    == 0
                )
                out[f"{landing.id}:{sha}"] = (commits, already)
        return out

    riding = await blocking.run(_riding)
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        override = batch.override_reason
        project_id = batch.project_id
        for landing, prefix in zip(landings, prefixes, strict=True):
            row = await session.get(TaskLanding, landing.id)
            task = await session.get(Task, landing.task_id)
            if row is None or task is None or row.state == LANDED:
                continue
            merges = list(made.get(row.id, []))
            for entry in row.targets or []:
                sha = entry.get("commit_sha")
                commits, already = riding.get(f"{row.id}:{sha}", ([], False))
                # One merge commit per target that was not already in main, in order: the record
                # carries it so the main watch knows this move was the Hub's own (B2).
                merge_commit = merges.pop(0) if merges and not already else None
                result = ti.IntegrationResult(
                    outcome=ti.SKIPPED if already else ti.MERGED,
                    reason=(
                        ti.ALREADY_INTEGRATED.format(commit=(sha or "")[:12], target=main_branch)
                        if already
                        else ""
                    ),
                    commit_sha=sha,
                    source_branch=entry.get("branch"),
                    target_branch=main_branch,
                    rode_along=[] if already else commits,
                    merged_sha=merge_commit,
                )
                _record(session, task, result, row, batch_id=batch_id, override_reason=override)
            row.state, row.landed_sha, row.ended_at, row.reason = LANDED, prefix, _now(), ""
            row.override_reason = row.override_reason or override
            row.override_by = row.override_by or batch.override_by
        batch.state, batch.ended_at = "landed", _now()
        await _close_batch_run(session, batch)
        _redrain_after_commit(session, project_id)
        check_run_id = batch.check_run_id
        await session.commit()
        await _announce(session, [landing.id for landing in landings])
        await _offer_slices_landed(session, landings)
        run = await session.get(TaskCheckRun, check_run_id) if check_run_id else None
        ran_on_landed = run is not None and bool(prefixes) and run.merged_sha == prefixes[-1]
    await _refresh_reachability(project_id, root)
    # Each landed task's work, as the commit that put it on main, brought into the running tasks
    # that changed the same files (`parallel-tasks-see-what-their-siblings-changed`, FR-7, D6).
    from . import sibling_awareness

    sibling_awareness.schedule_bring_in_landed(
        project_id,
        main_branch,
        [
            (landing.task_id, before, prefix)
            for landing, before, prefix in zip(landings, previous, prefixes, strict=True)
        ],
    )
    if ran_on_landed:
        # Main is now exactly the tree this run checked: a run on main's tree (`failures-already-
        # known-are-on-a-list-not-re-argued`, FR-3, FR-4). Not where the batch was narrowed, whose
        # run checked more than landed.
        from . import known_failing

        await known_failing.record_run(check_run_id, on_main=prefixes[-1])


async def _offer_slices_landed(session: AsyncSession, landings: Sequence[TaskLanding]) -> None:
    """A landing can make a slice Built and so offer the slices that wait on it: tell the operator
    (`slice_drafting`). Never raises; a landing is not undone for it."""
    from .slice_drafting import notify_for_document

    try:
        document_ids = {
            document_id
            for landing in landings
            if (
                document_id := await session.scalar(
                    select(Task.spec_document_id).where(Task.id == landing.task_id)
                )
            )
        }
        for document_id in document_ids:
            await notify_for_document(session, document_id)
        await session.commit()
    except Exception:  # noqa: BLE001 -- the landing already happened
        logger.warning("could not offer slices after a landing", exc_info=True)


async def _not_landed(
    batch_id: str,
    landings: Sequence[TaskLanding],
    main_branch: str,
    reason: str,
    *,
    outcome: str = task_integration.SKIPPED,
) -> None:
    """The batch could not move main (a dirty checkout, one parked elsewhere, a failed merge): each
    task records why, as an integration skip, and a retry queues it again."""
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        for landing in landings:
            row = await session.get(TaskLanding, landing.id)
            task = await session.get(Task, landing.task_id)
            if row is None or task is None:
                continue
            for entry in row.targets or []:
                _record(
                    session,
                    task,
                    task_integration.IntegrationResult(
                        outcome=outcome,
                        reason=reason,
                        commit_sha=entry.get("commit_sha"),
                        source_branch=entry.get("branch"),
                        target_branch=main_branch,
                    ),
                    row,
                    batch_id=batch_id,
                )
            row.state, row.reason, row.ended_at = NOT_LANDED, reason, _now()
        if batch is not None:
            batch.state, batch.error, batch.ended_at = "failed", reason, _now()
            await _close_batch_run(session, batch)
        await session.commit()
        await _announce(session, [landing.id for landing in landings])


# --- narrowing a failing batch -------------------------------------------------------------------


def _failing_ids(result: Dict[str, Any]) -> List[str]:
    """The test ids a batch's own failure names: those that do not fail on main, else every
    confirmed one."""
    own = list(result.get("own_tests") or [])
    if own:
        return own
    return list(result.get("compared_tests") or result.get("failed_tests") or [])


async def _probe_ids(project_id: str, result: Dict[str, Any]) -> List[str]:
    """Every test the confirmed failure *result* named -- each the first run failed, and each its
    confirmation compared -- less those on the known-failing list for its check
    (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-2). Not only the ones
    that failed again: a probe of one test of seventeen proves nothing about the other sixteen."""
    from . import known_failing

    named = [
        str(t)
        for t in [*(result.get("failed_tests") or []), *(result.get("compared_tests") or [])]
        if t
    ]
    listed = {
        str(entry.get("test"))
        for entry in await known_failing.listed_for(project_id, str(result.get("name") or ""))
        if entry.get("test")
    }
    listed |= {str(t) for t in result.get("shared_tests") or []}
    return [t for t in dict.fromkeys(named) if t not in listed] or _failing_ids(result)


async def _narrow(
    root: Path,
    main_branch: str,
    project_id: str,
    batch_id: str,
    base: str,
    tasks: List[str],
    prefixes: List[str],
    landings: List[TaskLanding],
    checks: List[Dict[str, Any]],
    outcome: BatchChecks,
    failing: Dict[str, Any],
    chain: Chain,
    *,
    timed_out: bool = False,
    unreproduced: Sequence[Dict[str, Any]] = (),
    disturbed: Sequence[Dict[str, Any]] = (),
) -> bool:
    """Find the first task whose work, on the ones before it, makes the failing tests fail: binary
    search over the prefixes, running the check's re-run command with every failed test id (or
    the failing check where it has no re-run command or the ids are too long for one,
    `checks-report-which-tests-failed-in-any-language` FR-6). The task it finds goes back to its
    author only where its own prefix is probed and fails and the commit before it -- the previous
    prefix, or the batch's base for the first -- is probed and passes
    (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-1); the probes are
    its send-back's proof (FR-5). The ones before it land if they already passed on exactly their
    prefix, else they and the ones after it are queued again at the head. A failure no prefix
    reproduces is nobody's: the batch's checks run once more (`_unreproduced`, FR-3).

    *timed_out*: *failing* ran out of time naming no failing test, twice in a row. The check is run
    whole on each prefix, and a run that fails or times out counts as failing; the task found is
    sent back with the reason 'timed out' (`failures-already-known-are-on-a-list-not-re-argued`,
    FR-9)."""
    check = next(c for c in checks if c["name"] == failing.get("name"))
    ids = await _probe_ids(project_id, failing)
    rerun = project_checks.rerun_check(check, ids)
    probe = rerun or check
    owner = f"batch-{batch_id}.narrow"
    log: List[Dict[str, Any]] = []
    probed: Dict[int, bool] = {}

    async def fails_at(k: int) -> bool:
        """Whether prefix *k* fails the probe; 0 is the batch's base. Each prefix is run once."""
        if k in probed:
            return probed[k]
        commit = prefixes[k - 1] if k else base
        path = await asyncio.to_thread(project_checks._checkout, root, owner, commit)
        try:
            async with project_checks.check_slot(landing=True):
                result = await asyncio.to_thread(project_checks.run_one, probe, path, owner)
        finally:
            await asyncio.to_thread(project_checks._remove_checkout, root, path)
            await _batch_checks_ran(batch_id, 1)
        if project_checks.could_not_run(result):
            # A probe that never started proves nothing about any prefix: no task is blamed on it
            # (`a-check-that-cannot-run-says-so-and-is-never-silently-excused`, FR-6).
            raise _ProbeCouldNotRunError(result)
        if (
            rerun
            and result.get("report") == project_checks.REPORT_READ
            and not (result.get("ran_tests") or result.get("failed_tests"))
        ):
            # Its report read and ran none of the ids: they are in no test file of this prefix
            # (a test the culprit adds), so it does not fail them, whatever the exit code.
            failing_here = False
        elif rerun:
            # Any one of them failing is the prefix failing (FR-2).
            failing_here = project_checks.reproduces_a_test_failure(result) or (
                project_checks.failed(result)
                and not project_checks.proves_the_tests_pass(result, ids)
            )
        else:
            failing_here = project_checks.failed(result)
        log.append(
            {
                "prefix": k,
                "task": tasks[k - 1] if k else None,
                "commit": commit,
                "command": probe["command"],
                "tests": ids if rerun else [],
                "exit_code": result.get("exit_code"),
                "timed_out": bool(result.get("timed_out")),
                "failed_tests": [str(t) for t in result.get("failed_tests") or [] if t],
                "failed": failing_here,
                "round": len(unreproduced) + 1,
            }
        )
        probed[k] = failing_here
        return failing_here

    lo, hi = 1, len(prefixes)
    try:
        while lo < hi:
            mid = (lo + hi) // 2
            if await fails_at(mid):
                hi = mid
            else:
                lo = mid + 1
        culprit = lo
        # Elimination is not evidence: the culprit's own prefix fails, and the commit before it
        # passes.
        proven = await fails_at(culprit) and not await fails_at(culprit - 1)
    except _ProbeCouldNotRunError as stopped:
        async with async_session_factory() as session:
            batch = await session.get(LandingBatch, batch_id)
            batch.narrowing = [*(batch.narrowing or []), *log]
            await session.commit()
        await _requeue([landing.id for landing in landings])
        await _end_batch(
            batch_id,
            "failed",
            error=(
                f"{COULD_NOT_RUN_PREFIX} {project_checks.could_not_run_summary([stopped.result])} "
                "while narrowing; nobody was blamed, and the batch's work waits for the next batch"
            ),
        )
        return False
    async with async_session_factory() as session:
        batch = await session.get(LandingBatch, batch_id)
        # Kept: an earlier round's probes (FR-3) and a disturbed run's run again (FR-4).
        batch.narrowing = [*(batch.narrowing or []), *log]
        await session.commit()
    if not proven:
        return await _unreproduced(
            root,
            main_branch,
            project_id,
            batch_id,
            base,
            tasks,
            prefixes,
            landings,
            checks,
            chain,
            [
                *unreproduced,
                {
                    "check": failing.get("name"),
                    "tests": ids,
                    "run_id": outcome.run_id,
                    "timed_out": timed_out,
                },
            ],
            disturbed,
        )
    proof = [next(step for step in log if step["prefix"] == k) for k in (culprit, culprit - 1)]
    before = tasks[: culprit - 1]
    if timed_out:
        report = _timeout_report(
            batch_id,
            outcome,
            {**failing, "timeout_seconds": check.get("timeout_seconds")},
            tasks[culprit - 1],
            before,
            proof,
        )
        reason = (
            f"timed out: the check `{failing.get('name')}` ran past its time limit on its work in "
            f"landing batch {batch_id}, twice in a row."
        )
    else:
        report = _failure_report(batch_id, outcome, failing, tasks[culprit - 1], before, proof)
        reason = f"The project's checks failed on its work in landing batch {batch_id}."
    await _send_back(
        landings[culprit - 1].id,
        batch_id,
        report,
        project_checks.send_back_class([failing]),
        reason,
        restart_author=True,
    )
    after = landings[culprit:]
    # A task after the culprit built on its work waits for it.
    dependents = await blocking.run(
        _dependents_of, root, base, [landings[culprit - 1]], list(after)
    )
    if dependents:
        by_task = {landing.task_id: landing.id for landing in after}
        await _hold_on({by_task[t]: w for t, w in dependents.items()})
    rest = [landing.id for landing in after if landing.task_id not in dependents]
    if culprit > 1 and await _passed_on(project_id, root, prefixes[culprit - 2], checks):
        await _end_batch(batch_id, "failed", error=f"{tasks[culprit - 1]} broke its checks")
        # The rest go back to the queue before main moves, so a restart in between finds no
        # landing that the cut prefixes do not cover.
        await _requeue(rest)
        await _land_batch(
            root,
            main_branch,
            batch_id,
            base,
            landings[: culprit - 1],
            prefixes,
            culprit - 1,
            chain,
            None,
        )
        return True
    await _requeue([landing.id for landing in landings[: culprit - 1]] + rest)
    await _end_batch(batch_id, "failed", error=f"{tasks[culprit - 1]} broke its checks")
    return True


#: Why a batch landed past a failure no prefix reproduced (FR-6), as its landing says it.
REPRODUCED_ON_NO_TASK = "reproduced on no task's work"


async def _unreproduced(
    root: Path,
    main_branch: str,
    project_id: str,
    batch_id: str,
    base: str,
    tasks: List[str],
    prefixes: List[str],
    landings: List[TaskLanding],
    checks: List[Dict[str, Any]],
    chain: Chain,
    found: List[Dict[str, Any]],
    disturbed: Sequence[Dict[str, Any]] = (),
) -> bool:
    """A failure that reproduced on no prefix belongs to no task: nobody is sent back
    (`a-landing-failure-is-blamed-on-a-task-only-when-it-reproduces-there`, FR-3). The first time,
    the batch's checks run once more on the whole batch and are decided again with *found*
    carried; the second time -- it failed again, and again on no prefix -- the batch lands, and
    both are recorded flaky. Never held: a batch held stops every task behind it."""
    if len(found) > 1:
        listed = await _list_as_flaky(found)
        await _land_batch(
            root,
            main_branch,
            batch_id,
            base,
            landings,
            prefixes,
            len(prefixes),
            chain,
            (
                " ".join(
                    [
                        *(_disturbed_reason(batch_id, item) for item in disturbed),
                        _unreproduced_reason(batch_id, found, listed, passed=False),
                    ]
                ),
                OVERRIDE_BY_HUB,
            ),
        )
        return True
    logger.info(
        "batch %s: the failure of %s reproduced on no prefix; its checks run once more",
        batch_id,
        found[-1].get("check"),
    )
    again = await run_batch_checks(root, project_id, batch_id, base, prefixes[-1], checks, landings)
    return await _decide(
        root,
        main_branch,
        project_id,
        batch_id,
        base,
        tasks,
        prefixes,
        landings,
        checks,
        again,
        chain,
        unreproduced=found,
        disturbed=disturbed,
    )


def _unreproduced_reason(
    batch_id: str, found: Sequence[Dict[str, Any]], listed: Sequence[str], *, passed: bool
) -> str:
    """What a batch's landing says when it landed past failures no prefix reproduced (FR-6).
    *listed*: which of their tests are on the known-failing list now; only those are said to be."""
    parts = []
    for item in found:
        what = ", ".join(item.get("tests") or []) or (
            "the whole check (it ran out of time)" if item.get("timed_out") else "the whole check"
        )
        parts.append(f"`{item.get('check')}` failed {what} (check run {item.get('run_id')})")
    then = (
        "passed when its checks ran once more"
        if passed
        else "failed again when its checks ran once more, and again on no task's prefix"
    )
    named = [str(t) for item in found for t in item.get("tests") or [] if t]
    unlisted = [t for t in dict.fromkeys(named) if t not in set(listed)]
    on_list = (
        f" On the known-failing list as flaky: {', '.join(dict.fromkeys(listed))}."
        if listed
        else ""
    )
    if unlisted:
        on_list += f" Not on the known-failing list: {', '.join(unlisted)}."
    return (
        f"Landed past a failure {REPRODUCED_ON_NO_TASK}: in landing batch {batch_id}, "
        + "; ".join(parts)
        + f", and no task's work reproduced it when probed on its own prefix. The batch {then}, "
        "so it was held against no task." + on_list
    )


async def _list_as_flaky(found: Sequence[Dict[str, Any]]) -> List[str]:
    """Each test in *found* recorded flaky on the run that failed it and read into the known-failing
    list, which lists a first flake and files its fix task at the second (FR-3). A whole check
    names no test, so nothing is listed for it. Returns the tests of *found* the list now holds,
    read back from it, so a landing never claims a listing that did not happen (FR-6)."""
    from . import known_failing

    listed: List[str] = []

    for item in found:
        tests = [str(t) for t in item.get("tests") or [] if t]
        run_id = item.get("run_id")
        if not tests or not run_id:
            continue
        async with async_session_factory() as session:
            run = await session.get(TaskCheckRun, run_id)
            if run is None:
                continue
            results = []
            for result in run.results or []:
                if isinstance(result, dict) and result.get("name") == item.get("check"):
                    flaked = [*(result.get("flaky_tests") or []), *tests]
                    result = {
                        **result,
                        "flaky_tests": list(dict.fromkeys(str(t) for t in flaked)),
                        "unreproduced": {"tests": tests, "reason": REPRODUCED_ON_NO_TASK},
                    }
                results.append(result)
            run.results = results
            project_id = run.project_id
            await session.commit()
        await known_failing.record_run(run_id)
        async with async_session_factory() as session:
            held = {
                (entry.check_name, entry.test)
                for entry in await known_failing.entries(session, project_id)
            }
        listed += [t for t in tests if (str(item.get("check")), t) in held]
    return listed


async def _passed_on(
    project_id: str, root: Path, commit: str, checks: List[Dict[str, Any]]
) -> bool:
    """Whether every configured check already passed on exactly *commit*'s tree."""
    tree = await blocking.run(project_checks.tree_of, root, commit)
    if not tree:
        return False
    async with async_session_factory() as session:
        passes = await project_checks.passes_on_tree(session, project_id, tree)
    return all(project_checks.check_digest(check) in passes for check in checks)


def _proof(proof: Sequence[Dict[str, Any]]) -> str:
    """The probes a send-back rests on, as its note states them (FR-5): on the culprit's prefix,
    then on the commit before it, each command with its exit code and the tests that failed."""
    lines = ["Proof:"]
    for step in proof:
        where = f"task {step['task']}'s prefix" if step.get("task") else "the batch's base (main)"
        failed = ", ".join(step.get("failed_tests") or []) or "none named"
        lines.append(
            f"- on {where} ({str(step.get('commit') or '')[:12]}): `{step.get('command')}` "
            f"{'failed' if step.get('failed') else 'passed'}, exit code {step.get('exit_code')}"
            + (", timed out" if step.get("timed_out") else "")
            + f"; failing tests: {failed}"
        )
    return "\n".join(lines)


def _failure_report(
    batch_id: str,
    outcome: BatchChecks,
    failing: Dict[str, Any],
    culprit: str,
    before: Sequence[str],
    proof: Sequence[Dict[str, Any]] = (),
) -> str:
    ids = _failing_ids(failing)
    on = (
        "landed on " + ", ".join(before) + " in the same batch"
        if before
        else "on the main branch alone"
    )
    output = str(failing.get("failure_excerpt") or failing.get("output_tail") or "").strip()
    return (
        f"Landing batch {batch_id} found that task {culprit}'s work, {on}, makes the project's "
        f"check `{failing.get('name')}` fail"
        + (f" ({', '.join(ids)})" if ids else "")
        + f" (check run {outcome.run_id}). It goes back to its author; the rest of the batch lands "
        "without it.\n\n"
        + (_proof(proof) + "\n\n" if proof else "")
        + output[-project_checks.OUTPUT_TAIL_CHARS :]
    )


def _timeout_report(
    batch_id: str,
    outcome: BatchChecks,
    failing: Dict[str, Any],
    culprit: str,
    before: Sequence[str],
    proof: Sequence[Dict[str, Any]] = (),
) -> str:
    on = (
        "landed on " + ", ".join(before) + " in the same batch"
        if before
        else "on the main branch alone"
    )
    output = str(failing.get("output_tail") or "").strip()
    return (
        f"Timed out: landing batch {batch_id}'s check `{failing.get('name')}` ran past its "
        f"{failing.get('timeout_seconds') or ''}s time limit twice in a row, naming no failing test "
        f"(check run {outcome.run_id}), and task {culprit}'s work, {on}, is the first it runs out "
        "of time on. It goes back to its author; the rest of the batch lands without it. A check "
        "that ran out of time on a loaded machine may pass when run again.\n\n"
        + (_proof(proof) + "\n\n" if proof else "")
        + output[-project_checks.OUTPUT_TAIL_CHARS :]
    )


async def _own_accepted_on_main(session, task_id: str) -> frozenset:
    """The commits *task_id*'s own accepted evidence names that are already on the main branch;
    empty when the project, its main branch or its workspace cannot be resolved (then every
    accepted piece of the task is held, which is the safe side of a send-back)."""
    from . import project_workspace
    from .requirement_evidence import own_accepted_commits_on_main

    task = await session.get(Task, task_id)
    project = await session.get(Project, task.project_id) if task is not None else None
    if task is None or project is None or not project.main_branch:
        return frozenset()
    try:
        root = (await project_workspace.resolve_project_workspace(session, task.project_id)).root
    except Exception:  # noqa: BLE001 -- unresolved: hold every accepted piece, the safe side
        return frozenset()
    return await own_accepted_commits_on_main(session, task, root, project.main_branch)


async def _send_back(
    landing_id: str,
    batch_id: str,
    report: str,
    reason_class: str,
    reason: str,
    *,
    restart_author: bool = False,
) -> bool:
    """The task goes back to its author (approved -> revision_needed, the operator's edge, origin
    `checks`, as slice L returns failed work), its landing recorded sent back with *report*, its
    history row with *reason_class* and the sentence *reason* (FR-8/FR-9). With *restart_author*
    (a failure proven on its work), the author's turn is asked for once this commits
    (`send_back_restart`, capped and left to a live build or flow there)."""
    from .run_task_binding import withdraw_review_entries_for
    from .sse import sse_manager
    from .task_transition_service import ORIGIN_CHECKS, TransitionRefusedError, apply_transition
    from .task_transitions import operator

    async with async_session_factory() as session:
        landing = await session.get(TaskLanding, landing_id)
        if landing is None:
            return False
        if landing.kind == "evidence":
            # Old queued evidence landings can name foreign commits. A failed attempt is not a
            # new verdict on work whose own branch has already landed (F1168).
            from . import project_workspace, requirement_evidence

            task = await session.get(Task, landing.task_id)
            project = await session.get(Project, landing.project_id)
            if task is not None and project is not None and project.main_branch:
                root = (await project_workspace.resolve_project_workspace(session, project.id)).root
                tip = await blocking.run(task_integration.task_branch_tip, root, task.id)
                landed = tip and await blocking.run(
                    requirement_evidence.is_reachable_from, root, tip, project.main_branch
                )
                if landed is True:
                    landing.state, landing.reason, landing.ended_at = NOT_LANDED, report, _now()
                    landing.batch_id = batch_id
                    await session.commit()
                    await _announce(session, [landing_id])
                    return False
        # Read before the first write, so no git runs under the write lock: the send-back holds the
        # task's accepted evidence, less what already landed
        # (`a-checks-send-back-returns-the-task-s-accepted-evidence`, FR-2).
        on_main = await _own_accepted_on_main(session, landing.task_id)
        landing.state, landing.reason, landing.ended_at = SENT_BACK, report, _now()
        landing.batch_id = batch_id
        claimed = await session.execute(
            update(Task)
            .where(Task.id == landing.task_id, Task.status == "approved")
            .values(updated=_now())
            .execution_options(synchronize_session=False)
        )
        task = await session.get(Task, landing.task_id)
        moved = False
        if claimed.rowcount and task is not None:
            await session.refresh(task)
            try:
                await apply_transition(
                    session,
                    task,
                    "revision_needed",
                    operator(),
                    origin=ORIGIN_CHECKS,
                    verdict_reason=report,
                    note=f"landing batch {batch_id} sent it back",
                    accepted_on_main=on_main,
                    reason_class=reason_class,
                    reason=reason,
                )
                task.notes = report
                await withdraw_review_entries_for(session, task)
                moved = True
                if restart_author:
                    from . import send_back_restart

                    send_back_restart.ask_after_commit(session, task.id)
            except TransitionRefusedError:
                logger.warning("could not send %s back", landing.task_id, exc_info=True)
        await session.commit()
        if moved and task is not None:
            await sse_manager.broadcast(
                task.project_id, "task_updated", {"id": task.id, "status": task.status}
            )
        await _announce(session, [landing_id])
    return moved


# --- what a task's drawer shows ------------------------------------------------------------------


async def view(session: AsyncSession, task_id: str) -> Optional[Dict[str, Any]]:
    """The task's latest landing as the drawer reads it: its state, its position in the queue, its
    batch (how long it has run, how long the previous one took), what it is held on, the commit it
    landed at, or why it was sent back."""
    landing = await latest_landing(session, task_id)
    if landing is None:
        return None
    out: Dict[str, Any] = {
        "id": landing.id,
        "state": landing.state,
        "kind": landing.kind,
        "reason": landing.reason,
        "waits_on": landing.waits_on,
        "landed_sha": landing.landed_sha,
        # A PR build's push with the CI setting on: CI's result on the commit it pushed.
        "ci": landing.ci,
        "override_reason": landing.override_reason,
        # The generated files rebuilt when its work was merged, and how long the command took
        # (`generated_files`, FR-8); empty where nothing was rebuilt.
        "regenerated": regenerated_of(landing),
        # The known-failing entries its batch's checks went past (FR-10): what main still fails, or
        # what flaked, that did not hold this work.
        "went_past": [],
        # The quarantined tests its batch's checks excused (FR-11), as recorded then.
        "quarantined": [],
        "batch": None,
        # Checks of the batch that last held this work that could not run. A landing whose batch
        # could not run is queued again with no batch, so this is where the record still says why.
        "could_not_run": [],
        "position": None,
        "queued_at": landing.created_at.isoformat() if landing.created_at else None,
    }
    if landing.state == QUEUED:
        ahead = (
            await session.execute(
                select(TaskLanding.id).where(
                    TaskLanding.project_id == landing.project_id,
                    TaskLanding.state == QUEUED,
                    TaskLanding.order_key < landing.order_key,
                )
            )
        ).all()
        out["position"] = len(ahead) + 1
        if not landing.batch_id:
            # Only batches made for this landing: an earlier landing of the same task (sent back,
            # withdrawn, approved again) must not lend its "could not run" to a landing never run.
            since = [LandingBatch.created_at >= landing.created_at] if landing.created_at else []
            latest = (
                (
                    await session.execute(
                        select(LandingBatch)
                        .where(
                            LandingBatch.project_id == landing.project_id,
                            LandingBatch.ended_at.is_not(None),
                            *since,
                        )
                        .order_by(LandingBatch.created_at.desc())
                        .limit(50)
                    )
                )
                .scalars()
                .all()
            )
            for earlier in latest:
                if landing.task_id in (earlier.task_ids or []):
                    out["could_not_run"] = project_checks.could_not_run_view(earlier.results)
                    break
    if landing.batch_id:
        batch = await session.get(LandingBatch, landing.batch_id, populate_existing=True)
        if batch is not None:
            previous = (
                (
                    await session.execute(
                        select(LandingBatch)
                        .where(
                            LandingBatch.project_id == batch.project_id,
                            LandingBatch.ended_at.is_not(None),
                            LandingBatch.id != batch.id,
                            LandingBatch.state.in_(("landed", "failed")),
                        )
                        .order_by(LandingBatch.created_at.desc())
                        .limit(1)
                    )
                )
                .scalars()
                .first()
            )
            started = _aware(batch.created_at)
            ended = _aware(batch.ended_at) if batch.ended_at else _now()
            out["batch"] = {
                "id": batch.id,
                "state": batch.state,
                "task_ids": list(batch.task_ids or []),
                "base_sha": batch.base_sha,
                "merged_sha": batch.merged_sha,
                "check_run_id": batch.check_run_id,
                "seconds": round((ended - started).total_seconds(), 1),
                "previous_seconds": (
                    round(
                        (_aware(previous.ended_at) - _aware(previous.created_at)).total_seconds(),
                        1,
                    )
                    if previous is not None and previous.ended_at is not None
                    else None
                ),
                "override_reason": batch.override_reason,
                "override_by": batch.override_by,
                "error": batch.error,
                # A check of the batch whose command could not start: neither passed nor failed.
                "could_not_run": project_checks.could_not_run_view(batch.results),
            }
            out["could_not_run"] = out["batch"]["could_not_run"]
            if landing.state == LANDED:
                from . import known_failing, quarantine

                out["went_past"] = known_failing.went_past(batch.results)
                out["quarantined"] = quarantine.excused_in(batch.results)
    return out


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


# --- the startup reconcile -----------------------------------------------------------------------


async def _settle_open_batch(
    batch: LandingBatch,
    *,
    root: Optional[Path] = None,
    main_branch: Optional[str] = None,
    error: str = "the Hub stopped while this batch was in progress",
) -> bool:
    """Settle a batch left `checking` or `landing`: recorded landed where main already holds its
    checked commit -- for the landings that were landing, which the prefixes cover (a partial land
    cut them, and the landings beyond them are queued again) -- else interrupted and its tasks
    queued again. `True` where it was recorded landed."""
    from . import project_workspace

    if root is None or main_branch is None:
        async with async_session_factory() as session:
            project = await session.get(Project, batch.project_id)
            try:
                root = (
                    await project_workspace.resolve_project_workspace(session, batch.project_id)
                ).root
            except Exception:  # noqa: BLE001
                root = None
            main_branch = project.main_branch if project is not None else None
            await session.commit()
    async with async_session_factory() as session:
        landings = list(
            (
                await session.execute(
                    select(TaskLanding).where(
                        TaskLanding.batch_id == batch.id,
                        TaskLanding.state.in_((CHECKING, LANDING)),
                    )
                )
            ).scalars()
        )
    order = {task_id: n for n, task_id in enumerate(batch.task_ids or [])}
    landings.sort(key=lambda landing: order.get(landing.task_id, 0))
    reached = False
    if batch.state == "landing" and batch.merged_sha and root and main_branch:
        tip = await blocking.run(project_checks.main_tip, root, main_branch)
        reached = bool(tip) and (
            tip == batch.merged_sha or await blocking.run(_is_ancestor, root, batch.merged_sha, tip)
        )
    prefixes = list(batch.prefixes or [])
    # The landings the prefixes cover are the first ones of the batch, in its order.
    covered = [landing for landing in landings if landing.state == LANDING][: len(prefixes)]
    leading = [landing.task_id for landing in covered] == list(batch.task_ids or [])[: len(covered)]
    if reached and root and main_branch and covered and leading:
        await _record_landed(
            root, main_branch, batch.id, batch.base_sha, prefixes[: len(covered)], covered
        )
        await _requeue([landing.id for landing in landings if landing not in covered])
        return True
    await _requeue([landing.id for landing in landings])
    await _end_batch(batch.id, "interrupted", error=error)
    return False


async def close_orphaned_check_runs() -> int:
    """At startup, before the leftover-run interruption: a check run still `running` for a batch
    that is no longer checking is ended with what the batch recorded."""
    closed = 0
    async with async_session_factory() as session:
        batches = (
            (
                await session.execute(
                    select(LandingBatch).where(
                        LandingBatch.check_run_id.is_not(None),
                        LandingBatch.state.not_in(("checking", "landing")),
                    )
                )
            )
            .scalars()
            .all()
        )
        for batch in batches:
            run = await session.get(TaskCheckRun, batch.check_run_id)
            if run is not None and run.state == "running":
                _close_check_run(run, batch)
                closed += 1
        await session.commit()
    return closed


async def _requeue_batches_held_before_the_list() -> int:
    """A batch a Hub before the known-failing list held for the operator (over failures main
    shared, or a second timeout) is ended and its landings queued again, to be decided against the
    list: no batch is held any longer (`failures-already-known-are-on-a-list-not-re-argued`,
    FR-9). The number of landings queued again."""
    async with async_session_factory() as session:
        batches = list(
            (
                await session.execute(select(LandingBatch).where(LandingBatch.state == HELD))
            ).scalars()
        )
        requeued: List[str] = []
        for batch in batches:
            for row in (
                await session.execute(
                    select(TaskLanding).where(
                        TaskLanding.batch_id == batch.id,
                        TaskLanding.state == HELD,
                        TaskLanding.waits_on.is_(None),
                    )
                )
            ).scalars():
                row.state, row.batch_id, row.reason = QUEUED, None, ""
                requeued.append(row.id)
            batch.state, batch.ended_at = "superseded", _now()
            batch.error = "held for the operator before the known-failing list: decided again"
            await _close_batch_run(session, batch)
        await session.commit()
    return len(requeued)


async def reconcile_at_startup() -> Dict[str, int]:
    """After a restart, lose and repeat nothing (FR a-restart-loses-and-repeats-nothing).

    A batch left `checking` is recorded `interrupted` and its tasks are queued again in their
    original order. A batch left `landing` -- main may or may not have moved -- is recorded landed
    if its checked commit is in main's history (with its integration records, and no second merge),
    else interrupted and queued again. A merge landing left `landing` is recorded landed where all
    its targets are in main, else queued again. Then every project with queued work is looked at."""
    from . import project_workspace

    counts = {"interrupted": 0, "landed": 0, "requeued": 0}
    counts["requeued"] += await _requeue_batches_held_before_the_list()
    async with async_session_factory() as session:
        open_batches = list(
            (
                await session.execute(
                    select(LandingBatch).where(LandingBatch.state.in_(("checking", "landing")))
                )
            ).scalars()
        )
        stray = list(
            (
                await session.execute(
                    select(TaskLanding).where(TaskLanding.state.in_((CHECKING, LANDING)))
                )
            ).scalars()
        )
        roots: Dict[str, Tuple[Optional[Path], Optional[str]]] = {}
        for project_id in {b.project_id for b in open_batches} | {s.project_id for s in stray}:
            project = await session.get(Project, project_id)
            try:
                root = (await project_workspace.resolve_project_workspace(session, project_id)).root
            except Exception:  # noqa: BLE001
                root = None
            roots[project_id] = (root, project.main_branch if project is not None else None)
        await session.commit()
    for batch in open_batches:
        root, main_branch = roots.get(batch.project_id, (None, None))
        landed = await _settle_open_batch(batch, root=root, main_branch=main_branch)
        counts["landed" if landed else "interrupted"] += 1
    for landing in stray:
        if landing.batch_id and landing.batch_id in {b.id for b in open_batches}:
            continue
        root, main_branch = roots.get(landing.project_id, (None, None))
        shas = target_shas(landing)
        landed = False
        if landing.state == LANDING and root and main_branch and shas:
            from . import requirement_evidence

            landed = all(
                [
                    await blocking.run(
                        requirement_evidence.is_reachable_from, root, sha, main_branch
                    )
                    is True
                    for sha in shas
                ]
            )
        if landed:
            results = [
                task_integration.IntegrationResult(
                    outcome=task_integration.MERGED,
                    commit_sha=entry.get("commit_sha"),
                    source_branch=entry.get("branch"),
                    target_branch=main_branch,
                )
                for entry in landing.targets or []
            ]
            async with async_session_factory() as session:
                row = await session.get(TaskLanding, landing.id)
                row.state = LANDING
                await _record_merge(session, landing.id, results, root)
            counts["landed"] += 1
        else:
            async with async_session_factory() as session:
                row = await session.get(TaskLanding, landing.id)
                row.state, row.batch_id = QUEUED, None
                await session.commit()
            counts["requeued"] += 1
    async with async_session_factory() as session:
        waiting = sorted(
            set(
                (
                    await session.execute(
                        select(TaskLanding.project_id).where(TaskLanding.state == QUEUED)
                    )
                )
                .scalars()
                .all()
            )
        )
    for project_id in waiting:
        kick(project_id)
    return counts
